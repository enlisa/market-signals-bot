import logging

import numpy as np
import pandas as pd
import pytest

import config
import forex_signal_engine as fe
import indicators
import signal_engine as se
from helpers import frame_for, make_1m


# ---------------------------------------------------------------
# strategy constants must not have changed (requirement: no
# threshold changes without statistical evidence)
# ---------------------------------------------------------------

def test_strategy_thresholds_unchanged():
    assert se.MIN_SCORE == fe.MIN_SCORE == config.MIN_SCORE == 80
    assert se.ATR_MULTIPLIER == fe.ATR_MULTIPLIER == 1.5
    assert (se.TP1_R, se.TP2_R, se.TP3_R) == (2.0, 3.0, 4.0)
    assert (fe.TP1_R, fe.TP2_R, fe.TP3_R) == (2.0, 3.0, 4.0)
    assert config.EMA_PERIODS == [20, 50, 200]
    assert config.RSI_PERIOD == config.ATR_PERIOD == 14
    assert config.CRYPTO_SYMBOLS == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert config.FOREX_SYMBOLS == [
        "EUR/USD", "GBP/USD", "EUR/GBP", "USD/CHF", "EUR/CHF"]


# ---------------------------------------------------------------
# indicators
# ---------------------------------------------------------------

def test_indicator_sanity():
    df = make_1m(1200, seed=3)
    out = indicators.calculate_indicators(df)

    last = out.iloc[-1]
    expected = df["close"].ewm(span=50, adjust=False,
                               min_periods=50).mean().iloc[-1]

    assert last["ema50"] == pytest.approx(expected)
    assert 0 <= last["rsi14"] <= 100
    assert last["atr14"] > 0
    assert last["trend"] in ("BULLISH", "BEARISH", "NEUTRAL")


def test_indicators_reject_short_or_invalid_input():
    with pytest.raises(ValueError):
        indicators.calculate_indicators(make_1m(100))
    with pytest.raises(ValueError):
        indicators.calculate_indicators(None)


def test_rsi_flat_series_is_fifty():
    df = pd.DataFrame({
        "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
        "volume": 1.0}, index=range(300))
    assert indicators.calculate_indicators(df).iloc[-1]["rsi14"] == 50


# ---------------------------------------------------------------
# regression: "trend" is TEXT and must pass validation
# ---------------------------------------------------------------

@pytest.mark.parametrize("module", [se, fe])
def test_valid_indicator_values_accepts_text_trend(module):
    row = pd.Series({"close": 1.0, "ema20": 1.0, "trend": "BULLISH"})
    assert module.valid_indicator_values(row, ["close", "ema20", "trend"])

    bad = pd.Series({"close": 1.0, "ema20": 1.0, "trend": "SIDEWAYS"})
    assert not module.valid_indicator_values(bad, ["trend"])

    nan = pd.Series({"close": float("nan"), "trend": "BULLISH"})
    assert not module.valid_indicator_values(nan, ["close", "trend"])


# ---------------------------------------------------------------
# crypto engine
# ---------------------------------------------------------------

def patch_crypto(monkeypatch, base):
    def fake(symbol, interval, limit=1000):
        return frame_for(interval, base).tail(limit).reset_index(drop=True)

    monkeypatch.setattr(se, "get_market_data", fake)


def find_crypto_signal(monkeypatch, direction):
    drift = 0.00004 if direction == "LONG" else -0.00004

    for seed in range(200):
        patch_crypto(monkeypatch, make_1m(
            15000, seed=seed, drift=drift, vol=0.0005))
        result = se.analyze_symbol("BTCUSDT")

        if result and result["direction"] == direction:
            return result

    return None


def test_crypto_long_signal_is_generated_and_well_formed(monkeypatch):
    s = find_crypto_signal(monkeypatch, "LONG")

    assert s is not None, "engine never produced a LONG signal"
    assert s["quality_score"] >= 80
    assert s["status"] == "PAPER_ONLY"

    risk = s["entry"] - s["stop_loss"]
    assert risk == pytest.approx(se.ATR_MULTIPLIER * s["atr"], rel=1e-6)
    assert s["tp1"] == pytest.approx(s["entry"] + 2 * risk, rel=1e-6)
    assert s["tp2"] == pytest.approx(s["entry"] + 3 * risk, rel=1e-6)
    assert s["tp3"] == pytest.approx(s["entry"] + 4 * risk, rel=1e-6)
    assert s["stop_loss"] < s["entry"] < s["tp1"] < s["tp2"] < s["tp3"]
    assert 50 < s["rsi"] < 70
    assert s["trend_15m"] == s["trend_5m"] == "BULLISH"
    assert pd.Timestamp(s["signal_candle_time"]).tzinfo is not None
    assert sum(s["score_breakdown"].values()) == s["quality_score"]


def test_crypto_short_signal_is_generated(monkeypatch):
    s = find_crypto_signal(monkeypatch, "SHORT")

    assert s is not None, "engine never produced a SHORT signal"
    assert s["tp3"] < s["tp2"] < s["tp1"] < s["entry"] < s["stop_loss"]
    assert 30 < s["rsi"] < 50


def test_crypto_no_signal_in_perfectly_flat_market(monkeypatch):
    # zero volatility: ATR is 0 and the trend is NEUTRAL
    patch_crypto(monkeypatch, make_1m(15000, seed=1, drift=0.0, vol=0.0))

    assert se.analyze_symbol("BTCUSDT") is None


def test_crypto_direction_matches_market_trend(monkeypatch):
    for seed in range(40):
        patch_crypto(monkeypatch, make_1m(
            15000, seed=seed, drift=0.00004, vol=0.0005))
        s = se.analyze_symbol("BTCUSDT")
        assert s is None or s["direction"] == "LONG"

        patch_crypto(monkeypatch, make_1m(
            15000, seed=seed, drift=-0.00004, vol=0.0005))
        s = se.analyze_symbol("BTCUSDT")
        assert s is None or s["direction"] == "SHORT"


def test_crypto_data_failure_returns_none_not_exception(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("api down")

    monkeypatch.setattr(se, "get_market_data", boom)

    assert se.analyze_symbol("BTCUSDT") is None


def test_crypto_requests_1000_candles(monkeypatch):
    seen = []

    def fake(symbol, interval, limit=1000):
        seen.append(limit)
        raise RuntimeError("stop")

    monkeypatch.setattr(se, "get_market_data", fake)
    se.analyze_symbol("BTCUSDT")

    assert seen and seen[0] == config.CRYPTO_CANDLE_LIMIT == 1000


def test_score_below_threshold_is_rejected(monkeypatch):
    s = find_crypto_signal(monkeypatch, "LONG")
    assert s is not None

    monkeypatch.setattr(se, "MIN_SCORE", 101)
    assert se.analyze_symbol("BTCUSDT") is None


def test_scan_market_collects_per_symbol(monkeypatch):
    monkeypatch.setattr(
        se, "analyze_symbol",
        lambda sym: {"symbol": sym} if sym != "ETHUSDT" else None)

    assert [s["symbol"] for s in se.scan_market()] == ["BTCUSDT", "SOLUSDT"]


# ---------------------------------------------------------------
# forex engine
# ---------------------------------------------------------------

def forex_frame(seed, drift, gap=0.0):
    df = make_1m(5000, seed=seed, drift=drift, vol=0.00004, base=1.1,
                 volume=0.0)
    df["volume"] = 0.0

    if gap:
        rng = np.random.default_rng(seed)
        df = df[rng.random(len(df)) >= gap].reset_index(drop=True)

    return df


def find_forex_signal(monkeypatch, direction):
    drift = 0.000015 if direction == "LONG" else -0.000015

    for seed in range(200):
        df = forex_frame(seed, drift)
        monkeypatch.setattr(fe, "get_forex_data", lambda **k: df.copy())
        result = fe.analyze_forex_symbol("EUR/USD")

        if result and result["direction"] == direction:
            return result

    return None


def test_forex_signal_generated_with_reference_candle(monkeypatch):
    s = find_forex_signal(monkeypatch, "LONG")

    assert s is not None, "forex engine never produced a LONG signal"
    assert s["quality_score"] >= 80
    assert s["stop_loss"] < s["entry"] < s["tp1"] < s["tp2"] < s["tp3"]
    assert s["signal_candle_time"] == s["entry_candle_open_time"]
    assert (pd.Timestamp(s["entry_time"])
            - pd.Timestamp(s["entry_candle_open_time"])
            == pd.Timedelta(minutes=1))
    assert "volume" not in s["score_breakdown"]


def test_forex_short_signal_generated(monkeypatch):
    s = find_forex_signal(monkeypatch, "SHORT")

    assert s is not None
    assert s["tp3"] < s["tp2"] < s["tp1"] < s["entry"] < s["stop_loss"]


def test_forex_insufficient_candles_warns_and_returns_none(
        monkeypatch, caplog):
    df = forex_frame(1, 0.000015, gap=0.30)
    monkeypatch.setattr(fe, "get_forex_data", lambda **k: df.copy())

    with caplog.at_level(logging.WARNING, logger="MarketScope.Forex"):
        assert fe.analyze_forex_symbol("EUR/USD") is None

    assert "insufficient complete candles" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_forex_gaps_never_log_error_for_any_clock_alignment(
        monkeypatch, caplog):
    """
    Regression: with random gaps, whether a complete 15m bucket exists
    depends on where the data sits relative to the quarter hour, so the
    result used to change with the minute the test ran. Cover every
    alignment, and a pattern that guarantees no complete bucket.
    """
    base = forex_frame(1, 0.000015, gap=0.30)

    frames = []
    for k in range(15):
        d = base.copy()
        d["open_time"] = d["open_time"] - pd.Timedelta(minutes=k)
        frames.append(d)

    # Deterministic: every 3rd candle missing, so no 5m/15m bucket is complete.
    sparse = forex_frame(2, 0.000015)
    frames.append(sparse[sparse.index % 3 != 0].reset_index(drop=True))

    for d in frames:
        monkeypatch.setattr(fe, "get_forex_data", lambda d=d, **k: d.copy())
        caplog.clear()

        with caplog.at_level(logging.WARNING, logger="MarketScope.Forex"):
            assert fe.analyze_forex_symbol("EUR/USD") is None

        assert not [
            r for r in caplog.records if r.levelno >= logging.ERROR
        ], caplog.text
        assert all(r.exc_info is None for r in caplog.records)
        assert "insufficient complete candles" in caplog.text


def test_forex_real_failure_still_logs_error(monkeypatch, caplog):
    monkeypatch.setattr(
        fe, "prepare_timeframes",
        lambda df: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(
        fe, "get_forex_data", lambda **k: forex_frame(1, 0.000015))

    with caplog.at_level(logging.WARNING, logger="MarketScope.Forex"):
        assert fe.analyze_forex_symbol("EUR/USD") is None

    assert any(r.levelno >= logging.ERROR for r in caplog.records)


def test_forex_api_failure_returns_none(monkeypatch):
    def boom(**k):
        raise RuntimeError("down")

    monkeypatch.setattr(fe, "get_forex_data", boom)

    assert fe.analyze_forex_symbol("EUR/USD") is None


def test_forex_never_includes_unfinished_candle(monkeypatch):
    df = forex_frame(2, 0.000015)
    future = pd.DataFrame([{
        "open_time": pd.Timestamp.now(tz="UTC").floor("min"),
        "open": 1.1, "high": 1.1, "low": 1.1, "close": 1.1,
        "volume": 0.0}])
    data = pd.concat([df, future], ignore_index=True)

    d1, d5, d15 = fe.prepare_timeframes(data)

    now = pd.Timestamp.now(tz="UTC")
    assert d1["open_time"].max() < now.floor("min")
    assert d5["open_time"].max() < now.floor("5min")
    assert d15["open_time"].max() < now.floor("15min")
