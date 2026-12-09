import sqlite3
import threading

import pytest

import config
import db
import signal_tracker as st
from helpers import build_legacy_db, sample_signal

T0 = "2026-12-08T10:00:00+00:00"


def register(symbol="BTCUSDT", direction="LONG", entry=100.0,
             candle="2026-12-08T10:00:00+00:00", market="CRYPTO", **kw):
    sig = sample_signal(symbol, direction, entry, 1.0, candle)
    return st.register_signal_ex(
        sig, market, execution_price=entry,
        entry_time="2026-12-08T10:00:01+00:00",
        entry_mode="MARKET" if market == "CRYPTO" else "PAPER_REFERENCE",
        **kw)


def candle(sid, minute, high, low):
    return st.update_signal(
        sid, high=high, low=low,
        candle_time=f"2026-12-08T10:{minute:02d}:00+00:00")


def row(path, sid):
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    r = dict(con.execute(
        "SELECT * FROM tracked_signals WHERE id=?", (sid,)).fetchone())
    con.close()
    return r


@pytest.fixture(autouse=True)
def no_cooldown(monkeypatch):
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "FOREX", 0)


# ---------------------------------------------------------------
# THE ORIGINAL BUG: legacy signal_events without price/details
# ---------------------------------------------------------------

def test_original_bug_is_fixed_on_legacy_database_copy(tmp_db):
    build_legacy_db(tmp_db, with_open=True)

    # register a new signal (used to raise "no column named price")
    sid, created = register("ETHUSDT", "LONG", 50.0)
    assert created and sid > 3

    # close the pre-existing ACTIVE SOL signal with a stop
    open_ids = {s["symbol"]: s["id"] for s in st.get_open_signals()}
    sol = open_ids["SOLUSDT"]
    events = st.update_signal(
        sol, high=9.5, low=8.0, candle_time="2026-12-08T09:05:00+00:00")

    assert [e["type"] for e in events] == ["STOP_LOSS"]

    con = sqlite3.connect(str(tmp_db))
    price = con.execute(
        "SELECT price FROM signal_events WHERE signal_id=? "
        "AND event_type='SL'", (sol,)).fetchone()[0]
    con.close()
    assert price == 9.0


# ---------------------------------------------------------------
# lifecycle and R maths
# ---------------------------------------------------------------

def test_tp3_close_realized_r_is_three(tmp_db):
    sid, _ = register()
    assert [e["type"] for e in candle(sid, 1, 102.5, 100.5)] == ["TP1"]
    assert [e["type"] for e in candle(sid, 2, 103.5, 101.5)] == ["TP2"]
    assert [e["type"] for e in candle(sid, 3, 104.5, 102.0)] == ["TP3"]

    r = row(tmp_db, sid)
    assert (r["status"], r["result"]) == ("CLOSED", "TP3")
    assert r["realized_r"] == pytest.approx(3.0)
    assert r["r_model"] == 2


def test_stop_before_any_target_is_minus_one(tmp_db):
    sid, _ = register()
    candle(sid, 1, 100.5, 98.9)

    r = row(tmp_db, sid)
    assert r["result"] == "SL"
    assert r["realized_r"] == pytest.approx(-1.0)


def test_stop_after_tp1_is_breakeven_not_full_loss(tmp_db):
    sid, _ = register()
    candle(sid, 1, 102.5, 100.5)       # TP1
    candle(sid, 2, 101.0, 98.9)        # stop

    r = row(tmp_db, sid)
    assert (r["result"], r["tp1_hit"], r["tp2_hit"]) == ("SL", 1, 0)
    # 2/3 - 2/3 = 0
    assert r["realized_r"] == pytest.approx(0.0)


def test_stop_after_tp1_and_tp2_is_positive(tmp_db):
    sid, _ = register()
    candle(sid, 1, 103.5, 100.5)       # TP1 and TP2 in one candle
    candle(sid, 2, 102.0, 98.9)        # stop

    r = row(tmp_db, sid)
    assert (r["tp1_hit"], r["tp2_hit"]) == (1, 1)
    # (2 + 3)/3 - 1/3 = 4/3
    assert r["realized_r"] == pytest.approx(4 / 3)


def test_short_direction_mirror(tmp_db):
    sid, _ = register("ETHUSDT", "SHORT", 100.0)
    candle(sid, 1, 99.5, 97.5)         # TP1 at 98
    candle(sid, 2, 101.5, 98.0)        # stop at 101

    r = row(tmp_db, sid)
    assert r["result"] == "SL"
    assert r["realized_r"] == pytest.approx(0.0)


def test_same_candle_stop_and_target_stop_wins(tmp_db):
    sid, _ = register()
    events = candle(sid, 1, 105.0, 98.0)

    assert [e["type"] for e in events] == ["STOP_LOSS"]
    assert row(tmp_db, sid)["tp1_hit"] == 0


def test_update_is_idempotent_for_same_candle(tmp_db):
    sid, _ = register()
    assert len(candle(sid, 1, 102.5, 100.5)) == 1
    assert candle(sid, 1, 102.5, 100.5) == []

    con = sqlite3.connect(str(tmp_db))
    n = con.execute("SELECT COUNT(*) FROM signal_events WHERE "
                    "signal_id=? AND event_type='TP1'",
                    (sid,)).fetchone()[0]
    con.close()
    assert n == 1


def test_scaled_r_pure_function_all_cases():
    base = {"direction": "LONG", "entry": 100.0, "stop_loss": 99.0,
            "risk_distance": 1.0}

    def r(**kw):
        return st.scaled_r({**base, **kw})

    assert r(result="TP3") == pytest.approx(3.0)
    assert r(result="SL") == pytest.approx(-1.0)
    assert r(result="SL", tp1_hit=1) == pytest.approx(0.0)
    assert r(result="SL", tp1_hit=1, tp2_hit=1) == pytest.approx(4 / 3)
    assert r(result="SL", tp2_hit=1) == pytest.approx(4 / 3)  # implies tp1
    assert r(result="EXPIRED") is None
    assert r(result=None) is None
    # timeout marked at +0.5R with one target hit
    assert r(result="TIMEOUT", tp1_hit=1, exit_price=100.5) == \
        pytest.approx(2 / 3 + 2 / 3 * 0.5)
    assert r(result="TIMEOUT") is None


# ---------------------------------------------------------------
# duplicate identification, one open signal, cooldown
# ---------------------------------------------------------------

def test_key_is_stable_across_scans_of_same_candle():
    a = sample_signal()
    b = dict(sample_signal(), time="2026-12-08T10:00:59+00:00")

    assert st.make_signal_key(a, "CRYPTO") == st.make_signal_key(b, "CRYPTO")


def test_key_differs_for_other_candle_direction_symbol():
    base = st.make_signal_key(sample_signal(), "CRYPTO")

    assert base != st.make_signal_key(
        sample_signal(candle="2026-12-08T10:01:00+00:00"), "CRYPTO")
    assert base != st.make_signal_key(
        sample_signal(direction="SHORT"), "CRYPTO")
    assert base != st.make_signal_key(
        sample_signal(symbol="ETHUSDT"), "CRYPTO")
    assert base != st.make_signal_key(sample_signal(), "FOREX")


def test_key_fallback_uses_five_minute_bucket():
    s1 = {"symbol": "BTCUSDT", "direction": "LONG",
          "time": "2026-12-08T10:01:10+00:00"}
    s2 = dict(s1, time="2026-12-08T10:04:50+00:00")
    s3 = dict(s1, time="2026-12-08T10:05:00+00:00")

    assert st.make_signal_key(s1, "CRYPTO") == st.make_signal_key(s2, "CRYPTO")
    assert st.make_signal_key(s1, "CRYPTO") != st.make_signal_key(s3, "CRYPTO")


def test_same_key_returns_existing_id_not_a_duplicate(tmp_db):
    sid1, c1 = register()
    sid2, c2 = register()

    assert (c1, c2) == (True, False)
    assert sid1 == sid2


def test_only_one_open_signal_per_symbol(tmp_db):
    register(candle="2026-12-08T10:00:00+00:00")

    with pytest.raises(st.SignalRejected) as exc:
        register(candle="2026-12-08T10:01:00+00:00")

    assert exc.value.reason == "open_signal_exists"
    # another symbol is fine
    assert register("ETHUSDT", entry=50.0)[1] is True


def test_can_register_precheck(tmp_db):
    sig = sample_signal()
    assert st.can_register(sig, "CRYPTO") == (True, "")

    register()
    assert st.can_register(sig, "CRYPTO") == (False, "duplicate_key")
    assert st.can_register(
        sample_signal(candle="2026-12-08T10:09:00+00:00"), "CRYPTO"
    ) == (False, "open_signal_exists")


def test_cooldown_blocks_then_allows(tmp_db, monkeypatch):
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 30)
    sid, _ = register()
    candle(sid, 1, 100.5, 98.0)   # stop closes it (exit_time 10:01 UTC)

    class Clock(st.datetime):
        pass

    from datetime import datetime, timezone

    monkeypatch.setattr(
        st, "utc_now",
        lambda: datetime(2026, 12, 8, 10, 20, tzinfo=timezone.utc))
    with pytest.raises(st.SignalRejected) as exc:
        register(candle="2026-12-08T10:10:00+00:00")
    assert exc.value.reason == "cooldown"

    monkeypatch.setattr(
        st, "utc_now",
        lambda: datetime(2026, 12, 8, 10, 40, tzinfo=timezone.utc))
    assert register(candle="2026-12-08T10:10:00+00:00")[1] is True


def test_cooldown_zero_disables(tmp_db):
    sid, _ = register()
    candle(sid, 1, 100.5, 98.0)

    assert register(candle="2026-12-08T10:10:00+00:00")[1] is True


# ---------------------------------------------------------------
# concurrency
# ---------------------------------------------------------------

def test_concurrent_registration_creates_exactly_one_signal(tmp_db):
    db.ensure_ready()
    outcomes = []
    barrier = threading.Barrier(8)

    def worker(i):
        barrier.wait()
        try:
            _, created = register(
                candle=f"2026-12-08T10:{i:02d}:00+00:00")
            outcomes.append("created" if created else "existing")
        except st.SignalRejected as exc:
            outcomes.append(exc.reason)

    threads = [threading.Thread(target=worker, args=(i,))
               for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert outcomes.count("created") == 1
    assert outcomes.count("open_signal_exists") == 7

    con = sqlite3.connect(str(tmp_db))
    assert con.execute(
        "SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 1
    con.close()


def test_concurrent_updates_produce_one_event(tmp_db):
    sid, _ = register()
    results = []
    barrier = threading.Barrier(6)

    def worker():
        barrier.wait()
        results.append(len(candle(sid, 1, 102.5, 100.5)))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert sorted(results) == [0, 0, 0, 0, 0, 1]


# ---------------------------------------------------------------
# pending entry (legacy mode), expiry, timeout
# ---------------------------------------------------------------

def test_legacy_pending_entry_and_expiry(tmp_db):
    sig = sample_signal()
    sid = st.register_signal(sig, "CRYPTO")  # no execution price
    assert row(tmp_db, sid)["status"] == "PENDING_ENTRY"

    assert candle(sid, 1, 99.0, 98.5) == []     # entry not reached
    events = candle(sid, 2, 100.2, 99.5)
    assert [e["type"] for e in events] == ["ENTRY_REACHED"]

    sid2 = st.register_signal(
        sample_signal("ETHUSDT", entry=50.0), "CRYPTO")
    expired = st.update_signal(
        sid2, high=1, low=1, candle_time="2026-12-08T11:00:00+00:00")
    assert [e["type"] for e in expired] == ["EXPIRED"]
    assert row(tmp_db, sid2)["result"] == "EXPIRED"


def test_timeout_closes_active_signal_with_marked_r(tmp_db):
    sid, _ = register()
    candle(sid, 1, 102.5, 100.5)   # TP1 hit

    early = st.timeout_stale_signal(
        sid, mark_price=100.5, now="2026-12-08T12:00:00+00:00")
    assert early is None  # only 2h old

    event = st.timeout_stale_signal(
        sid, mark_price=100.5, now="2026-12-08T22:30:00+00:00")
    assert event["type"] == "TIMEOUT"

    r = row(tmp_db, sid)
    assert (r["status"], r["result"]) == ("CLOSED", "TIMEOUT")
    assert r["realized_r"] == pytest.approx(2 / 3 + 2 / 3 * 0.5)

    # frees the symbol and is not counted in TP3/SL win rate
    assert st.get_open_signals() == []
    perf = st.get_performance()
    assert perf["timeout"] == 1
    assert perf["tp3"] == perf["sl"] == 0
    assert perf["win_rate"] == 0.0


def test_timeout_does_not_touch_pending_or_closed(tmp_db):
    sid, _ = register()
    candle(sid, 1, 100.5, 98.0)
    assert st.timeout_stale_signal(
        sid, 99.0, now="2026-12-09T10:00:00+00:00") is None


# ---------------------------------------------------------------
# performance
# ---------------------------------------------------------------

def test_wilson_interval_known_values():
    low, high = st.wilson_interval(8, 10)
    assert low == pytest.approx(49.02, abs=0.1)
    assert high == pytest.approx(94.33, abs=0.1)
    assert st.wilson_interval(0, 0) is None
    low, high = st.wilson_interval(0, 5)
    assert low == 0.0 and 0 < high < 60


def test_performance_empty_database(tmp_db):
    perf = st.get_performance()

    assert perf["closed"] == 0
    assert perf["win_rate"] == 0.0
    assert perf["avg_r"] is None
    assert perf["win_rate_ci"] is None
    assert perf["sample_ok"] is False


def test_performance_on_legacy_records(tmp_db):
    build_legacy_db(tmp_db)
    perf = st.get_performance()

    assert perf["closed"] == 2
    assert (perf["tp3"], perf["sl"], perf["expired"]) == (1, 1, 1)
    assert perf["win_rate"] == 50.0
    # Legacy rows are not rewritten; R is derived from the flags:
    # TP3 -> 3.0 ; SL after TP1 -> 0.0  => average 1.5
    assert perf["avg_r"] == pytest.approx(1.5)
    assert perf["stopped_after_target"] == 1
    assert perf["sample_ok"] is False

    # production data untouched by reading stats
    con = sqlite3.connect(str(tmp_db))
    assert con.execute("SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 3
    con.close()


def test_score_bands_report_sample_size(tmp_db):
    build_legacy_db(tmp_db)
    bands = st.get_performance()["score_bands"]

    assert bands["80-89"]["closed"] == 2
    assert bands["80-89"]["n_decided"] == 2
    assert bands["80-89"]["meaningful"] is False
    assert bands["0-59"]["win_rate_ci"] is None


def test_net_of_fee_estimate_is_lower_than_gross(tmp_db):
    sid, _ = register(entry=100.0)
    candle(sid, 1, 104.5, 100.5)    # TP3

    perf = st.get_performance("CRYPTO")
    assert perf["avg_r"] == pytest.approx(3.0)
    # fee 0.1%/side on 100 with risk 1 => 0.2R
    assert perf["avg_r_net_est"] == pytest.approx(2.8)
    assert st.get_performance("FOREX")["avg_r_net_est"] is None


def test_forex_registration_uses_reference_entry(tmp_db):
    sig = sample_signal("EUR/USD", "LONG", 1.1, 0.001,
                        candle="2026-12-08T10:00:00+00:00")
    sig["entry_candle_open_time"] = "2026-12-08T10:00:00+00:00"
    sid, _ = st.register_signal_ex(
        sig, "FOREX", execution_price=1.1,
        entry_time="2026-12-08T10:01:00+00:00",
        entry_mode="PAPER_REFERENCE")

    r = row(tmp_db, sid)
    assert r["entry_mode"] == "PAPER_REFERENCE"
    assert r["last_candle_time"].startswith("2026-12-08T10:00:00")
    assert r["tp3"] == pytest.approx(1.1 + 4 * 0.001)
