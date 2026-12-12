"""
Tests for the 15M validation CODE (shadow_backfill_15m.py and
shadow_simulator_15m.py). All data is SYNTHETIC. No historical validation
was run, nothing here is evidence of profitability, and the LEGACY
pipeline files are checked byte for byte.
"""
import hashlib
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import config
import entry_rules_15m as rules
import shadow_backfill_15m as bf
import shadow_simulator_15m as sim
import signal_engine_15m as eng
import signal_tracker as st
import strategy_15m as strat
from test_m15_entry_timing import DEADLINE, M, QUIET, minute_frame, monitor
from test_m15_entry_timing import publish
from test_m15_strategy import db_row

ROOT = Path(__file__).resolve().parent.parent
KEY = ("CRYPTO", "BTCUSDT")

LEGACY_PIPELINE_SHA256 = {
    "shadow_simulator.py":
        "14093967b0580aeec1b836fbaec2de5502e7fa153cd3a88800a262357c1f1851",
    "shadow_backfill.py":
        "0bb8b9efdd05a169ab35564bc3f6222e3f24136710e8f01449b1346c93336fe9",
    "shadow_validate.py":
        "c7969e15fb5b47c6637704155cbd31f65c4d1b7d6bfaa77b7c83f4b662c9a560",
    "validation_job.py":
        "b31f51a05c6f700df41101f013ef30baacb7e63acefc756f87e8c359a304b19f",
    "cost_model.py":
        "c77a2de39b79cbbf93e9c17adbc05fe6a6e40ec4c4c9089f4f7fbd4642fcda16",
    "shadow_ledger.py":
        "d33ea98521d5d1d7da3b08f7a2f23910d64b2e5ba8c6263f1e9bd20cf49ca8e9",
    "shadow_report.py":
        "02c99ffd0b9a7284ca79878a88b7a9362b6faddffa63787f972385753349ba3c",
}


@pytest.fixture(autouse=True)
def clean_engine(tmp_db):
    eng.reset_state()
    yield
    eng.reset_state()


def synthetic(seed=0, days=6, start="2026-11-20T00:00:00+00:00"):
    """SYNTHETIC regime-switching 1m candles (never real prices)."""
    rng = np.random.RandomState(seed)
    n = days * 1440
    t = pd.date_range(start, periods=n, freq="min", tz="UTC")
    blocks = n // 720 + 1
    drift = np.repeat(rng.choice([-1, 1], size=blocks)
                      * 0.00004 * rng.uniform(0.5, 2, size=blocks), 720)[:n]
    close = 100 * np.exp(np.cumsum(drift + rng.normal(0, 0.0007, n)))
    open_ = np.concatenate([[100], close[:-1]])
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.0003, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.0003, n)))

    return pd.DataFrame({
        "open_time": t, "open": open_, "high": high, "low": low,
        "close": close, "volume": rng.uniform(50, 150, n)})


def signature(rows):
    return [(r["market"], r["symbol"], r["decision_time"], r["reason"],
             None if r["signal"] is None else (
                 r["signal"]["direction"], r["signal"]["entry"],
                 r["signal"]["stop_loss"], r["signal"]["quality_score"]))
            for r in rows]


# ------------------------------------------------------------------
# LEGACY pipeline untouched
# ------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(LEGACY_PIPELINE_SHA256))
def test_legacy_validation_pipeline_files_are_byte_identical(name):
    digest = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
    assert digest == LEGACY_PIPELINE_SHA256[name], name


def test_new_modules_only_import_the_legacy_pipeline():
    for name in ("shadow_backfill_15m.py", "shadow_simulator_15m.py"):
        text = (ROOT / name).read_text()
        assert "validation_job" not in text.replace("NOT wired into "
                                                    "validation_job.py", "")
        assert "sqlite3" not in text and "import db" not in text
        assert "open(" not in text and "write_text" not in text


# ------------------------------------------------------------------
# no look-ahead in the replayed decisions
# ------------------------------------------------------------------

def test_replay_produces_candidates_and_records_every_reason():
    rows = bf.replay_decisions({KEY: synthetic(0)})
    reasons = {r["reason"] for r in rows}

    assert "qualified" in reasons and "no_direction" in reasons
    assert "INSUFFICIENT_DATA" in reasons       # warm-up is excluded
    warm = [r for r in rows if r["reason"] == "INSUFFICIENT_DATA"]
    assert len(warm) >= config.M15_MIN_CANDLES - 1
    assert all(r["signal"] is None for r in warm)


def test_decisions_do_not_depend_on_anything_after_the_decision_time():
    frame = synthetic(1)
    full = bf.replay_decisions({KEY: frame})
    cut = frame["open_time"].iloc[3 * 1440]            # keep 3 days

    truncated = bf.replay_decisions({KEY: frame[frame["open_time"] < cut]})
    mutated = frame.copy()
    after = mutated["open_time"] >= cut
    rng = np.random.RandomState(99)
    for column in ("open", "high", "low", "close"):
        mutated.loc[after, column] = mutated.loc[after, column] * (
            1 + rng.uniform(-0.2, 0.2, after.sum()))
    mutated_rows = bf.replay_decisions({KEY: mutated})

    limit = (cut).isoformat()
    keep = lambda rows: [r for r in rows if pd.Timestamp(
        r["decision_time"]) <= pd.Timestamp(limit)]
    assert len(keep(full)) > 100
    assert signature(keep(full)) == signature(truncated)[:len(keep(full))]
    assert signature(keep(full)) == signature(keep(mutated_rows))


def test_replayed_decision_equals_the_live_scanner_decision(
        tmp_db, monkeypatch):
    frame = synthetic(2)
    m1 = bf.base.prepare_candles(frame)
    view = bf.base.ClosedView(m1)
    rows = [r for r in bf.replay_decisions({KEY: frame})
            if r["reason"] == "qualified"]
    assert len(rows) >= 10
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)

    for row in rows[:10]:
        t = pd.Timestamp(row["decision_time"])
        live = eng.analyze_symbol_15m(
            "BTCUSDT", "CRYPTO",
            lambda s, t=t: view.frame(15, t, config.CRYPTO_CANDLE_LIMIT), t)
        assert live is not None
        for field in ("direction", "entry", "stop_loss", "tp1", "tp2", "tp3",
                      "quality_score", "valid_until", "signal_key"):
            assert live[field] == row["signal"][field], field


def test_replay_uses_only_closed_15m_candles_at_each_time():
    frame = synthetic(3, days=3)
    seen = []
    original = strat.analyze_15m

    def spy(window, symbol, market, now=None):
        if len(window):
            seen.append((pd.Timestamp(now), window["open_time"].iloc[-1]))
        return original(window, symbol, market, now)

    import shadow_backfill_15m
    shadow_backfill_15m.strat.analyze_15m = spy
    try:
        bf.replay_decisions({KEY: frame})
    finally:
        shadow_backfill_15m.strat.analyze_15m = original

    assert seen
    assert all(last + strat.CANDLE <= now for now, last in seen)


# ------------------------------------------------------------------
# simulator: stages and rules
# ------------------------------------------------------------------

CANDIDATE = {
    "market": "CRYPTO", "symbol": "BTCUSDT", "direction": "LONG",
    "entry": 100.0, "stop_loss": 97.0, "tp1": 106.0, "tp2": 109.0,
    "tp3": 112.0, "risk_distance": 3.0,
    "candle_open": "2026-12-08T10:00:00+00:00",
    "candle_close": "2026-12-08T10:15:00+00:00",
    "valid_until": "2026-12-08T10:30:00+00:00",
}
ONE = pd.Timestamp("2026-12-08T09:50:00+00:00")


def frame(rows, start="2026-12-08T09:50:00+00:00"):
    return minute_frame(rows, start)


def history_until(minute_count_before_entry, extra):
    """1m candles from 09:50, quiet below the entry, then `extra`."""
    quiet = [(99.0, 99.5, 98.8, 99.2)] * minute_count_before_entry

    return frame(quiet + extra)


def run(candles, now="2026-12-08T11:00:00+00:00", latency=0, cost_fn=None):
    return sim.simulate_m15_candidate(
        CANDIDATE, candles, pd.Timestamp(now), latency, cost_fn)


def test_fill_then_tp3_with_fill_after_the_two_minute_cutoff():
    # quiet 09:50..10:19 (30 candles), 10:20 touches entry, then ramp.
    up = [(99.5, 100.5, 99.0, 100.2),
          (100.2, 106.5, 100.0, 106.0),
          (106.0, 112.5, 105.5, 112.0)]
    result = run(history_until(30, up))

    assert result["outcome"] == "TP3" and result["stage"] == "position"
    assert result["fill_time"] == "2026-12-08T10:20:00+00:00"
    assert result["gross_r"] == 3.0
    assert result["net_r_est"] is not None
    assert result["net_r_est"] < result["gross_r"]
    assert result["cost_basis"] == sim.COST_BASIS


def test_candles_before_publication_plus_two_minutes_never_fill():
    touching = (99.5, 101.0, 99.0, 100.5)
    # 09:50..10:14 quiet (price below entry at publication), then candles
    # 10:15..10:17 touch the entry (inside the 2-minute cutoff), 10:18 on is
    # quiet again, never fills.
    rows = [(99.0, 99.5, 98.8, 99.2)] * 25 + [touching] * 3 \
        + [QUIET] * 12
    result = run(frame(rows), now="2026-12-08T10:31:00+00:00")

    assert result["outcome"] == "EXPIRED"
    assert result["reason"] == rules.REASON_NOT_REACHED
    assert result["fill_time"] is None


def test_price_already_passed_the_entry_cancels_at_publication():
    rows = [(99.0, 99.5, 98.8, 99.2)] * 24 + [(100.0, 101.0, 99.9, 100.8)]
    result = run(frame(rows))                      # last close 100.8 > 100

    assert result["outcome"] == "CANCELLED"
    assert result["stage"] == "approach"
    assert result["reason"] == rules.REASON_PRICE_PASSED


def test_missing_current_price_cancels():
    result = run(frame([(99.0, 99.5, 98.8, 99.2)] * 3))   # ends 09:52

    assert result["outcome"] == "CANCELLED"
    assert result["reason"] == rules.REASON_NO_PRICE


def test_latency_that_leaves_less_than_two_minutes_cancels():
    rows = [(99.0, 99.5, 98.8, 99.2)] * 40
    assert run(frame(rows), latency=13 * 60)["outcome"] != "CANCELLED"

    late = run(frame(rows), latency=13 * 60 + 1)
    assert late["outcome"] == "CANCELLED"
    assert late["stage"] == "reaction"
    assert late["reason"] == rules.REASON_NO_REACTION


def test_stop_before_entry_cancels_without_a_loss():
    rows = [(99.0, 99.5, 98.8, 99.2)] * 30 + [(98.0, 98.5, 96.5, 97.0)]
    result = run(frame(rows))

    assert result["outcome"] == "CANCELLED"
    assert result["reason"] == rules.REASON_STOP_FIRST
    assert result["gross_r"] is None


def test_entry_and_stop_in_one_candle_is_cancelled_as_ambiguous():
    rows = [(99.0, 99.5, 98.8, 99.2)] * 30 + [(98.0, 101.0, 96.0, 97.5)]
    result = run(frame(rows))

    assert result["outcome"] == "CANCELLED"
    assert result["reason"] == rules.REASON_AMBIGUOUS


def test_position_stop_after_fill_is_a_priced_loss():
    rows = [(99.0, 99.5, 98.8, 99.2)] * 30 + [
        (99.5, 100.5, 99.0, 100.2), (100.2, 100.4, 96.5, 97.0)]
    result = run(frame(rows))

    assert result["outcome"] == "STOP_LOSS"
    assert result["gross_r"] == -1.0
    assert result["net_r_est"] < -1.0


def test_fill_candle_is_evaluated_as_a_post_entry_candle():
    """Same rule as the live tracker: entry and TP3 in the fill candle."""
    rows = [(99.0, 99.5, 98.8, 99.2)] * 30 + [
        (100.0, 113.0, 99.9, 112.5)]          # opens AT the entry
    result = run(frame(rows))

    assert result["fill_time"] == "2026-12-08T10:20:00+00:00"
    assert result["outcome"] == "TP3"


def test_gap_inside_the_entry_window_is_insufficient_data():
    rows = [(99.0, 99.5, 98.8, 99.2)] * 30
    candles = frame(rows)
    candles = candles[candles["open_time"] != pd.Timestamp(
        "2026-12-08T10:22:00+00:00")].copy()
    tail = frame([(99.0, 99.5, 98.8, 99.2)] * 12,
                 start="2026-12-08T10:23:00+00:00")
    candles = pd.concat([candles, tail], ignore_index=True)
    result = run(candles, now="2026-12-08T10:45:00+00:00")

    assert result["outcome"] == "INSUFFICIENT_DATA"
    assert result["reason"] == "candle_gap_in_entry_window"


def test_future_candles_are_ignored_by_now():
    rows = [(99.0, 99.5, 98.8, 99.2)] * 30 + [
        (99.5, 100.5, 99.0, 100.2)]                 # 10:20 touches
    candles = frame(rows)
    before_fill = run(candles, now="2026-12-08T10:20:00+00:00")
    after_fill = run(candles, now="2026-12-08T10:21:00+00:00")

    assert before_fill["outcome"] == "PENDING" and not before_fill["final"]
    assert after_fill["fill_time"] == "2026-12-08T10:20:00+00:00"


# ------------------------------------------------------------------
# simulator == live tracker on the same 1m sequences
# ------------------------------------------------------------------

SCENARIOS = {
    "fill_tp3": [QUIET] * 3 + [(99.5, 100.5, 99.0, 100.2),
                               (100.2, 106.5, 100.0, 106.0),
                               (106.0, 112.5, 105.5, 112.0)],
    "fill_stop": [QUIET] * 3 + [(99.5, 100.5, 99.0, 100.2),
                                (100.2, 100.4, 96.5, 97.0)],
    "stop_first": [QUIET] * 3 + [(98.0, 98.5, 96.5, 97.0)],
    "ambiguous": [QUIET] * 3 + [(98.0, 101.0, 96.0, 97.5)],
    "never_filled": [QUIET] * 12,
}
TRACKER_TO_SIM = {
    "fill_tp3": ("TP3", "TP3"),
    "fill_stop": ("STOP_LOSS", "STOP_LOSS"),
    "stop_first": ("EXPIRED", "CANCELLED"),
    "ambiguous": ("AMBIGUOUS", "CANCELLED"),
    "never_filled": ("EXPIRED", "EXPIRED"),
}


@pytest.mark.pending_model
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_simulator_matches_the_live_tracker(tmp_db, monkeypatch, name):
    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    result, _ = publish(monkeypatch, published)
    sid = result["signal_id"]
    rows = SCENARIOS[name]
    start = "2026-12-08T10:18:00+00:00"        # first usable minute is 10:19
    ones = minute_frame(rows, start)
    events = monitor(sid, ones)
    kinds = [e["type"] for e in events]
    tracker_last, sim_expected = TRACKER_TO_SIM[name]

    # Same sequence for the simulator, preceded by quiet history so a
    # current price exists at publication.
    history = minute_frame([QUIET] * 28, "2026-12-08T09:50:00+00:00")
    candles = pd.concat([history, ones], ignore_index=True)
    if name == "never_filled":
        candles = pd.concat([candles, minute_frame(
            [QUIET] * 6, "2026-12-08T10:30:00+00:00")], ignore_index=True)
        events = events + [e for e in [st.expire_overdue(
            sid, now=DEADLINE.to_pydatetime())] if e]
        kinds = [e["type"] for e in events]
    simulated = sim.simulate_m15_candidate(
        {**CANDIDATE}, candles, pd.Timestamp("2026-12-08T11:30:00+00:00"),
        latency_seconds=90)

    assert kinds[-1] == tracker_last, (name, kinds)
    assert simulated["outcome"] == sim_expected, (name, simulated)

    if "ENTRY_REACHED" in kinds:
        entry = [e for e in events if e["type"] == "ENTRY_REACHED"][0]
        assert pd.Timestamp(entry["event_time"]).isoformat() == \
            simulated["fill_time"]


# ------------------------------------------------------------------
# live rules in the replay: one open signal per symbol + 30 min cooldown
# ------------------------------------------------------------------

def cand(open_iso, close_iso=None, **over):
    start = pd.Timestamp(open_iso)
    close = pd.Timestamp(close_iso) if close_iso else start + 15 * M
    return {**CANDIDATE, "strategy": "M15_ONLY_V1", "quality_score": 80.0,
            "candle_open": start.isoformat(),
            "candle_close": close.isoformat(),
            "valid_until": (close + 15 * M).isoformat(),
            "signal_key": "M15_ONLY_V1|CRYPTO|BTCUSDT|LONG|"
            + start.isoformat(), **over}


def qualified_row(candidate, market="CRYPTO", symbol="BTCUSDT"):
    return {"market": market, "symbol": symbol, "reason": "qualified",
            "signal": candidate}


def series(spikes, start="2026-12-08T09:50:00+00:00", minutes=190):
    base = pd.Timestamp(start)
    quiet = (99.0, 99.5, 98.8, 99.2)
    rows = [spikes.get((base + i * M).strftime("%H:%M"), quiet)
            for i in range(minutes)]

    return minute_frame(rows, start)


FILL_100 = (99.5, 100.5, 99.0, 100.2)
TP3_BAR = (99.2, 113.0, 99.0, 112.5)
A_SPIKES = {"10:20": FILL_100, "10:40": TP3_BAR}
END = pd.Timestamp("2026-12-08T13:00:00+00:00")


def run_rules(rows, spikes, **kw):
    candles = {KEY: series(spikes)}

    return bf.simulate_signals(rows, candles, END, **kw)


def stage_reason(result):
    return (result["stage"], result["outcome"], result["reason"])


def test_overlapping_signal_and_cooldown_are_refused_like_live():
    rows = [qualified_row(cand("2026-12-08T10:00:00+00:00")),   # A pub 10:15
            qualified_row(cand("2026-12-08T10:15:00+00:00")),   # B pub 10:30
            qualified_row(cand("2026-12-08T10:30:00+00:00")),   # C pub 10:45
            qualified_row(cand("2026-12-08T11:00:00+00:00"))]   # D pub 11:15
    a, b, c, d = run_rules(rows, A_SPIKES)

    assert (a["stage"], a["outcome"]) == ("position", "TP3")
    assert a["details"]["exit_time"] == "2026-12-08T10:41:00+00:00"
    assert stage_reason(b) == ("rules", "CANCELLED", "open_signal_exists")
    assert stage_reason(c) == ("rules", "CANCELLED", "cooldown")
    assert c["details"]["cooldown_ends"] == "2026-12-08T11:10:00+00:00"
    assert d["stage"] != "rules"                    # 11:15 >= 11:10


def test_cooldown_boundary_is_exact_and_refused_signals_start_no_cooldown():
    a = cand("2026-12-08T10:00:00+00:00")
    refused = cand("2026-12-08T10:30:00+00:00")             # pub 10:45
    exact = cand("2026-12-08T10:55:00+00:00")               # pub 11:10:00
    rows = [qualified_row(x) for x in (a, refused, exact)]
    out = run_rules(rows, A_SPIKES)
    assert stage_reason(out[1])[2] == "cooldown"
    assert out[2]["stage"] != "rules"           # 11:10:00 == end: allowed

    just_before = cand("2026-12-08T10:54:00+00:00",
                       "2026-12-08T11:09:59+00:00")
    out = run_rules([qualified_row(a), qualified_row(just_before)],
                    A_SPIKES)
    assert stage_reason(out[1]) == ("rules", "CANCELLED", "cooldown")


def test_cancelled_before_registration_blocks_nothing():
    """Price already past the entry at publication: never registered live,
    so the next candidate is neither 'open' nor in cooldown."""
    spikes = {"10:14": (100.0, 101.0, 99.9, 100.8)}         # close > entry
    rows = [qualified_row(cand("2026-12-08T10:00:00+00:00")),
            qualified_row(cand("2026-12-08T10:15:00+00:00"))]
    first, second = run_rules(rows, spikes)

    assert stage_reason(first)[:2] == ("approach", "CANCELLED")
    assert second["stage"] != "rules"


def test_an_expired_signal_starts_the_cooldown_from_its_deadline():
    rows = [qualified_row(cand("2026-12-08T10:00:00+00:00")),   # expires 10:30
            qualified_row(cand("2026-12-08T10:15:00+00:00")),   # pub 10:30
            qualified_row(cand("2026-12-08T10:30:00+00:00")),   # pub 10:45
            qualified_row(cand("2026-12-08T10:45:00+00:00"))]   # pub 11:00
    a, b, c, d = run_rules(rows, {})

    assert stage_reason(a)[:2] == ("entry", "EXPIRED")
    assert stage_reason(b)[2] == "cooldown"           # deadline known 10:30
    assert stage_reason(c)[2] == "cooldown"
    assert d["stage"] != "rules"                       # 11:00 == 10:30 + 30


def test_rules_can_be_switched_off_and_the_summary_says_so():
    rows = [qualified_row(cand("2026-12-08T10:00:00+00:00")),
            qualified_row(cand("2026-12-08T10:15:00+00:00"))]
    on = run_rules(rows, A_SPIKES)
    off = run_rules(rows, A_SPIKES, enforce_rules=False)

    assert on[1]["stage"] == "rules" and off[1]["stage"] != "rules"
    assert bf.summarize(rows, on, "SYNTHETIC")["position_rules_applied"]
    summary = bf.summarize(rows, off, "SYNTHETIC", rules_applied=False)
    assert summary["position_rules_applied"] is False
    assert summary["rules_refused"] == 0


def test_rules_use_only_what_was_known_at_publication_time():
    """The rule outcome of every candidate must not change when the data
    after ITS publication time is removed (prefix consistency)."""
    rows = [qualified_row(cand("2026-12-08T10:00:00+00:00")),
            qualified_row(cand("2026-12-08T10:15:00+00:00")),
            qualified_row(cand("2026-12-08T10:30:00+00:00")),
            qualified_row(cand("2026-12-08T10:45:00+00:00")),
            qualified_row(cand("2026-12-08T11:00:00+00:00"))]
    full = run_rules(rows, A_SPIKES)

    for k, row in enumerate(rows):
        published = pd.Timestamp(row["signal"]["candle_close"])
        prefix = bf.simulate_signals(
            rows[:k + 1], {KEY: series(A_SPIKES)}, published)
        assert prefix[k]["stage"] == full[k]["stage"] or \
            prefix[k]["stage"] in ("entry", "position"), k
        assert (prefix[k]["stage"] == "rules") == (
            full[k]["stage"] == "rules"), k
        assert prefix[k]["reason"] == full[k]["reason"] or \
            full[k]["stage"] != "rules", k


@pytest.mark.pending_model
def test_replay_rules_match_the_live_tracker_on_the_same_sequence(
        tmp_db, monkeypatch):
    """Drive the REAL tracker through A, B, C, D and compare its accept /
    reject reasons with the replay's."""
    import publish_15m
    from main import process_signal_candles

    monkeypatch.setattr(config, "ENTRY_MODEL", "PENDING")
    candles = series(A_SPIKES)
    rows = [qualified_row(cand(x)) for x in (
        "2026-12-08T10:00:00+00:00", "2026-12-08T10:15:00+00:00",
        "2026-12-08T10:30:00+00:00", "2026-12-08T11:00:00+00:00")]
    replay = bf.simulate_signals(rows, {KEY: candles}, END)
    quote = lambda s: {"bid": 99.2, "ask": 99.2, "spread": 0.0}
    live = []

    for row in rows:
        published = pd.Timestamp(row["signal"]["candle_close"])
        monkeypatch.setattr(st, "utc_now", lambda p=published: p.to_pydatetime())
        known = candles[candles["open_time"] + M <= published]

        for open_signal in st.get_open_signals("CRYPTO"):
            process_signal_candles(open_signal, known)
            st.expire_overdue(open_signal["id"], now=published.to_pydatetime())

        outcome = publish_15m.register_m15_signal(
            dict(row["signal"]), "CRYPTO", published, quote)
        live.append(outcome)

    for result, outcome in zip(replay, live):
        if result["stage"] == "rules":
            assert outcome["status"] == "rejected"
            assert outcome["reason"] == result["reason"]
        else:
            assert outcome["status"] == "registered", (result, outcome)


# ------------------------------------------------------------------
# what the simulation may know, and when
# ------------------------------------------------------------------

def test_a_final_result_does_not_depend_on_candles_after_its_last_event():
    rows = [qualified_row(cand("2026-12-08T10:00:00+00:00"))]
    candles = series(A_SPIKES)
    base_result = bf.simulate_signals(rows, {KEY: candles}, END)[0]
    after = candles["open_time"] > pd.Timestamp("2026-12-08T10:41:00+00:00")
    mutated = candles.copy()
    mutated.loc[after, ["open", "high", "low", "close"]] = [1.0, 1.0, 1.0, 1.0]

    assert bf.simulate_signals(rows, {KEY: mutated}, END)[0] == base_result
    assert base_result["outcome"] == "TP3"


def test_results_at_an_earlier_now_equal_the_truncated_data_results():
    candidate = cand("2026-12-08T10:00:00+00:00")
    candles = series(A_SPIKES)

    for now in ("2026-12-08T10:15:30+00:00", "2026-12-08T10:21:00+00:00",
                "2026-12-08T10:30:00+00:00", "2026-12-08T10:41:00+00:00"):
        stamp = pd.Timestamp(now)
        full = sim.simulate_m15_candidate(candidate, candles, stamp)
        cut = sim.simulate_m15_candidate(
            candidate, candles[candles["open_time"] + M <= stamp], stamp)
        assert full == cut, now


def test_no_decision_input_comes_from_the_entry_or_position_candles():
    """The 15m decision uses only 15m candles closed at its time; changing
    every 1m candle after the decision cannot change the signal, and the
    entry price stays the confirmed candle close."""
    frame = synthetic(5, days=4)
    rows = [r for r in bf.replay_decisions({KEY: frame})
            if r["reason"] == "qualified"]
    row = rows[len(rows) // 2]
    t = pd.Timestamp(row["decision_time"])
    changed = frame.copy()
    later = changed["open_time"] >= t
    changed.loc[later, ["open", "high", "low", "close"]] *= 1.3
    again = [r for r in bf.replay_decisions({KEY: changed})
             if r["decision_time"] == row["decision_time"]][0]

    assert again["signal"] == row["signal"]
    candle = frame[frame["open_time"] == pd.Timestamp(
        row["signal"]["candle_close"]) - M]
    m15_close = float(candle["close"].iloc[0])
    assert row["signal"]["entry"] == pytest.approx(m15_close)


# ------------------------------------------------------------------
# end to end on SYNTHETIC data (code check, not a result)
# ------------------------------------------------------------------

def test_end_to_end_summary_is_labelled_descriptive_and_synthetic():
    candles = {KEY: synthetic(4, days=4)}
    rows = bf.replay_decisions(candles)
    now = candles[KEY]["open_time"].iloc[-1] + M
    results = bf.simulate_signals(rows, candles, now)
    summary = bf.summarize(rows, results, "SYNTHETIC")

    assert summary["data"] == "SYNTHETIC"
    assert summary["descriptive_only"] is True
    assert "not evidence of profitability" in summary["note"].lower()
    assert summary["decisions"] == len(rows)
    assert summary["qualified"] == len(results) > 0
    assert sum(summary["by_outcome"].values()) == len(results)
    assert summary["cost_basis"] == sim.COST_BASIS
    assert summary["position_rules_applied"] is True
    assert summary["rules_refused"] > 0           # overlapping candidates
    assert summary["simulated"] + summary["rules_refused"] \
        == summary["qualified"]
    # repeatability: the same input gives the same output
    assert summary == bf.summarize(
        rows, bf.simulate_signals(rows, candles, now), "SYNTHETIC")
