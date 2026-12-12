"""
Crypto scan diagnostics are LOGGING ONLY.

These tests are SIMULATED (synthetic candles, no Binance, no Railway). They
prove (1) every pre-gate rejection reason is reported, (2) the output is
throttled, and (3) results of analyze_symbol/scan_market are identical with
the diagnostics working, absent or broken.
"""
import itertools
import logging
import threading

import pandas as pd
import pytest

import config
import scan_diagnostics as sd
import signal_engine as se
from helpers import frame_for, make_1m

LOGGER = "MarketScope.Crypto"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def diag(monkeypatch):
    clock = Clock()
    d = sd.ScanDiagnostics(interval=3600, clock=clock)
    d.clock = clock
    monkeypatch.setattr(se, "_diag", d)
    return d


def row(close=100.0, ema20=99.0, rsi=60.0, atr=1.0, trend="BULLISH"):
    return {"open_time": pd.Timestamp("2026-12-12T08:00:00Z"),
            "close": close, "ema20": ema20, "rsi14": rsi, "atr14": atr,
            "trend": trend}


def patch_frames(monkeypatch, f15, f5, f1):
    frames = {"15m": f15, "5m": f5, "1m": f1}
    monkeypatch.setattr(
        se, "analyze_timeframe",
        lambda symbol, interval: pd.DataFrame([frames[interval]]))


def diag_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if "scan diagnostics" in r.getMessage()]


# ---------------------------------------------------------------------
# the explanation mirrors the gate exactly
# ---------------------------------------------------------------------

def literal_gate(d15, d5, price, ema20, rsi):
    """The gate exactly as written in signal_engine.analyze_symbol."""
    if d15 == "BULLISH" and d5 == "BULLISH" and price > ema20 \
            and 50 < rsi < 70:
        return "LONG"
    if d15 == "BEARISH" and d5 == "BEARISH" and price < ema20 \
            and 30 < rsi < 50:
        return "SHORT"
    return None


def test_cause_is_direction_ok_exactly_when_the_gate_passes():
    trends = ["BULLISH", "BEARISH", "NEUTRAL"]
    prices = [(101.0, 100.0), (99.0, 100.0), (100.0, 100.0)]
    rsis = [10, 30, 30.1, 49.9, 50, 50.1, 60, 69.9, 70, 90]
    n = 0

    for d15, d5, (price, ema), rsi in itertools.product(
            trends, trends, prices, rsis):
        cause, detail = sd.direction_gate_cause(d15, d5, price, ema, rsi)
        passed = literal_gate(d15, d5, price, ema, rsi) is not None
        assert (cause == "direction_ok") == passed, (d15, d5, price, rsi)
        assert detail
        n += 1

    assert n == 3 * 3 * 3 * 10


@pytest.mark.parametrize("args,cause", [
    (("NEUTRAL", "BEARISH", 99, 100, 40), "15m_trend_neutral"),
    (("BULLISH", "NEUTRAL", 101, 100, 60), "5m_trend_not_aligned_with_15m"),
    (("BULLISH", "BEARISH", 101, 100, 60), "5m_trend_not_aligned_with_15m"),
    (("BULLISH", "BULLISH", 99, 100, 60), "long_price_not_above_ema20"),
    (("BULLISH", "BULLISH", 101, 100, 50), "long_rsi_outside_50_70"),
    (("BULLISH", "BULLISH", 101, 100, 70), "long_rsi_outside_50_70"),
    (("BEARISH", "BEARISH", 101, 100, 40), "short_price_not_below_ema20"),
    (("BEARISH", "BEARISH", 99, 100, 50), "short_rsi_outside_30_50"),
    (("BEARISH", "BEARISH", 99, 100, 30), "short_rsi_outside_30_50"),
])
def test_each_direction_gate_cause_is_named(args, cause):
    assert sd.direction_gate_cause(*args)[0] == cause


# ---------------------------------------------------------------------
# every pre-gate rejection is reported by analyze_symbol
# ---------------------------------------------------------------------

def run_symbol(monkeypatch, diag, f15, f5, f1, symbol="BTCUSDT"):
    patch_frames(monkeypatch, f15, f5, f1)
    diag.start()
    result = se.analyze_symbol(symbol)
    return result, diag._local.entries


@pytest.mark.parametrize("f15,f5,f1,cause", [
    (row(trend="NEUTRAL"), row(trend="BEARISH"), row(),
     "15m_trend_neutral"),
    (row(trend="BULLISH"), row(trend="BEARISH"), row(),
     "5m_trend_not_aligned_with_15m"),
    (row(), row(), row(close=98.0, ema20=99.0, rsi=60.0),
     "long_price_not_above_ema20"),
    (row(), row(), row(close=100.0, ema20=99.0, rsi=75.0),
     "long_rsi_outside_50_70"),
    (row(trend="BEARISH"), row(trend="BEARISH"),
     row(close=100.0, ema20=99.0, rsi=40.0),
     "short_price_not_below_ema20"),
    (row(), row(), row(atr=0.0), "invalid_atr_price_or_rsi"),
    (row(), row(), row(rsi=120.0), "invalid_atr_price_or_rsi"),
    (row(), row(), row(ema20=float("nan")), "indicators_not_ready"),
    (row(), row(), row(trend="SIDEWAYS"), "indicators_not_ready"),
])
def test_rejection_reason_is_recorded_and_result_is_none(
        monkeypatch, diag, f15, f5, f1, cause):
    result, entries = run_symbol(monkeypatch, diag, f15, f5, f1)
    assert result is None
    assert entries["BTCUSDT"][0] == cause


def test_score_rejection_and_qualification_are_recorded(monkeypatch, diag):
    patch_frames(monkeypatch, row(), row(), row())

    for score, cause in ((79, "score_below_threshold"), (80, "qualified")):
        monkeypatch.setattr(
            se, "calculate_signal_score",
            lambda *a, _s=score, **k: {
                "score": _s, "score_breakdown": {"x": _s},
                "volume_ratio": 1.0, "atr_percent": 0.1})
        diag.start()
        result = se.analyze_symbol("ETHUSDT")
        assert diag._local.entries["ETHUSDT"][0] == cause
        assert (result is not None) == (score >= 80)


def test_data_errors_are_recorded_and_still_logged(
        monkeypatch, diag, caplog):
    def boom(symbol, interval):
        raise ValueError("No data received")

    monkeypatch.setattr(se, "analyze_timeframe", boom)
    caplog.set_level(logging.INFO, logger=LOGGER)
    diag.start()
    assert se.analyze_symbol("SOLUSDT") is None
    assert diag._local.entries["SOLUSDT"][0] == "analysis_error"
    assert diag._local.entries["SOLUSDT"][1] == "ValueError"
    # the original error log is still there
    assert any("Analysis error for SOLUSDT" in r.getMessage()
               for r in caplog.records)


# ---------------------------------------------------------------------
# throttling: no repeated output
# ---------------------------------------------------------------------

def scan_once(monkeypatch, f15=None, f5=None, f1=None):
    patch_frames(monkeypatch, f15 or row(trend="NEUTRAL"),
                 f5 or row(trend="NEUTRAL"), f1 or row())
    return se.scan_market()


def test_unchanged_picture_is_logged_once_per_interval(
        monkeypatch, diag, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)

    for _ in range(12):                       # one hour of 5-minute scans
        assert scan_once(monkeypatch) == []
        diag.clock.t += 300

    lines = diag_lines(caplog)
    # the first scan logs; 11 more scans inside the hour stay quiet
    assert len(lines) == 1
    assert all(s in lines[0] for s in config.CRYPTO_SYMBOLS)
    assert "15m_trend_neutral" in lines[0]

    diag.clock.t += 3600                      # a new interval starts
    scan_once(monkeypatch)
    assert len(diag_lines(caplog)) == 2


def test_a_changed_reason_is_logged_immediately(monkeypatch, diag, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    scan_once(monkeypatch)
    diag.clock.t += 300
    scan_once(monkeypatch, f15=row(trend="BULLISH"),
              f5=row(trend="BEARISH"))
    lines = diag_lines(caplog)
    assert len(lines) == 2
    assert "5m_trend_not_aligned_with_15m" in lines[1]


def test_changing_numbers_alone_do_not_cause_new_lines(
        monkeypatch, diag, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)

    for rsi in (41.0, 42.5, 43.1, 44.9):
        scan_once(monkeypatch, f1=row(rsi=rsi))
        diag.clock.t += 300

    assert len(diag_lines(caplog)) == 1


def test_no_symbols_noted_means_no_line(diag, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    diag.start()
    assert diag.finish(logging.getLogger(LOGGER)) is False
    assert diag_lines(caplog) == []


def test_notes_outside_a_scan_are_ignored(diag):
    diag.note("BTCUSDT", "x")          # no start(): must not raise
    assert diag.finish(logging.getLogger(LOGGER)) is False


def test_each_thread_keeps_its_own_scan_notes(diag):
    seen = {}

    def worker(name):
        diag.start()
        diag.note(name, "cause_" + name)
        seen[name] = dict(diag._local.entries)

    threads = [threading.Thread(target=worker, args=(n,))
               for n in ("A", "B")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert list(seen["A"]) == ["A"] and list(seen["B"]) == ["B"]


# ---------------------------------------------------------------------
# NO change of behaviour
# ---------------------------------------------------------------------

class BrokenDiag:
    def start(self): raise RuntimeError("diagnostics bug")
    def note(self, *a, **k): raise RuntimeError("diagnostics bug")
    def finish(self, *a, **k): raise RuntimeError("diagnostics bug")


def strip(signal):
    if signal is None:
        return None
    return {k: v for k, v in signal.items() if k != "time"}


def crypto_results(monkeypatch, seeds):
    out = []

    for seed in seeds:
        for drift in (0.00004, -0.00004, 0.0):
            df = make_1m(15000, seed=seed, drift=drift, vol=0.0005)
            monkeypatch.setattr(
                se, "get_market_data",
                lambda symbol, interval, limit=1000, _df=df:
                frame_for(interval, _df).tail(limit).reset_index(drop=True))
            out.append(strip(se.analyze_symbol("BTCUSDT")))

    return out


def test_results_identical_with_working_absent_or_broken_diagnostics(
        monkeypatch):
    seeds = range(25)
    working = crypto_results(monkeypatch, seeds)
    monkeypatch.setattr(se, "_note", lambda *a, **k: None)
    absent = crypto_results(monkeypatch, seeds)
    monkeypatch.undo()
    monkeypatch.setattr(se, "_diag", BrokenDiag())
    broken = crypto_results(monkeypatch, seeds)

    assert working == absent == broken
    assert any(r is not None for r in working)      # signals do occur
    assert any(r is None for r in working)


def test_scan_market_never_fails_when_diagnostics_break(monkeypatch):
    monkeypatch.setattr(se, "_diag", BrokenDiag())
    monkeypatch.setattr(
        se, "analyze_symbol",
        lambda sym: {"symbol": sym} if sym != "ETHUSDT" else None)
    assert [s["symbol"] for s in se.scan_market()] == ["BTCUSDT", "SOLUSDT"]


def test_a_broken_logger_never_raises_from_finish(diag):
    class BadLogger:
        def info(self, *a, **k):
            raise RuntimeError("logger down")

    diag.start()
    diag.note("BTCUSDT", "x")
    assert diag.finish(BadLogger()) is False


def test_strategy_constants_are_untouched():
    assert se.MIN_SCORE == config.MIN_SCORE == 80
    assert se.ATR_MULTIPLIER == 1.5
    assert (se.TP1_R, se.TP2_R, se.TP3_R) == (2.0, 3.0, 4.0)
    assert config.EMA_PERIODS == [20, 50, 200]


def test_the_diagnostics_hold_no_secrets_or_market_credentials():
    import inspect
    text = inspect.getsource(sd).lower()
    for word in ("token", "api_key", "apikey", "secret", "environ"):
        assert word not in text
