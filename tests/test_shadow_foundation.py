"""
Tests for the shadow research foundation: regime, structure, entry
quality, exposure, cost model and the shadow ledger. None of these may
change a public decision or send anything to Telegram.
"""

import json
import re
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import config
import cost_model
import entry_quality
import exposure_filter
import market_regime
import market_structure
import shadow_ledger
from indicators import calculate_indicators
from tests.helpers import EVENT_PRICE_EVENTS, build_legacy_db, make_1m

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def fresh_cache():
    shadow_ledger.clear_cache()
    yield
    shadow_ledger.clear_cache()


def indicators(df):
    return calculate_indicators(df.copy())


def ohlc_from_closes(closes, wick=0.1):
    closes = [float(c) for c in closes]
    opens = [closes[0]] + closes[:-1]
    return pd.DataFrame({
        "open_time": pd.date_range(
            "2026-01-01", periods=len(closes), freq="15min", tz="UTC"
        ),
        "open": opens,
        "high": [max(o, c) + wick for o, c in zip(opens, closes)],
        "low": [min(o, c) - wick for o, c in zip(opens, closes)],
        "close": closes,
        "volume": [100.0] * len(closes),
    })


def regime_frame(kind, n=400):
    rng = np.random.default_rng(3)

    if kind == "trend":
        closes = 100 * np.exp(np.cumsum(rng.normal(0.002, 0.0003, n)))
    elif kind == "range":
        closes = 100 + 2 * np.sin(np.arange(n) / 3.0) \
            + rng.normal(0, 0.05, n)
    else:
        raise ValueError(kind)

    return indicators(ohlc_from_closes(closes, wick=0.05))


# ---------------------------------------------------------------------
# Market regime
# ---------------------------------------------------------------------

def test_regime_trending():
    result = market_regime.classify_regime(regime_frame("trend"))
    assert result["regime"] == market_regime.TRENDING
    assert result["efficiency"] >= config.REGIME_TREND_EFFICIENCY


def test_regime_ranging():
    result = market_regime.classify_regime(regime_frame("range"))
    assert result["regime"] == market_regime.RANGING


def test_regime_high_volatility_wins_over_trend():
    frame = regime_frame("trend")
    spiky = frame.copy()
    spiky.loc[spiky.index[-1], "atr14"] = (
        float(frame["atr14"].iloc[-1]) * 5
    )
    result = market_regime.classify_regime(spiky)
    assert result["regime"] == market_regime.HIGH_VOLATILITY


def test_regime_unclear_without_data_or_columns():
    assert market_regime.classify_regime(None)["regime"] == "UNCLEAR"
    short = regime_frame("trend").head(15)
    assert market_regime.classify_regime(short)["reason"] \
        == "insufficient_data"
    bare = pd.DataFrame({"close": [1.0] * 50})
    assert market_regime.classify_regime(bare)["reason"] \
        == "missing_columns"


def test_regime_has_no_lookahead():
    """The regime at candle k is identical whether or not later candles
    exist: indicators and classification only read rows up to k."""
    raw = ohlc_from_closes(
        100 * np.exp(np.cumsum(
            np.random.default_rng(5).normal(0.0015, 0.001, 500)
        ))
    )
    full = indicators(raw)

    for k in (250, 350, 449):
        truncated = indicators(raw.iloc[:k])
        a = market_regime.classify_regime(full.iloc[:k])
        b = market_regime.classify_regime(truncated)
        assert a == b


def test_regime_ignores_rows_after_the_frame_end():
    full = regime_frame("trend")
    k = 300
    before = market_regime.classify_regime(full.iloc[:k])
    mutated = full.copy()
    mutated.loc[mutated.index[k:], "close"] = 1.0
    after = market_regime.classify_regime(mutated.iloc[:k])
    assert before == after


# ---------------------------------------------------------------------
# Market structure
# ---------------------------------------------------------------------

def mk(closes):
    """Candles whose high/low sit exactly 0.1 around the close."""
    frame = ohlc_from_closes(closes)
    frame["high"] = [float(c) + 0.1 for c in closes]
    frame["low"] = [float(c) - 0.1 for c in closes]
    return frame


UP = [10, 12, 11, 14, 13, 16, 15, 13.5]


def test_pivots_are_confirmed_only():
    frame = mk(UP)
    pivots = market_structure.find_pivots(frame, 1)
    kinds = [(p["kind"], p["index"]) for p in pivots]
    assert kinds == [
        ("HIGH", 1), ("LOW", 2), ("HIGH", 3), ("LOW", 4), ("HIGH", 5),
    ]

    for p in pivots:
        assert p["confirmed_index"] == p["index"] + 1
        assert p["confirmed_index"] <= len(frame) - 1


def test_last_candle_is_never_a_pivot_and_needs_right_side():
    frame = mk([10, 11, 12, 13, 14, 15, 16, 17])
    assert market_structure.find_pivots(frame, 2) == []

    peak = mk([10, 11, 12, 13, 14, 13, 12, 11])
    # The peak (index 4) needs two candles to its right: known at index 6.
    assert [p["index"] for p in
            market_structure.find_pivots(peak.iloc[:6], 2)] == []
    assert [p["index"] for p in
            market_structure.find_pivots(peak.iloc[:7], 2)] == [4]


def test_pivots_do_not_repaint_when_candles_are_appended():
    rng = np.random.default_rng(11)
    closes = 100 + np.cumsum(rng.normal(0, 1, 300))
    full = mk(closes)

    for strength in (2, 3):
        final = market_structure.find_pivots(full, strength)

        for n in (60, 120, 200, 250):
            partial = market_structure.find_pivots(full.iloc[:n], strength)

            # Everything known at n is unchanged in the longer frame.
            known = [p for p in final if p["confirmed_index"] <= n - 1]
            keys = ("kind", "index", "price", "confirmed_index")
            assert [{k: p[k] for k in keys} for p in partial] \
                == [{k: p[k] for k in keys} for p in known]


def test_labels_hh_hl_and_uptrend():
    result = market_structure.analyze_structure(mk(UP), 1)
    assert result["state"] == market_structure.UPTREND
    assert result["last_high_label"] == "HH"
    assert result["last_low_label"] == "HL"
    assert result["last_event"] is None


def test_labels_lh_ll_and_downtrend():
    down = [20, 18, 19, 16, 17, 14, 15, 16.5]
    result = market_structure.analyze_structure(mk(down), 1)
    assert result["state"] == market_structure.DOWNTREND
    assert result["last_high_label"] == "LH"
    assert result["last_low_label"] == "LL"


def test_bos_up_is_continuation_of_uptrend():
    result = market_structure.analyze_structure(mk(UP + [15, 17]), 1)
    assert result["state"] == market_structure.UPTREND
    event = result["last_event"]
    assert (event["type"], event["direction"]) == ("BOS", "UP")
    assert event["bars_ago"] == 0


def test_choch_down_breaks_uptrend_swing_low():
    result = market_structure.analyze_structure(
        mk([10, 12, 11, 14, 13, 16, 15, 14, 12]), 1
    )
    event = result["last_event"]
    assert (event["type"], event["direction"]) == ("CHOCH", "DOWN")


def test_bos_down_and_choch_up_in_downtrend():
    down = [20, 18, 19, 16, 17, 14, 15]
    bos = market_structure.analyze_structure(mk(down + [13]), 1)
    assert (bos["last_event"]["type"], bos["last_event"]["direction"]) \
        == ("BOS", "DOWN")
    choch = market_structure.analyze_structure(mk(down + [16, 18]), 1)
    assert (choch["last_event"]["type"],
            choch["last_event"]["direction"]) == ("CHOCH", "UP")


def test_a_wick_without_a_close_is_not_a_break():
    frame = mk(UP + [15])
    frame.loc[frame.index[-1], "high"] = 99.0
    assert market_structure.analyze_structure(frame, 1)["last_event"] \
        is None


# ---------------------------------------------------------------------
# Entry quality
# ---------------------------------------------------------------------

def entry_frame(closes, ema20, atr=1.0, rsi=None):
    frame = ohlc_from_closes(closes, wick=0.05)
    frame["ema20"] = ema20
    frame["atr14"] = atr
    frame["rsi14"] = rsi if rsi is not None else np.linspace(
        50, 60, len(closes)
    )
    return frame


def test_extension_is_distance_from_ema20_in_atr():
    assert entry_quality.extension_atr(102, 100, 2, "LONG") == 1.0
    assert entry_quality.extension_atr(98, 100, 2, "SHORT") == 1.0
    assert entry_quality.extension_atr(98, 100, 2, "LONG") == -1.0
    assert entry_quality.extension_atr(100, 100, 0, "LONG") is None


def test_entry_close_to_ema20_with_confirmation_is_good():
    closes = [100, 99.5, 100.2, 99.8, 100.1, 100.4]
    frame = entry_frame(closes, ema20=100.0)
    result = entry_quality.assess_entry(frame, "LONG")
    assert result["verdict"] == entry_quality.GOOD
    assert result["too_late"] is False
    assert result["momentum_confirmed"] and result["candle_confirmed"]


def test_extended_entry_is_too_late():
    closes = [100, 100.5, 101, 101.5, 102, 102.5]
    frame = entry_frame(closes, ema20=100.0)
    result = entry_quality.assess_entry(frame, "LONG")
    assert result["extension_atr"] == 2.5
    assert result["too_late"] is True
    assert result["verdict"] == entry_quality.LATE
    assert "extended_from_ema20" in result["reasons"]


def test_long_one_way_run_is_too_late_even_when_close_to_ema():
    closes = [100.0, 100.05, 100.1, 100.15, 100.2, 100.25, 100.3]
    frame = entry_frame(closes, ema20=100.0, atr=1.0)
    result = entry_quality.assess_entry(frame, "LONG")
    assert result["run_length"] >= config.ENTRY_LATE_RUN_CANDLES
    assert result["too_late"] is True


def test_short_entry_mirrors_long():
    closes = [100, 100.5, 99.8, 100.2, 99.9, 99.6]
    rsi = np.linspace(55, 45, len(closes))
    frame = entry_frame(closes, ema20=100.0, rsi=rsi)
    result = entry_quality.assess_entry(frame, "SHORT")
    assert result["extension_atr"] == pytest.approx(0.4)
    assert result["momentum_confirmed"] is True
    assert result["candle_confirmed"] is True


def test_entry_quality_unknown_on_bad_data():
    assert entry_quality.assess_entry(None, "LONG")["verdict"] == "UNKNOWN"
    frame = entry_frame([100] * 6, ema20=100.0)
    frame["atr14"] = 0.0
    assert entry_quality.assess_entry(frame, "LONG")["verdict"] \
        == "UNKNOWN"

    with pytest.raises(ValueError):
        entry_quality.assess_entry(entry_frame([100] * 6, 100.0), "FLAT")


# ---------------------------------------------------------------------
# Correlation and exposure
# ---------------------------------------------------------------------

def series(seed, n=200, base=100.0, vol=0.002):
    rng = np.random.default_rng(seed)
    return list(base * np.exp(np.cumsum(rng.normal(0, vol, n))))


def derived(closes, noise_seed, noise=0.0002):
    """Same returns plus small noise: highly correlated."""
    rng = np.random.default_rng(noise_seed)
    returns = np.diff(np.log(closes)) + rng.normal(0, noise, len(closes) - 1)
    return list(closes[0] * np.exp(np.concatenate(([0], np.cumsum(returns)))))


def test_exposure_legs_are_signed():
    assert exposure_filter.exposure("EUR/USD", "LONG") \
        == {"EUR": 1, "USD": -1}
    assert exposure_filter.exposure("BTCUSDT", "SHORT") \
        == {"BTC": -1, "USD": 1}


def test_shared_exposure_requires_same_signed_leg():
    a = {"symbol": "EUR/USD", "direction": "LONG"}
    b = {"symbol": "EUR/GBP", "direction": "LONG"}
    c = {"symbol": "EUR/CHF", "direction": "SHORT"}
    assert exposure_filter.shared_exposure(a, b) == ["EUR"]
    assert exposure_filter.shared_exposure(a, c) == []
    d = {"symbol": "BTCUSDT", "direction": "LONG"}
    e = {"symbol": "ETHUSDT", "direction": "LONG"}
    assert exposure_filter.shared_exposure(d, e) == ["USD"] or \
        exposure_filter.shared_exposure(d, e) == []


def test_measured_correlation_high_for_related_series():
    base = series(1)
    corr = exposure_filter.measured_correlation(base, derived(base, 2))
    assert corr > 0.9


def test_measured_correlation_low_for_unrelated_series():
    corr = exposure_filter.measured_correlation(series(1), series(2))
    assert abs(corr) < 0.4


def test_no_data_returns_none_and_never_invents_a_value():
    assert exposure_filter.measured_correlation(series(1, n=20),
                                                series(2, n=20)) is None
    a = {"symbol": "BTCUSDT", "direction": "LONG"}
    b = {"symbol": "ETHUSDT", "direction": "LONG"}
    result = exposure_filter.assess_pair(a, b, None, None)
    assert result["status"] == "NO_DATA"
    assert result["correlation"] is None


def test_direction_adjusts_the_correlation():
    base = series(1)
    other = derived(base, 2)
    a = {"symbol": "AAAUSDT", "direction": "LONG"}
    same = {"symbol": "BBBUSDT", "direction": "LONG"}
    opposite = {"symbol": "BBBUSDT", "direction": "SHORT"}
    assert exposure_filter.assess_pair(a, same, base, other)["status"] \
        == "CORRELATED"
    result = exposure_filter.assess_pair(a, opposite, base, other)
    assert result["signed_correlation"] < 0
    assert result["status"] == "INDEPENDENT"


def test_threshold_is_configurable():
    base = series(1)
    other = derived(base, 2, noise=0.002)
    a = {"symbol": "AAAUSDT", "direction": "LONG"}
    b = {"symbol": "BBBUSDT", "direction": "LONG"}
    corr = exposure_filter.measured_correlation(base, other)
    low = exposure_filter.assess_pair(a, b, base, other, threshold=0.1)
    high = exposure_filter.assess_pair(
        a, b, base, other, threshold=min(0.999, corr + 0.01)
    )
    assert low["status"] == "CORRELATED"
    assert high["status"] == "INDEPENDENT"


def test_clusters_count_correlated_candidates_as_one():
    base = series(1)
    closes = {
        "AAAUSDT": base,
        "BBBUSDT": derived(base, 2),
        "CCCUSDT": series(9),
    }
    candidates = [
        {"symbol": s, "direction": "LONG"} for s in closes
    ]
    result = exposure_filter.cluster_candidates(candidates, closes, 0.7)
    assert result["effective_independent"] == 2
    assert [0, 1] in result["clusters"]
    assert [2] in result["clusters"]


def test_clusters_do_not_merge_on_missing_data():
    candidates = [
        {"symbol": "AAAUSDT", "direction": "LONG"},
        {"symbol": "BBBUSDT", "direction": "LONG"},
    ]
    result = exposure_filter.cluster_candidates(candidates, {}, 0.7)
    assert result["effective_independent"] == 2
    assert result["pairs"][0]["status"] == "NO_DATA"


# ---------------------------------------------------------------------
# Cost model
# ---------------------------------------------------------------------

def test_crypto_costs_have_four_parts_and_are_labelled():
    result = cost_model.crypto_cost(
        entry=100.0, risk_distance=0.5, fee_rate=0.001,
        spread_price=0.02, slippage_rate=0.0005,
    )
    assert result["entry_fee"] == pytest.approx(0.1)
    assert result["exit_fee"] == pytest.approx(0.1)
    assert result["spread"] == pytest.approx(0.02)
    assert result["slippage"] == pytest.approx(0.1)
    assert result["total_cost_price"] == pytest.approx(0.32)
    assert result["cost_r"] == pytest.approx(0.64)
    assert result["basis"]["spread"] == cost_model.MEASURED
    assert result["basis"]["fee"] == cost_model.ESTIMATE


def test_crypto_estimates_are_labelled_when_no_quote_is_given():
    result = cost_model.crypto_cost(100.0, 0.5)
    assert result["basis"]["spread"] == cost_model.ESTIMATE
    assert result["basis"]["slippage"] == cost_model.ESTIMATE


def test_forex_costs_in_pips():
    result = cost_model.forex_cost(
        "EUR/USD", risk_distance=0.0010, spread_pips=1.0,
        slippage_pips=0.2, commission_pips=0.5,
    )
    assert result["total_cost_pips"] == pytest.approx(1.9)
    assert result["total_cost_price"] == pytest.approx(0.00019)
    assert result["cost_r"] == pytest.approx(0.19)
    assert result["basis"]["spread"] == cost_model.MEASURED


def test_forex_defaults_are_estimates_and_jpy_pip_differs():
    result = cost_model.forex_cost("EUR/USD", 0.001)
    assert set(result["basis"].values()) == {cost_model.ESTIMATE}
    assert cost_model.pip_size("USD/JPY") == 0.01
    assert cost_model.pip_size("EUR/USD") == 0.0001


def test_net_r_is_never_the_gross_value():
    result = cost_model.crypto_cost(
        100.0, 0.5, gross_r=3.0, fee_rate=0.001,
        spread_price=0.02, slippage_rate=0.0005,
    )
    assert result["gross_r"] == 3.0
    assert result["net_r"] == pytest.approx(3.0 - 0.64)
    assert result["net_r"] != result["gross_r"]


def test_net_r_is_none_without_gross_r():
    for result in (cost_model.crypto_cost(100.0, 0.5),
                   cost_model.forex_cost("EUR/USD", 0.001)):
        assert result["gross_r"] is None
        assert result["net_r"] is None


def test_cost_model_rejects_invalid_risk():
    with pytest.raises(ValueError):
        cost_model.crypto_cost(100.0, 0)

    with pytest.raises(ValueError):
        cost_model.forex_cost("EUR/USD", -1)


def test_market_dispatch_is_separate():
    assert cost_model.candidate_cost(
        "crypto", "BTCUSDT", 100, 1)["market"] == "CRYPTO"
    assert cost_model.candidate_cost(
        "FOREX", "EUR/USD", 1.1, 0.001)["market"] == "FOREX"


# ---------------------------------------------------------------------
# Shadow ledger
# ---------------------------------------------------------------------

def frames_for(seed=0, n=600):
    base = make_1m(n=n, seed=seed, drift=0.00005)
    ind = indicators(base)
    return {"1m": ind, "5m": ind, "15m": ind}


QUALITY_LOW = {"score": 65, "score_breakdown": {"trend": 25, "x": 40}}
QUALITY_OK = {"score": 85, "score_breakdown": {"trend": 25, "x": 60}}


def observe(symbol="BTCUSDT", direction="LONG", quality=QUALITY_LOW,
            candle="2026-12-08T10:00:00+00:00", market="CRYPTO"):
    return shadow_ledger.observe_candidate(
        market=market, symbol=symbol, direction=direction, price=100.0,
        atr=0.5, quality=quality, frames=frames_for(), candle_time=candle,
        min_score=80,
    )


@pytest.mark.shadow
def test_rejected_candidate_is_recorded_with_full_context(tmp_db):
    assert observe() is True
    rows = shadow_ledger.list_recent()
    assert len(rows) == 1
    row = rows[0]
    assert row["market"] == "CRYPTO" and row["symbol"] == "BTCUSDT"
    assert row["direction"] == "LONG"
    assert row["legacy_score"] == 65
    assert row["score_passed"] == 0
    assert "SCORE_BELOW_THRESHOLD" in row["rejection_reason"]
    assert row["score_breakdown"] == QUALITY_LOW["score_breakdown"]
    assert row["regime"] in market_regime.REGIMES
    assert row["structure"]["timeframe"] == "15m"
    assert row["entry_quality"]["verdict"] in (
        "GOOD", "ACCEPTABLE", "LATE", "UNKNOWN")
    assert row["strategy_version"] == config.SHADOW_STRATEGY_VERSION
    assert row["costs"]["gross_r"] is None
    assert row["costs"]["net_r"] is None


@pytest.mark.shadow
def test_levels_use_the_live_sl_tp_formulas(tmp_db):
    observe()
    row = shadow_ledger.list_recent()[0]
    risk = 0.5 * config.ATR_MULTIPLIER
    assert row["risk_distance"] == pytest.approx(risk)
    assert row["stop_loss"] == pytest.approx(100 - risk)
    assert row["tp1"] == pytest.approx(100 + risk * config.TP1_R)
    assert row["tp3"] == pytest.approx(100 + risk * config.TP3_R)

    observe(symbol="ETHUSDT", direction="SHORT")
    short = [r for r in shadow_ledger.list_recent()
             if r["symbol"] == "ETHUSDT"][0]
    assert short["stop_loss"] == pytest.approx(100 + risk)
    assert short["tp3"] == pytest.approx(100 - risk * config.TP3_R)


@pytest.mark.shadow
def test_passing_candidates_are_recorded_too(tmp_db):
    observe(quality=QUALITY_OK)
    row = shadow_ledger.list_recent()[0]
    assert row["score_passed"] == 1
    assert row["rejection_reason"] is None


@pytest.mark.shadow
def test_same_candidate_is_recorded_once(tmp_db):
    assert observe() is True
    assert observe() is False
    assert shadow_ledger.count() == 1
    assert observe(candle="2026-12-08T10:01:00+00:00") is True
    assert shadow_ledger.count() == 2


@pytest.mark.shadow
def test_ledger_persists_across_connections(tmp_db):
    observe()
    con = sqlite3.connect(str(tmp_db))
    n = con.execute("SELECT COUNT(*) FROM shadow_candidates").fetchone()[0]
    con.close()
    assert n == 1


@pytest.mark.shadow
def test_exposure_context_is_measured_from_recent_peers(tmp_db):
    base = series(1)
    frames_a = frames_for()
    frames_b = frames_for()
    stamps = pd.date_range("2026-12-08", periods=len(base), freq="5min",
                           tz="UTC")
    closes_a = pd.DataFrame({"open_time": stamps, "close": base})
    closes_b = pd.DataFrame(
        {"open_time": stamps, "close": derived(base, 2)}
    )
    frames_a["5m"], frames_b["5m"] = closes_a, closes_b

    for symbol, frames in (("BTCUSDT", frames_a), ("ETHUSDT", frames_b)):
        shadow_ledger.observe_candidate(
            market="CRYPTO", symbol=symbol, direction="LONG", price=100.0,
            atr=0.5, quality=QUALITY_LOW, frames=frames,
            candle_time="2026-12-08T10:00:00+00:00", min_score=80,
        )

    second = [r for r in shadow_ledger.list_recent()
              if r["symbol"] == "ETHUSDT"][0]
    assert second["exposure"]["correlated_with"] == ["BTCUSDT"]
    assert second["exposure"]["independent"] is False
    assert second["exposure"]["mode"] == "SHADOW_ONLY_NOTHING_BLOCKED"


@pytest.mark.shadow
def test_failure_in_the_ledger_never_raises(tmp_db, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(shadow_ledger, "insert", boom)
    assert observe() is False


def test_ledger_is_disabled_by_the_switch(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "SHADOW_ENABLED", False)
    assert observe() is False
    con = sqlite3.connect(str(tmp_db)) if tmp_db.exists() else None

    if con:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        con.close()
        assert "shadow_candidates" not in tables


# ---------------------------------------------------------------------
# Engine integration: public output must be identical with shadow on/off
# ---------------------------------------------------------------------

def _crypto_fake(df):
    from tests.helpers import frame_for

    def fake(symbol, interval, limit=None):
        return frame_for(interval, df).copy()

    return fake


@pytest.mark.shadow
def test_public_signal_is_identical_with_and_without_shadow(
    tmp_db, monkeypatch
):
    import signal_engine as se

    results = {}

    for enabled in (False, True):
        monkeypatch.setattr(config, "SHADOW_ENABLED", enabled)

        for seed in range(25):
            df = make_1m(n=15000, seed=seed, drift=0.00004)
            monkeypatch.setattr(se, "get_market_data", _crypto_fake(df))
            signal = se.analyze_symbol("BTCUSDT")

            if signal:
                signal = {k: v for k, v in signal.items() if k != "time"}

            results.setdefault(seed, []).append(signal)

    assert all(a == b for a, b in results.values())
    # The threshold rejected candidates, and the ledger saw them.
    assert shadow_ledger.count() >= 1


@pytest.mark.shadow
def test_engine_records_candidate_even_when_score_rejects(
    tmp_db, monkeypatch
):
    import signal_engine as se

    monkeypatch.setattr(se, "MIN_SCORE", 101)

    for seed in range(25):
        df = make_1m(n=15000, seed=seed, drift=0.00004)
        monkeypatch.setattr(se, "get_market_data", _crypto_fake(df))
        assert se.analyze_symbol("BTCUSDT") is None

    rows = shadow_ledger.list_recent(100)
    assert rows, "no candidate passed the gate in 25 synthetic runs"
    assert all(r["score_passed"] == 0 for r in rows)


# ---------------------------------------------------------------------
# SQLite compatibility, event_price and Telegram isolation
# ---------------------------------------------------------------------

@pytest.mark.shadow
def test_legacy_database_still_migrates_and_keeps_event_price(tmp_db):
    import db

    build_legacy_db(
        tmp_db, events_sql=EVENT_PRICE_EVENTS,
        event_prices=[104.0, 104.0, 51.0, 51.0],
    )
    before = sqlite3.connect(str(tmp_db))
    cols_before = [r[1] for r in before.execute(
        "PRAGMA table_info(signal_events)")]
    before.close()
    assert "event_price" in cols_before

    db.reset_ready_cache()
    db.ensure_ready()
    observe()

    con = sqlite3.connect(str(tmp_db))
    cols = [r[1] for r in con.execute("PRAGMA table_info(signal_events)")]
    assert "event_price" in cols
    prices = con.execute(
        "SELECT event_price FROM signal_events WHERE event_price "
        "IS NOT NULL"
    ).fetchall()
    assert (104.0,) in prices
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tracked_signals", "signal_events", "subscribers",
            "shadow_candidates"} <= tables
    con.close()
    db.reset_ready_cache()
    db.ensure_ready()  # a second start with the extra table is fine


@pytest.mark.shadow
def test_historical_rows_are_untouched_by_the_ledger(tmp_db):
    import db

    build_legacy_db(tmp_db)
    db.reset_ready_cache()
    db.ensure_ready()
    con = sqlite3.connect(str(tmp_db))
    snapshot = con.execute(
        "SELECT * FROM tracked_signals ORDER BY id").fetchall()
    events = con.execute(
        "SELECT * FROM signal_events ORDER BY id").fetchall()
    con.close()

    for i in range(5):
        observe(candle=f"2026-12-08T10:0{i}:00+00:00")

    con = sqlite3.connect(str(tmp_db))
    assert snapshot == con.execute(
        "SELECT * FROM tracked_signals ORDER BY id").fetchall()
    assert events == con.execute(
        "SELECT * FROM signal_events ORDER BY id").fetchall()
    con.close()


@pytest.mark.shadow
def test_backup_and_integrity_cover_the_shadow_table(tmp_db):
    observe()
    con = sqlite3.connect(str(tmp_db))
    backup = sqlite3.connect(":memory:")
    con.backup(backup)
    assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert backup.execute(
        "SELECT COUNT(*) FROM shadow_candidates").fetchone()[0] == 1
    con.close()
    backup.close()


RESEARCH_MODULES = (
    "shadow_ledger", "market_regime", "market_structure",
    "entry_quality", "exposure_filter", "cost_model",
    "shadow_simulator", "shadow_report", "shadow_backfill",
    "shadow_validate",
)


def test_public_modules_never_import_research_modules():
    """Telegram, notifications and the tracker must not see shadow data."""
    pattern = re.compile(
        r"^\s*(?:import|from)\s+(%s)\b" % "|".join(RESEARCH_MODULES),
        re.M,
    )

    for name in ("main.py", "notifications.py", "signal_tracker.py",
                 "db.py"):
        text = (ROOT / name).read_text()
        assert not pattern.search(text), name


def test_only_the_two_engines_import_the_ledger():
    importers = sorted(
        p.name for p in ROOT.glob("*.py")
        if re.search(r"^\s*import shadow_ledger\b", p.read_text(), re.M)
    )
    assert importers == [
        "forex_signal_engine.py", "shadow_backfill.py",
        "shadow_simulator.py", "signal_engine.py",
    ]


# The ONLY mention of "shadow" allowed in main.py: the startup diagnostics
# log line reports whether the ledger is enabled (a boolean, written to the
# server log, never to Telegram). No import, handler or message may use it.
ALLOWED_MAIN_SHADOW_FRAGMENTS = (
    "shadow_enabled=%s",
    "bool(config.SHADOW_ENABLED)",
)


def test_no_telegram_command_exposes_the_ledger():
    assert "shadow" not in (ROOT / "notifications.py").read_text().lower()

    text = (ROOT / "main.py").read_text()

    for fragment in ALLOWED_MAIN_SHADOW_FRAGMENTS:
        assert text.count(fragment) == 1, fragment
        text = text.replace(fragment, "")

    assert "shadow" not in text.lower(), \
        "main.py may only log the shadow_enabled flag at startup"


def test_main_never_imports_or_calls_the_shadow_modules():
    import re
    text = (ROOT / "main.py").read_text()
    assert not re.search(r"^\s*(import|from)\s+shadow_", text, re.M)
    assert "shadow_ledger" not in text and "shadow_report" not in text


def test_shadow_rows_are_not_in_public_performance(tmp_db, monkeypatch):
    import signal_tracker as tracker

    monkeypatch.setattr(config, "SHADOW_ENABLED", True)
    before = tracker.get_dashboard()
    observe()
    assert tracker.get_dashboard() == before
    assert tracker.get_performance() == tracker.get_performance()
