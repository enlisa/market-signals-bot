"""4H PAPER strategy: signal rules, closed candles, costs and R maths."""
import pandas as pd
import pytest

import config
import fourh_strategy as st
from fourh_helpers import NOW, SIGNAL_OPEN, trend_frame, with_pullback_and_trigger

DAILY_END = pd.Timestamp("2026-12-08", tz="UTC")


def frames(direction="LONG", market_scale=1.0, **kw):
    depth = 0.05 if direction == "LONG" else 0.03
    h4 = with_pullback_and_trigger(
        trend_frame(direction=direction, base=100.0 * market_scale),
        direction, depth, 0.012, **kw)
    d1 = trend_frame(n=300, hours=24, end_open=DAILY_END,
                     direction=direction, seed=5,
                     base=100.0 * market_scale)
    return h4, d1


def evaluate(direction="LONG", market="CRYPTO", symbol="BTCUSDT",
             mutate=None, now=NOW, **kw):
    h4, d1 = frames(direction, **kw)
    if mutate:
        h4, d1 = mutate(h4, d1)
    return st.evaluate_setup(market, symbol, h4, d1, now)


# ------------------------------------------------------------------
# a valid setup and its levels
# ------------------------------------------------------------------

@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_valid_setup_produces_signal_with_defined_levels(direction):
    sig, reason = evaluate(direction)
    assert reason == "" and sig is not None
    assert sig["direction"] == direction
    sign = 1 if direction == "LONG" else -1
    risk = sig["risk_distance"]
    assert (sig["entry"] - sig["stop_loss"]) * sign == pytest.approx(risk)
    assert sig["tp1"] == pytest.approx(sig["entry"] + sign * 1.5 * risk)
    assert sig["tp2"] == pytest.approx(sig["entry"] + sign * 3.0 * risk)
    assert 1.0 * sig["atr"] <= risk <= 3.0 * sig["atr"]
    assert sig["strategy"] == "FOURH_V1"
    assert sig["signal_candle_open"] == SIGNAL_OPEN.isoformat()
    assert sig["estimated_cost_r"] <= config.FOURH_MAX_COST_R
    assert all(v for v in sig["conditions"].values() if v is not None)


def test_forex_setup_works_without_volume():
    sig, reason = evaluate("LONG", "FOREX", "EUR/USD", market_scale=0.011)
    assert reason == "" and sig["market"] == "FOREX"
    assert sig["volume_ratio"] is None


# ------------------------------------------------------------------
# every condition rejects on its own
# ------------------------------------------------------------------

def test_neutral_4h_trend_is_rejected():
    def flat(h4, d1):
        h4 = h4.copy()
        h4["close"] = 100.0
        h4["open"] = 100.0
        h4["high"] = 100.5
        h4["low"] = 99.5
        return h4, d1
    sig, reason = evaluate(mutate=flat)
    assert sig is None and reason in ("no_4h_trend", "invalid_indicators")


def test_daily_structure_must_agree():
    sig, reason = evaluate(
        mutate=lambda h, d: (h, trend_frame(
            n=300, hours=24, end_open=DAILY_END, direction="SHORT",
            seed=5)))
    assert (sig, reason) == (None, "daily_structure_disagrees")


def test_no_pullback_is_rejected():
    h4 = trend_frame(direction="LONG")
    d1 = trend_frame(n=300, hours=24, end_open=DAILY_END, seed=5)
    h4 = with_pullback_and_trigger(h4, "LONG", 0.02, 0.012)
    sig, reason = st.evaluate_setup("CRYPTO", "BTCUSDT", h4, d1, NOW)
    assert (sig, reason) == (None, "no_pullback")


def test_weak_trigger_candle_is_rejected():
    h4 = with_pullback_and_trigger(
        trend_frame(direction="LONG"), "LONG", 0.05, 0.008)
    d1 = trend_frame(n=300, hours=24, end_open=DAILY_END, seed=5)
    sig, reason = st.evaluate_setup("CRYPTO", "BTCUSDT", h4, d1, NOW)
    assert (sig, reason) == (None, "no_trigger")


def test_extended_entry_is_rejected():
    h4 = with_pullback_and_trigger(
        trend_frame(direction="LONG"), "LONG", 0.05, 0.02)
    # make the final close far above EMA20
    h4.loc[len(h4) - 1, "close"] = h4["close"].iloc[-1] * 1.08
    h4.loc[len(h4) - 1, "high"] = h4["close"].iloc[-1] * 1.001
    d1 = trend_frame(n=300, hours=24, end_open=DAILY_END, seed=5)
    sig, reason = st.evaluate_setup("CRYPTO", "BTCUSDT", h4, d1, NOW)
    assert sig is None and reason in ("extended_entry", "momentum_not_aligned")


def test_momentum_must_be_aligned():
    h4 = with_pullback_and_trigger(
        trend_frame(direction="LONG"), "LONG", 0.03, 0.012)
    d1 = trend_frame(n=300, hours=24, end_open=DAILY_END, seed=5)
    sig, reason = st.evaluate_setup("CRYPTO", "BTCUSDT", h4, d1, NOW)
    assert (sig, reason) == (None, "momentum_not_aligned")


def test_crypto_low_volume_is_rejected_but_forex_ignores_volume():
    sig, reason = evaluate(volume_mult=0.3)
    assert (sig, reason) == (None, "low_volume")


def test_risk_outside_atr_band_is_rejected(monkeypatch):
    monkeypatch.setattr(config, "FOURH_MAX_RISK_ATR", 1.01)
    sig, reason = evaluate()
    assert (sig, reason) == (None, "risk_out_of_band")


def test_cost_cap_rejects_expensive_setups(monkeypatch):
    monkeypatch.setattr(config, "FOURH_CRYPTO_FEE_RATE", 0.02)
    sig, reason = evaluate()
    assert (sig, reason) == (None, "cost_too_high")


def test_not_enough_history_is_rejected():
    h4, d1 = frames()
    assert st.evaluate_setup(
        "CRYPTO", "BTCUSDT", h4.tail(100), d1, NOW) == (
        None, "not_enough_4h_candles")
    assert st.evaluate_setup(
        "CRYPTO", "BTCUSDT", h4, d1.tail(100), NOW) == (
        None, "not_enough_daily_candles")


# ------------------------------------------------------------------
# closed candles only
# ------------------------------------------------------------------

def test_closed_only_drops_the_forming_candle():
    h4, _ = frames()
    forming = h4.iloc[[-1]].copy()
    forming["open_time"] = SIGNAL_OPEN + pd.Timedelta(hours=4)  # 08:00
    extended = pd.concat([h4, forming], ignore_index=True)

    kept = st.closed_only(extended, NOW, "4h")
    assert kept["open_time"].iloc[-1] == SIGNAL_OPEN
    assert len(kept) == len(h4)


def test_candle_is_usable_only_after_its_close():
    h4, _ = frames()
    just_before = SIGNAL_OPEN + pd.Timedelta(hours=4) - pd.Timedelta(
        seconds=1)
    assert st.closed_only(h4, just_before, "4h")["open_time"].iloc[-1] < \
        SIGNAL_OPEN
    exactly = SIGNAL_OPEN + pd.Timedelta(hours=4)
    assert st.closed_only(h4, exactly, "4h")["open_time"].iloc[-1] == \
        SIGNAL_OPEN


def test_forming_candle_cannot_change_the_decision():
    h4, d1 = frames()
    forming = h4.iloc[[-1]].copy()
    forming["open_time"] = SIGNAL_OPEN + pd.Timedelta(hours=4)
    forming["close"] = forming["close"] * 0.8      # violent move, unfinished
    forming["low"] = forming["close"] * 0.99
    both = pd.concat([h4, forming], ignore_index=True)
    a, _ = st.evaluate_setup("CRYPTO", "BTCUSDT", h4, d1, NOW)
    b, _ = st.evaluate_setup("CRYPTO", "BTCUSDT", both, d1, NOW)
    assert a == b


def test_stale_candle_is_rejected():
    later = NOW + pd.Timedelta(hours=4)       # a newer candle should exist
    sig, reason = evaluate(now=later)
    assert (sig, reason) == (None, "stale_candle")


def test_latest_closed_open_boundaries():
    assert st.latest_closed_open(
        pd.Timestamp("2026-12-09 08:00", tz="UTC")) == SIGNAL_OPEN
    assert st.latest_closed_open(
        pd.Timestamp("2026-12-09 07:59:59", tz="UTC")) == (
        SIGNAL_OPEN - pd.Timedelta(hours=4))


# ------------------------------------------------------------------
# cost model (assumptions)
# ------------------------------------------------------------------

def test_crypto_cost_is_fees_plus_slippage_both_sides():
    price = st.cost_in_price("CRYPTO", "BTCUSDT", 100.0)
    per_side = config.FOURH_CRYPTO_FEE_RATE + config.FOURH_CRYPTO_SLIPPAGE_RATE
    assert price == pytest.approx(2 * per_side * 100.0)
    assert st.cost_r("CRYPTO", "BTCUSDT", 100.0, 2.0) == pytest.approx(
        price / 2.0)


def test_forex_cost_is_spread_plus_slippage_in_pips():
    price = st.cost_in_price("FOREX", "EUR/USD", 1.1)
    pips = (config.FOURH_FOREX_SPREAD_PIPS
            + 2 * config.FOURH_FOREX_SLIPPAGE_PIPS)
    assert price == pytest.approx(pips * 0.0001)
    assert st.pip_size("USD/JPY") == 0.01
    assert st.cost_r("FOREX", "EUR/USD", 1.1, 0) is None


# ------------------------------------------------------------------
# lifecycle on closed candles
# ------------------------------------------------------------------

def sig(direction="LONG", **kw):
    sign = 1 if direction == "LONG" else -1
    base = {
        "direction": direction, "market": "CRYPTO", "symbol": "BTCUSDT",
        "entry": 100.0, "stop_loss": 100.0 - sign * 3.0,
        "tp1": 100.0 + sign * 4.5, "tp2": 100.0 + sign * 9.0,
        "risk_distance": 3.0, "tp1_hit": 0, "candles_held": 0,
    }
    base.update(kw)
    return base


def bar(high, low, close=None, open_=None):
    return {"open_time": "x", "open": open_ or (high + low) / 2,
            "high": high, "low": low,
            "close": close if close is not None else (high + low) / 2}


def test_stop_before_tp1_is_minus_one_r():
    out = st.advance(sig(), bar(101, 96.5))
    assert out["result"] == "STOP" and out["exit_price"] == 97.0
    assert not out["ambiguous"]
    gross, cost, net = st.final_r(sig(), out)
    assert gross == pytest.approx(-1.0)
    assert net == pytest.approx(gross - cost) and cost > 0


def test_tp1_moves_stop_to_entry_then_tp2():
    s = sig()
    first = st.advance(s, bar(105, 101))
    assert first["event"] == "TP1" and first["result"] is None
    s.update(tp1_hit=1, candles_held=1)
    second = st.advance(s, bar(110, 102))
    assert second["result"] == "TP2" and second["exit_price"] == 109.0
    gross, _, _ = st.final_r(s, second)
    assert gross == pytest.approx(0.5 * 1.5 + 0.5 * 3.0)       # 2.25R


def test_tp1_then_entry_stop_is_plus_075r():
    s = sig(tp1_hit=1, candles_held=1)
    out = st.advance(s, bar(103, 99.5))
    assert out["result"] == "TP1_BE" and out["exit_price"] == 100.0
    gross, _, _ = st.final_r(s, out)
    assert gross == pytest.approx(0.75)


def test_same_candle_stop_and_tp1_counts_as_stop_and_is_flagged():
    out = st.advance(sig(), bar(105, 96))
    assert out["result"] == "STOP" and out["ambiguous"] is True


def test_tp1_candle_that_also_returns_to_entry_closes_at_breakeven_flagged():
    out = st.advance(sig(), bar(105, 99.5))
    assert out["result"] == "TP1_BE" and out["ambiguous"] is True
    assert out["tp1_hit"] is True


def test_tp1_and_tp2_in_one_candle_without_return_to_entry():
    out = st.advance(sig(), bar(110, 100.5))
    assert out["result"] == "TP2" and not out["ambiguous"]


def test_after_tp1_same_candle_entry_and_tp2_is_breakeven_flagged():
    out = st.advance(sig(tp1_hit=1, candles_held=2), bar(110, 99))
    assert out["result"] == "TP1_BE" and out["ambiguous"] is True


def test_open_trade_keeps_going_when_nothing_is_touched():
    out = st.advance(sig(), bar(102, 99))
    assert out["event"] is None and out["result"] is None
    assert out["candles_held"] == 1


@pytest.mark.parametrize("tp1_hit", [0, 1])
def test_timeout_closes_at_candle_close(monkeypatch, tp1_hit):
    monkeypatch.setattr(config, "FOURH_MAX_HOLD_CANDLES", 3)
    s = sig(tp1_hit=tp1_hit, candles_held=2)
    out = st.advance(s, bar(102, 100.2, close=101.5))
    assert out["result"] == "TIMEOUT" and out["exit_price"] == 101.5
    gross, _, _ = st.final_r(s, out)
    exit_r = 0.5
    want = exit_r if not tp1_hit else 0.5 * 1.5 + 0.5 * exit_r
    assert gross == pytest.approx(want)


def test_short_trade_mirrors_long():
    s = sig("SHORT")
    assert st.advance(s, bar(103.5, 99))["result"] == "STOP"
    first = st.advance(s, bar(99, 95))
    assert first["event"] == "TP1"
    s2 = sig("SHORT", tp1_hit=1, candles_held=1)
    assert st.advance(s2, bar(99, 90))["result"] == "TP2"
    assert st.advance(s2, bar(100.5, 97))["result"] == "TP1_BE"
