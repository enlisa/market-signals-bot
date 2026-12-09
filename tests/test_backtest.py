import numpy as np
import pandas as pd
import pytest

import backtest as bt
import config
from helpers import make_1m, resample

ZERO = bt.ZERO_COSTS


def candles(rows):
    """rows: list of (open, high, low, close)"""
    arr = np.array(rows, dtype=float)
    return {"open": arr[:, 0], "high": arr[:, 1],
            "low": arr[:, 2], "close": arr[:, 3]}


# entry at the open of candle 1: 100.0 ; risk = 1.5 * ATR(1.0/1.5=...)
# choose atr so that risk == 1.0  ->  atr = 1/1.5
ATR = 1.0 / config.ATR_MULTIPLIER


def flat(n=1):
    return [(100, 100.2, 99.8, 100)] * n


def test_all_targets_long_zero_cost_is_three_r():
    c = candles(flat(1) + [(100, 100.2, 99.8, 100),
                           (100, 102.1, 100, 102),
                           (102, 103.1, 101, 103),
                           (103, 104.1, 102, 104)])
    t = bt.simulate_trade(c, 0, "LONG", ATR, ZERO)

    assert t["exit_reason"] == "ALL_TARGETS"
    assert t["targets_hit"] == 3
    assert t["result_r"] == pytest.approx(3.0)
    assert t["tp3"] == pytest.approx(104.0)


def test_stop_without_targets_is_minus_one():
    c = candles(flat(1) + [(100, 100.5, 98.9, 99)])
    t = bt.simulate_trade(c, 0, "LONG", ATR, ZERO)

    assert t["exit_reason"] == "STOP_LOSS"
    assert t["result_r"] == pytest.approx(-1.0)


def test_stop_after_tp1_is_zero_r():
    c = candles(flat(1) + [(100, 102.1, 100, 102),
                           (102, 102.5, 98.9, 99)])
    t = bt.simulate_trade(c, 0, "LONG", ATR, ZERO)

    assert t["targets_hit"] == 1
    assert t["exit_reason"] == "STOP_AFTER_TARGETS"
    assert t["result_r"] == pytest.approx(0.0)


def test_same_candle_stop_and_target_stop_wins():
    c = candles(flat(1) + [(100, 105, 98.5, 100)])
    t = bt.simulate_trade(c, 0, "LONG", ATR, ZERO)

    assert t["exit_reason"] == "STOP_LOSS"
    assert t["result_r"] == pytest.approx(-1.0)


def test_short_mirror():
    c = candles(flat(1) + [(100, 100, 97.9, 98),
                           (98, 98, 96.9, 97),
                           (97, 97, 95.9, 96)])
    t = bt.simulate_trade(c, 0, "SHORT", ATR, ZERO)

    assert t["exit_reason"] == "ALL_TARGETS"
    assert t["result_r"] == pytest.approx(3.0)
    assert t["stop_loss"] == pytest.approx(101.0)


def test_end_of_data_marks_remaining_at_close():
    c = candles(flat(1) + [(100, 100.4, 99.6, 100.5)])
    t = bt.simulate_trade(c, 0, "LONG", ATR, ZERO)

    assert t["exit_reason"] == "END_OF_DATA"
    assert t["result_r"] == pytest.approx(0.5)


def test_no_next_candle_returns_none():
    assert bt.simulate_trade(candles(flat(1)), 0, "LONG", ATR, ZERO) is None


def test_costs_reduce_result_and_are_applied_per_leg():
    rows = flat(1) + [(100, 100.2, 99.8, 100),
                      (100, 102.1, 100, 102),
                      (102, 103.1, 101, 103),
                      (103, 104.1, 102, 104)]
    gross = bt.simulate_trade(candles(rows), 0, "LONG", ATR, ZERO)
    net = bt.simulate_trade(candles(rows), 0, "LONG", ATR, bt.Costs())

    assert net["result_r"] < gross["result_r"]

    # hand calculation of the cost drag for fee-only costs
    fee_only = bt.simulate_trade(
        candles(rows), 0, "LONG", ATR, bt.Costs(0.001, 0.0, 0.0))
    drag = gross["result_r"] - fee_only["result_r"]
    # each leg pays fee*(entry+exit) ~ 0.001*200 = 0.2 R (risk = 1)
    assert drag == pytest.approx(0.2, abs=0.01)


def test_spread_costs_half_per_side():
    c = candles(flat(1) + [(100, 100.5, 99.6, 100.2)])
    a = bt.simulate_trade(c, 0, "LONG", ATR, bt.Costs(0, 0, 0))
    b = bt.simulate_trade(c, 0, "LONG", ATR, bt.Costs(0, 0, 0.002))

    assert b["entry"] == pytest.approx(100 * (1 + 0.001))
    assert b["result_r"] < a["result_r"]


# ---------------------------------------------------------------
# metrics
# ---------------------------------------------------------------

def trades_from(rs):
    base = pd.Timestamp("2026-12-01", tz="UTC")
    return [{"result_r": r, "result_r_gross": r,
             "entry_time": base + pd.Timedelta(hours=i)}
            for i, r in enumerate(rs)]


def test_metrics_known_values():
    m = bt.calculate_metrics(trades_from([1, -1, 2, -1, -1, 3]))

    assert m["total_trades"] == 6
    assert (m["wins"], m["losses"]) == (3, 3)
    assert m["win_rate"] == pytest.approx(50.0)
    assert m["total_r"] == pytest.approx(3.0)
    assert m["profit_factor"] == pytest.approx(6 / 3)
    assert m["max_drawdown_r"] == pytest.approx(2.0)
    assert m["average_r"] == pytest.approx(0.5)
    assert m["win_rate_ci95"][0] < 50 < m["win_rate_ci95"][1]


def test_metrics_empty():
    m = bt.calculate_metrics([])
    assert m["total_trades"] == 0 and m["average_r_ci95"] is None


def test_split_is_chronological_and_70_30():
    trades = trades_from(list(range(10)))[::-1]       # shuffled order
    a, b = bt.split_trades(trades)

    assert (len(a), len(b)) == (7, 3)
    assert max(t["entry_time"] for t in a) < min(
        t["entry_time"] for t in b)


def test_evidence_statement_never_claims_profit_on_small_sample():
    small = bt.calculate_metrics(trades_from([1, 2, 3, 2, 1]))
    assert "INSUFFICIENT DATA" in bt.evidence_statement(small)

    rng = np.random.default_rng(0)
    big = bt.calculate_metrics(trades_from(list(rng.normal(0.5, 1, 200))))
    text = bt.evidence_statement(big)
    assert "NOT proof of profitability" in text

    neg = bt.calculate_metrics(trades_from(list(rng.normal(-0.5, 1, 200))))
    assert "No evidence of an edge" in bt.evidence_statement(neg)

    flat = bt.calculate_metrics(trades_from(list(rng.normal(0.0, 1, 40))))
    assert "INCONCLUSIVE" in bt.evidence_statement(flat) or \
        "No evidence" in bt.evidence_statement(flat)


# ---------------------------------------------------------------
# full pipeline on synthetic frames (the original crashed on columns)
# ---------------------------------------------------------------

def frames(seed=3, n=12000, drift=0.00004):
    base = make_1m(n, seed=seed, drift=drift, vol=0.0005)
    out = {}
    for name, minutes in (("1m", 1), ("5m", 5), ("15m", 15)):
        f = base.copy() if minutes == 1 else resample(base, minutes)
        out[name] = bt.finalize_candles(
            f, minutes * 60_000, from_milliseconds=False)
    return out


def test_prepare_timeframe_uses_real_indicator_columns():
    f = frames()["1m"]
    out = bt.prepare_timeframe(f)

    assert {"ema20", "ema50", "ema200", "rsi14", "atr14",
            "trend", "available_at"} <= set(out.columns)
    assert out["ema200"].notna().all()


def test_full_backtest_runs_and_obeys_one_position_rule():
    f = frames()
    trades = bt.run_backtest_on_frames(
        f["1m"], f["5m"], f["15m"], symbol="SYN")

    assert len(trades) > 5
    ordered = sorted(trades, key=lambda t: t["entry_index"])

    for prev, nxt in zip(ordered, ordered[1:]):
        # never overlapping, and the live cooldown is respected
        assert nxt["entry_index"] > prev["exit_index"] \
            + config.COOLDOWN_MINUTES["CRYPTO"] - 1

    for t in trades:
        assert t["symbol"] == "SYN"
        assert t["exit_time"] >= t["entry_time"]
        assert t["result_r"] <= t["result_r_gross"] + 1e-9


def test_backtest_costs_make_results_worse_not_better():
    f = frames(seed=5)
    net = bt.run_backtest_on_frames(f["1m"], f["5m"], f["15m"])
    zero = bt.run_backtest_on_frames(
        f["1m"], f["5m"], f["15m"], costs=ZERO)

    assert sum(t["result_r"] for t in net) <= \
        sum(t["result_r_gross"] for t in net) + 1e-9
    assert len(net) > 0 and len(zero) > 0


def test_no_look_ahead_in_timeframe_merge():
    f = frames()
    p1 = bt.prepare_timeframe(f["1m"])
    p5 = bt.prepare_timeframe(f["5m"])
    p15 = bt.prepare_timeframe(f["15m"])
    merged = bt.build_signal_frame(p1, p5, p15)

    assert (merged["available_5m"] <= merged["signal_time"]).all()
    assert (merged["available_15m"] <= merged["signal_time"]).all()


def test_signal_rules_match_live_strict_rsi_bounds():
    row = pd.Series({"close": 101, "ema20": 100, "rsi14": 50.0,
                     "atr14": 1.0, "trend_5m": "BULLISH",
                     "trend_15m": "BULLISH"})
    assert bt.get_signal(row) is None                # 50 is excluded
    row2 = row.copy()
    row2["rsi14"] = 60.0
    assert bt.get_signal(row2) == "LONG"
    row3 = pd.Series({"close": 99, "ema20": 100, "rsi14": 40.0,
                      "atr14": 1.0, "trend_5m": "BEARISH",
                      "trend_15m": "BEARISH"})
    assert bt.get_signal(row3) == "SHORT"
