"""Shadow outcome simulator, report, cost units and aligned correlation."""

import json
import sqlite3

import numpy as np
import pandas as pd
import pytest

import config
import cost_model
import db
import exposure_filter
import shadow_ledger
import shadow_report
import shadow_simulator as sim
from tests.helpers import EVENT_PRICE_EVENTS, build_legacy_db

SIGNAL = "2026-12-08T10:00:00+00:00"
ENTRY = pd.Timestamp("2026-12-08T10:01:00+00:00")
FLAT = (100.0, 100.2, 99.8, 100.0)


@pytest.fixture
def short_hold(monkeypatch):
    monkeypatch.setitem(config.MAX_HOLD_MINUTES, "CRYPTO", 10)
    monkeypatch.setitem(config.MAX_HOLD_MINUTES, "FOREX", 10)


def candles(specs, start=ENTRY):
    index = pd.date_range(start, periods=len(specs), freq="1min", tz="UTC")
    return pd.DataFrame({
        "open_time": index,
        "open": [s[0] for s in specs], "high": [s[1] for s in specs],
        "low": [s[2] for s in specs], "close": [s[3] for s in specs],
    })


def cand(**over):
    base = {
        "id": 1, "market": "CRYPTO", "symbol": "BTCUSDT",
        "direction": "LONG", "entry": 100.0, "stop_loss": 99.0,
        "tp1": 102.0, "tp2": 103.0, "tp3": 104.0, "risk_distance": 1.0,
        "signal_time": SIGNAL,
        "costs": {"cost_r": 0.4, "basis": {"fee": "ESTIMATE"}},
    }
    base.update(over)
    return base


LATE = pd.Timestamp("2026-12-09T12:00:00+00:00")


def run(frame, candidate=None, now=LATE):
    return sim.simulate_candidate(candidate or cand(), frame, now)


# ---------------------------------------------------------------------
# Timing and look-ahead
# ---------------------------------------------------------------------

def test_signal_candle_and_earlier_candles_are_never_used(short_hold):
    before = candles(
        [(100, 100, 90, 100)] * 2,  # would stop the trade
        start=pd.Timestamp("2026-12-08T09:59:00+00:00"),
    )
    body = candles([FLAT] * 10)
    frame = pd.concat([before, body], ignore_index=True)
    result = run(frame)
    assert result["outcome"] == sim.TIMEOUT
    assert result["candles_used"] == 10
    assert result["entry_time"] == ENTRY.isoformat()


def test_first_candle_is_the_one_after_the_signal_candle(short_hold):
    frame = candles([(100, 100.5, 98.5, 99)] + [FLAT] * 9)
    result = run(frame)
    assert result["outcome"] == sim.STOP_LOSS
    assert result["stop_time"] == ENTRY.isoformat()


def test_candles_not_closed_at_now_are_ignored(short_hold):
    frame = candles([FLAT] * 3 + [(100, 100, 98, 98.5)])
    now = ENTRY + pd.Timedelta(minutes=3)  # 10:04: candle 10:04 is open
    result = sim.simulate_candidate(cand(), frame, now)
    assert result["final"] is False
    assert result["outcome"] == "PENDING"
    assert result["candles_used"] == 3


def test_candles_after_the_deadline_are_ignored(short_hold):
    frame = candles([FLAT] * 10 + [(100, 100, 90, 90)])
    result = run(frame)
    assert result["outcome"] == sim.TIMEOUT


def test_outcome_does_not_depend_on_data_after_the_resolution(short_hold):
    early = candles([FLAT, (100, 104.5, 99.9, 104)])
    later = candles(
        [FLAT, (100, 104.5, 99.9, 104), (104, 104, 50, 50), FLAT]
    )
    a, b = run(early), run(later)
    keys = ("outcome", "gross_r", "exit_time", "exit_price")
    assert {k: a[k] for k in keys} == {k: b[k] for k in keys}
    assert a["outcome"] == sim.TP3


# ---------------------------------------------------------------------
# Outcomes and R
# ---------------------------------------------------------------------

def test_tp3_gross_and_estimated_net_are_separate(short_hold):
    result = run(candles([FLAT, (100, 104.5, 99.9, 104)]))
    assert result["outcome"] == sim.TP3
    assert result["gross_r"] == 3.0
    assert result["cost_r"] == 0.4
    assert result["net_r_est"] == pytest.approx(2.6)
    assert result["net_r_est"] != result["gross_r"]
    assert result["cost_basis"] == "ESTIMATE"


def test_stop_loss_is_minus_one_r(short_hold):
    result = run(candles([FLAT, (100, 100.1, 98.9, 99)]))
    assert result["outcome"] == sim.STOP_LOSS
    assert result["gross_r"] == -1.0
    assert result["net_r_est"] == pytest.approx(-1.4)
    assert result["exit_price"] == 99.0


def test_same_candle_stop_and_target_stop_wins(short_hold):
    result = run(candles([(100, 103.5, 98.5, 100)]))
    assert result["outcome"] == sim.STOP_LOSS
    assert result["same_candle_conflict"] is True
    assert result["gross_r"] == -1.0
    assert result["tp1_time"] is None  # the touched target is not counted


def test_same_candle_conflict_after_tp1_is_break_even(short_hold):
    frame = candles([(100, 102.5, 99.9, 102), (102, 103.5, 98.5, 100)])
    result = run(frame)
    assert result["outcome"] == sim.BREAK_EVEN
    assert result["gross_r"] == pytest.approx(0.0)
    assert result["same_candle_conflict"] is True
    assert result["tp2_time"] is None


def test_partial_tp2_then_stop(short_hold):
    frame = candles([
        (100, 102.5, 99.9, 102), (102, 103.5, 101.9, 103),
        (103, 103.2, 98.9, 99),
    ])
    result = run(frame)
    assert result["outcome"] == sim.PARTIAL_TP2
    assert result["gross_r"] == pytest.approx((2 + 3) / 3 - 1 / 3, abs=1e-4)
    assert result["tp1_time"] and result["tp2_time"]


def test_partial_tp1_at_timeout_is_marked_to_market(short_hold):
    frame = candles([(100, 102.5, 99.9, 102)] + [(102, 102.2, 100.8, 101)]
                    * 9)
    result = run(frame)
    assert result["outcome"] == sim.PARTIAL_TP1
    assert result["exit_reason"] == "TIMEOUT"
    # one third at +2R, two thirds marked at +1R
    assert result["gross_r"] == pytest.approx(2 / 3 + 2 / 3 * 1.0, abs=1e-4)


def test_timeout_without_targets(short_hold):
    frame = candles([(100, 100.6, 99.9, 100.5)] * 10)
    result = run(frame)
    assert result["outcome"] == sim.TIMEOUT
    assert result["gross_r"] == pytest.approx(0.5)
    assert result["exit_time"] == (
        ENTRY + pd.Timedelta(minutes=10)).isoformat()


def test_short_direction_mirrors(short_hold):
    short = cand(direction="SHORT", stop_loss=101.0, tp1=98.0, tp2=97.0,
                 tp3=96.0)
    win = run(candles([FLAT, (100, 100.1, 95.5, 96)]), short)
    loss = run(candles([FLAT, (100, 101.5, 99.9, 101)]), short)
    assert win["outcome"] == sim.TP3 and win["gross_r"] == 3.0
    assert loss["outcome"] == sim.STOP_LOSS


def test_running_position_is_pending_not_stored(short_hold):
    now = ENTRY + pd.Timedelta(minutes=5)
    result = sim.simulate_candidate(cand(), candles([FLAT] * 4), now)
    assert result["final"] is False
    assert sim.store(1, result) is False


def test_no_cost_data_gives_no_net_r(short_hold):
    result = run(candles([FLAT, (100, 104.5, 99.9, 104)]),
                 cand(costs=None))
    assert result["gross_r"] == 3.0
    assert result["net_r_est"] is None and result["cost_basis"] is None


# ---------------------------------------------------------------------
# Missing and invalid data
# ---------------------------------------------------------------------

def test_missing_candle_is_insufficient_data(short_hold):
    frame = candles([FLAT, FLAT, FLAT, FLAT])
    frame = frame.drop(index=2).reset_index(drop=True)  # drop 10:03
    result = run(frame)
    assert result["outcome"] == sim.INSUFFICIENT_DATA
    assert result["details"]["reason"] == "candle_gap"
    assert result["gross_r"] is None and result["net_r_est"] is None
    assert result["details"]["missing_from"] == (
        ENTRY + pd.Timedelta(minutes=2)).isoformat()


def test_missing_first_candle_is_insufficient_data(short_hold):
    frame = candles([FLAT] * 5, start=ENTRY + pd.Timedelta(minutes=1))
    assert run(frame)["outcome"] == sim.INSUFFICIENT_DATA


def test_resolution_before_a_gap_is_still_valid(short_hold):
    frame = candles([FLAT, (100, 104.5, 99.9, 104), FLAT, FLAT])
    frame = frame.drop(index=2).reset_index(drop=True)
    assert run(frame)["outcome"] == sim.TP3


def test_data_ending_before_the_deadline_is_insufficient(short_hold):
    result = run(candles([FLAT] * 4))
    assert result["outcome"] == sim.INSUFFICIENT_DATA
    assert result["details"]["reason"] == "data_ends_before_deadline"


def test_no_candles_at_all_after_the_deadline(short_hold):
    assert run(None)["outcome"] == sim.INSUFFICIENT_DATA
    assert run(candles([FLAT] * 3)[0:0])["outcome"] \
        == sim.INSUFFICIENT_DATA


def test_invalid_and_duplicate_candles_are_ambiguous(short_hold):
    bad = candles([FLAT, (100, 99, 101, 100)] + [FLAT] * 8)
    assert run(bad)["outcome"] == sim.AMBIGUOUS
    nan = candles([FLAT, (100, float("nan"), 99, 100)] + [FLAT] * 8)
    assert run(nan)["outcome"] == sim.AMBIGUOUS
    dup = candles([FLAT] * 10)
    dup = pd.concat([dup, dup.iloc[[3]]], ignore_index=True)
    assert run(dup)["outcome"] == sim.AMBIGUOUS


def test_invalid_levels_are_ambiguous(short_hold):
    broken = cand(stop_loss=101.0)  # stop above a LONG entry
    assert run(candles([FLAT] * 10), broken)["outcome"] == sim.AMBIGUOUS


def test_forex_weekend_gap_is_expected_but_other_gaps_are_not(
    monkeypatch,
):
    monkeypatch.setitem(config.MAX_HOLD_MINUTES, "FOREX", 6000)
    friday = "2026-12-11T21:40:00+00:00"
    base = {
        "market": "FOREX", "symbol": "EUR/USD", "signal_time": friday,
        "entry": 1.1, "stop_loss": 1.099, "tp1": 1.102, "tp2": 1.103,
        "tp3": 1.104, "risk_distance": 0.001,
    }
    a = candles([(1.1, 1.1002, 1.0998, 1.1)] * 14,
                start=pd.Timestamp("2026-12-11T21:41:00+00:00"))
    b = candles([(1.1, 1.1002, 1.0988, 1.0990)],
                start=pd.Timestamp("2026-12-13T22:05:00+00:00"))
    result = sim.simulate_candidate(
        cand(**base), pd.concat([a, b], ignore_index=True),
        pd.Timestamp("2026-12-14T09:00:00+00:00"),
    )
    assert result["outcome"] == sim.STOP_LOSS

    mid = cand(**{**base, "signal_time": "2026-12-09T10:00:00+00:00"})
    res = sim.simulate_candidate(
        mid, candles([(1.1, 1.1002, 1.0998, 1.1)] * 2 +
                     [(1.1, 1.1002, 1.0998, 1.1)],
                     start=pd.Timestamp("2026-12-09T10:01:00+00:00")
                     ).drop(index=1),
        pd.Timestamp("2026-12-14T09:00:00+00:00"),
    )
    assert res["outcome"] == sim.INSUFFICIENT_DATA


def test_forex_closure_window():
    assert sim.forex_closed(pd.Timestamp("2026-12-11T22:00:00+00:00"))
    assert sim.forex_closed(pd.Timestamp("2026-12-12T12:00:00+00:00"))
    assert not sim.forex_closed(pd.Timestamp("2026-12-13T22:30:00+00:00"))
    assert not sim.forex_closed(pd.Timestamp("2026-12-10T12:00:00+00:00"))


# ---------------------------------------------------------------------
# Persistence: duplicates, restart, isolation
# ---------------------------------------------------------------------

def add_candidate(tmp_db, key="c1", signal=SIGNAL, symbol="BTCUSDT",
                  market="CRYPTO", direction="LONG", score=85,
                  regime="TRENDING", state="UPTREND", verdict="GOOD",
                  too_late=False, passed=None, costs=None, exposure=None):
    db.ensure_ready()
    sign = 1 if direction == "LONG" else -1
    costs = costs or {"cost_r": 0.4, "basis": {"fee": "ESTIMATE"}}

    with db.transaction() as conn:
        shadow_ledger.ensure_table(conn)
        conn.execute(
            "INSERT INTO shadow_candidates (candidate_key, recorded_at, "
            "signal_time, market, symbol, direction, entry, stop_loss, "
            "tp1, tp2, tp3, risk_distance, legacy_score, score_breakdown, "
            "score_passed, rejection_reason, regime, regime_detail, "
            "structure, entry_quality, exposure, costs, strategy_version, "
            "module_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?)",
            (key, signal, signal, market, symbol, direction, 100.0,
             100.0 - sign, 100.0 + 2 * sign, 100.0 + 3 * sign,
             100.0 + 4 * sign, 1.0, score, "{}",
             int(score >= 80) if passed is None else passed, None,
             regime, "{}", json.dumps({"state": state}),
             json.dumps({"verdict": verdict, "too_late": too_late}),
             json.dumps(exposure), json.dumps(costs), "legacy-v1", 1),
        )


def provider_from(frame):
    def provider(market, symbol, start, end):
        data = frame[(frame["open_time"] >= start)
                     & (frame["open_time"] < end)]
        return data.copy()

    return provider


def test_duplicate_jobs_store_one_outcome(tmp_db, short_hold):
    add_candidate(tmp_db)
    provider = provider_from(candles([FLAT, (100, 104.5, 99.9, 104)]))
    first = sim.run_pending(provider, LATE)
    second = sim.run_pending(provider, LATE)
    assert first["finalized"] == 1 and second["examined"] == 0
    assert len(sim.list_outcomes()) == 1


def test_storing_twice_is_ignored(tmp_db, short_hold):
    add_candidate(tmp_db)
    result = run(candles([FLAT, (100, 104.5, 99.9, 104)]))
    assert sim.store(1, result) is True
    assert sim.store(1, result) is False
    # an outcome never changes afterwards, even with different data
    other = run(candles([FLAT, (100, 100.1, 98.9, 99)]))
    assert sim.store(1, other) is False
    assert sim.list_outcomes()[0]["outcome"] == sim.TP3


def test_restart_recovers_a_running_candidate(tmp_db, short_hold):
    add_candidate(tmp_db)
    frame = candles([FLAT] * 12)
    soon = ENTRY + pd.Timedelta(minutes=4)
    one = sim.run_pending(provider_from(frame), soon)
    assert one["pending"] == 1 and sim.list_outcomes() == []
    # "restart": nothing is kept in memory, the next run starts clean
    two = sim.run_pending(provider_from(frame), LATE)
    assert two["finalized"] == 1
    assert sim.list_outcomes()[0]["outcome"] == sim.TIMEOUT


def test_one_failing_candidate_does_not_stop_the_others(
    tmp_db, short_hold
):
    add_candidate(tmp_db, key="c1", symbol="BTCUSDT")
    add_candidate(tmp_db, key="c2", symbol="ETHUSDT")
    frame = candles([FLAT, (100, 104.5, 99.9, 104)])

    def provider(market, symbol, start, end):
        if symbol == "BTCUSDT":
            raise RuntimeError("network down")

        return provider_from(frame)(market, symbol, start, end)

    summary = sim.run_pending(provider, LATE)
    assert summary["errors"] == 1 and summary["finalized"] == 1
    assert [p["symbol"] for p in sim.pending_candidates()] == ["BTCUSDT"]


def test_simulator_never_touches_historical_tables(tmp_db, short_hold):
    build_legacy_db(tmp_db, events_sql=EVENT_PRICE_EVENTS,
                    event_prices=[104.0, 104.0, 51.0, 51.0])
    db.reset_ready_cache()
    db.ensure_ready()
    con = sqlite3.connect(str(tmp_db))
    snapshot = {
        t: con.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
        for t in ("tracked_signals", "signal_events", "subscribers")
    }
    con.close()
    add_candidate(tmp_db)
    sim.run_pending(provider_from(candles([FLAT, (100, 104.5, 99.9, 104)])),
                    LATE)
    con = sqlite3.connect(str(tmp_db))

    for table, rows in snapshot.items():
        assert rows == con.execute(
            f"SELECT * FROM {table} ORDER BY 1").fetchall()

    columns = [r[1] for r in con.execute(
        "PRAGMA table_info(signal_events)")]
    assert "event_price" in columns
    con.close()
    db.reset_ready_cache()
    db.ensure_ready()  # restart with the extra tables is fine


def test_backup_covers_outcomes(tmp_db, short_hold):
    add_candidate(tmp_db)
    sim.run_pending(provider_from(candles([FLAT, (100, 104.5, 99.9, 104)])),
                    LATE)
    con = sqlite3.connect(str(tmp_db))
    backup = sqlite3.connect(":memory:")
    con.backup(backup)
    assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert backup.execute(
        "SELECT COUNT(*) FROM shadow_outcomes").fetchone()[0] == 1
    con.close()
    backup.close()


# ---------------------------------------------------------------------
# Cost units
# ---------------------------------------------------------------------

def test_crypto_components_sum_to_the_total_without_double_counting():
    r = cost_model.crypto_cost(
        100.0, 0.5, fee_rate=0.001, spread_price=0.02,
        slippage_rate=0.0005,
    )
    assert r["fee_r"] + r["spread_r"] + r["slippage_r"] \
        == pytest.approx(r["cost_r"], abs=1e-3)
    assert r["total_cost_price"] == pytest.approx(
        r["entry_fee"] + r["exit_fee"] + r["spread"] + r["slippage"])
    assert r["cost_r"] == pytest.approx(r["total_cost_price"] / 0.5)
    assert r["risk_pct_of_entry"] == pytest.approx(0.5)


def test_half_spread_is_not_charged_twice_when_entry_is_the_ask():
    full = cost_model.crypto_cost(100.0, 0.5, spread_price=0.04)
    half = cost_model.crypto_cost(
        100.0, 0.5, spread_price=0.04, entry_includes_half_spread=True)
    assert full["spread"] == pytest.approx(0.04)
    assert half["spread"] == pytest.approx(0.02)
    assert half["spread_quoted"] == pytest.approx(0.04)
    assert half["entry_includes_half_spread"] is True


def test_forex_units_pips_price_and_r():
    r = cost_model.forex_cost(
        "EUR/USD", 0.0010, spread_pips=1.0, slippage_pips=0.2,
        commission_pips=0.5)
    assert r["pip_size"] == 0.0001 and r["risk_pips"] == 10.0
    assert r["spread_r"] == pytest.approx(0.1)
    assert r["slippage_r"] == pytest.approx(0.04)
    assert r["commission_r"] == pytest.approx(0.05)
    assert r["cost_r"] == pytest.approx(0.19)
    assert r["spread_r"] + r["slippage_r"] + r["commission_r"] \
        == pytest.approx(r["cost_r"])
    jpy = cost_model.forex_cost("USD/JPY", 0.10, spread_pips=1.0,
                                slippage_pips=0.0, commission_pips=0.0)
    assert jpy["total_cost_price"] == pytest.approx(0.01)
    assert jpy["cost_r"] == pytest.approx(0.1)
    half = cost_model.forex_cost("EUR/USD", 0.001, spread_pips=1.0,
                                 slippage_pips=0, commission_pips=0,
                                 entry_includes_half_spread=True)
    assert half["total_cost_pips"] == pytest.approx(0.5)


def test_why_the_synthetic_example_cost_2_87_r():
    """Fees alone are 0.2% round trip; the stop was only 0.108% away."""
    r = cost_model.crypto_cost(198.6248, 0.21487)
    assert r["risk_pct_of_entry"] == pytest.approx(0.1082, abs=1e-3)
    assert r["fee_r"] == pytest.approx(1.849, abs=0.01)
    assert r["cost_r"] == pytest.approx(2.8655, abs=0.01)
    assert set(r["basis"].values()) == {cost_model.ESTIMATE}


# ---------------------------------------------------------------------
# Aligned correlation
# ---------------------------------------------------------------------

def price_frame(seed, n=200, start="2026-12-08T00:00:00+00:00", noise=0.0):
    rng = np.random.default_rng(seed)
    rets = rng.normal(0, 0.002, n)
    return pd.DataFrame({
        "open_time": pd.date_range(start, periods=n, freq="1min",
                                   tz="UTC"),
        "close": 100 * np.exp(np.cumsum(rets)),
    }), rets


def test_alignment_uses_timestamps_not_positions():
    a, rets = price_frame(1)
    b = a.copy()
    b["close"] = 50 * np.exp(np.cumsum(rets))
    shifted = b.iloc[20:].reset_index(drop=True)  # starts 20 min later
    result = exposure_filter.aligned_correlation(a, shifted)
    assert result["status"] == "OK" and result["value"] > 0.99
    assert result["n"] == 179


def test_insufficient_overlap_is_explicit():
    a, _ = price_frame(1)
    b, _ = price_frame(2, start="2026-12-09T00:00:00+00:00")
    result = exposure_filter.aligned_correlation(a, b)
    assert result == {"value": None, "n": 0, "status": "INSUFFICIENT_DATA"}
    tiny, _ = price_frame(1, n=30)
    assert exposure_filter.aligned_correlation(tiny, tiny)["status"] \
        == "INSUFFICIENT_DATA"


def test_aligned_correlation_ignores_candles_after_as_of():
    a, rets = price_frame(1)
    other = np.random.default_rng(7).normal(0, 0.002, len(a))
    b = a.copy()
    b["close"] = 80 * np.exp(np.cumsum(rets))
    cut = a["open_time"].iloc[120]
    base = exposure_filter.aligned_correlation(a, b, as_of=cut)
    changed = b.copy()
    changed.loc[changed.index[121:], "close"] = (
        80 * np.exp(np.cumsum(other))[121:])
    again = exposure_filter.aligned_correlation(a, changed, as_of=cut)
    assert base == again


def test_a_gap_is_not_turned_into_one_large_return():
    a, _ = price_frame(1)
    gapped = a.drop(index=range(50, 60)).reset_index(drop=True)
    returns = exposure_filter.returns_by_time(gapped)
    assert a["open_time"].iloc[60] not in returns.index
    assert a["open_time"].iloc[61] in returns.index


def test_zero_variance_series_has_no_correlation():
    a, _ = price_frame(1)
    flat = a.copy()
    flat["close"] = 100.0
    assert exposure_filter.aligned_correlation(a, flat)["status"] \
        in ("ZERO_VARIANCE", "INSUFFICIENT_DATA")


def test_cache_is_lost_on_restart_and_pairs_fall_back_to_no_data():
    shadow_ledger.clear_cache()
    a, _ = price_frame(1)
    pair = exposure_filter.assess_pair(
        {"symbol": "A", "direction": "LONG"},
        {"symbol": "B", "direction": "LONG"}, a, None)
    assert pair["status"] == "NO_DATA" and pair["data_status"] == "NO_DATA"


# ---------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------

def row(i, symbol="BTCUSDT", score=85, outcome="TP3", gross=3.0, net=2.6,
        regime="TRENDING", state="UPTREND", verdict="GOOD", late=False,
        minute=0, market="CRYPTO", direction="LONG", exit_time=None):
    start = pd.Timestamp("2026-01-01T00:00:00+00:00")
    when = start + pd.Timedelta(days=i, minutes=minute)
    return {
        "id": i, "market": market, "symbol": symbol,
        "direction": direction, "signal_time": when.isoformat(),
        "legacy_score": score, "score_passed": int(score >= 80),
        "regime": regime, "structure": {"state": state},
        "entry_quality": {"verdict": verdict, "too_late": late},
        "exposure": {"correlated_with": []},
        "outcome": outcome, "gross_r": gross, "net_r_est": net,
        "exit_time": exit_time or (when + pd.Timedelta(minutes=30))
        .isoformat(),
    }


def test_few_samples_make_no_comparison_or_claim():
    rows = [row(i) for i in range(5)]
    report = shadow_report.build_report(rows)
    assert report["comparison"]["B1_vs_A"]["status"] == "NOT_COMPARABLE"
    assert "INSUFFICIENT SAMPLE" in report["sets"]["A_baseline"]["note"]
    assert "significan" not in json.dumps(report).replace(
        "not a significance test", "")


def test_sufficient_samples_give_a_descriptive_interval_only():
    rows = []

    for i in range(80):
        good = i % 2 == 0
        rows.append(row(
            i, outcome="TP3" if good else "STOP_LOSS",
            gross=3.0 if good else -1.0, net=2.6 if good else -1.4,
            regime="TRENDING" if good else "RANGING",
        ))

    report = shadow_report.build_report(rows)
    comparison = report["comparison"]["B1_vs_A"]
    assert comparison["status"] == "DESCRIPTIVE_ONLY"
    assert "not a significance test" in comparison["caveat"]
    assert report["sets"]["A_baseline"]["sample_ok"] is True


def test_b1_is_a_subset_of_a_and_b2_includes_rejected_scores():
    rows = [
        row(1, score=85), row(2, score=85, regime="RANGING"),
        row(3, score=70),  # rejected by the public score, passes filters
    ]
    report = shadow_report.build_report(rows)
    sets = report["sets"]
    assert sets["A_baseline"]["before_position_rule"] == 2
    assert sets["B1_baseline_and_filters"]["before_position_rule"] == 1
    assert sets["B2_filters_any_score"]["before_position_rule"] == 2


def test_filters_and_their_reasons():
    ok, _ = shadow_report.research_filter(row(1))
    assert ok
    bad, reasons = shadow_report.research_filter(
        row(1, regime="RANGING", state="DOWNTREND", late=True))
    assert not bad
    assert {"regime_not_trending", "structure_not_aligned",
            "entry_late_or_unknown"} <= set(reasons)
    short = row(1, direction="SHORT", state="DOWNTREND")
    assert shadow_report.research_filter(short)[0]


def test_position_rule_counts_overlapping_scans_once():
    first = row(1, minute=0, exit_time="2026-01-02T01:00:00+00:00")
    second = dict(row(1, minute=5), id=2)  # 5 min later, still open
    third = dict(row(1, minute=0), id=3,
                 signal_time="2026-01-02T01:10:00+00:00")  # in cooldown
    fourth = dict(row(1, minute=0), id=4,
                  signal_time="2026-01-02T01:31:00+00:00")
    kept = shadow_report.position_aware([first, second, third, fourth])
    assert [r["id"] for r in kept] == [1, 4]


def test_unsimulated_and_unpriced_outcomes_have_no_r():
    rows = [row(1), row(2, outcome="INSUFFICIENT_DATA", gross=None,
                        net=None),
            dict(row(3), outcome=None, gross_r=None, net_r_est=None)]
    summary = shadow_report.summarize(rows)
    assert summary["simulated"] == 2 and summary["priced"] == 1
    assert summary["unsimulated"] == 1
    assert summary["outcomes"]["INSUFFICIENT_DATA"] == 1
    assert summary["avg_gross_r"] == 3.0
    assert summary["net_basis"] == "ESTIMATE"


def test_breakdowns_cover_every_requested_dimension():
    rows = [row(1), row(2, symbol="ETHUSDT", score=92),
            row(3, market="FOREX", symbol="EUR/USD", direction="SHORT",
                state="DOWNTREND")]
    report = shadow_report.build_report(rows)
    breakdown = report["breakdown"]["A_baseline"]
    assert set(breakdown) == {
        "market", "symbol", "direction", "score_band", "regime",
        "structure_state", "structure_alignment", "entry_quality",
    }
    assert set(breakdown["score_band"]) == {"80-89", "90-100"}
    assert set(breakdown["market"]) == {"CRYPTO", "FOREX"}
    assert "CRYPTO:ETHUSDT" in breakdown["symbol"]


def test_cluster_duplicates_use_stored_correlation_without_provider():
    a = dict(row(1, symbol="BTCUSDT", score=90), exposure={
        "correlated_with": []})
    b = dict(row(2, symbol="ETHUSDT", score=82), exposure={
        "correlated_with": ["BTCUSDT"]})
    b["signal_time"] = a["signal_time"]
    shadow_report.mark_cluster_duplicates([a, b])
    assert a["cluster_duplicate"] is False
    assert b["cluster_duplicate"] is True


def test_cluster_duplicates_use_historical_returns_when_available():
    when = pd.Timestamp("2026-01-05T12:00:00+00:00")
    base, rets = price_frame(1, n=400, start="2026-01-05T08:00:00+00:00")
    follower = base.copy()
    follower["close"] = 50 * np.exp(np.cumsum(rets))
    independent, _ = price_frame(9, n=400, start="2026-01-05T08:00:00+00:00")
    frames = {"BTCUSDT": base, "ETHUSDT": follower, "SOLUSDT": independent}

    def provider(market, symbol, start, end):
        f = frames[symbol]
        return f[(f["open_time"] >= start) & (f["open_time"] < end)]

    def r(i, symbol, score):
        item = row(i, symbol=symbol, score=score)
        item["signal_time"] = when.isoformat()
        item["exposure"] = {"correlated_with": []}
        return item

    rows = [r(1, "BTCUSDT", 92), r(2, "ETHUSDT", 85), r(3, "SOLUSDT", 84)]
    shadow_report.mark_cluster_duplicates(rows, provider)
    flags = {x["symbol"]: x["cluster_duplicate"] for x in rows}
    assert flags == {"BTCUSDT": False, "ETHUSDT": True, "SOLUSDT": False}


def test_end_to_end_database_report(tmp_db, short_hold):
    add_candidate(tmp_db, key="c1", signal=SIGNAL)
    add_candidate(tmp_db, key="c2", signal=SIGNAL, symbol="ETHUSDT",
                  regime="RANGING")
    sim.run_pending(provider_from(candles([FLAT, (100, 104.5, 99.9, 104)])),
                    LATE)
    con = sqlite3.connect(str(tmp_db))
    rows = shadow_report.load_rows(con)
    con.close()
    assert len(rows) == 2 and all(r["outcome"] == "TP3" for r in rows)
    report = shadow_report.build_report(rows)
    assert report["totals"]["simulated"] == 2
    assert report["sets"]["B1_baseline_and_filters"][
        "before_position_rule"] == 1
    assert "SHADOW REPORT" in shadow_report.format_report(report)


def test_report_cli_reads_a_copy_read_only(tmp_db, short_hold, capsys):
    add_candidate(tmp_db)
    shadow_report.main([str(tmp_db)])
    out = capsys.readouterr().out
    assert json.loads(out)["totals"]["candidates"] == 1
