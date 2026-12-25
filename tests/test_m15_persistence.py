"""
M15_ONLY persistence: migration v6 (m15_decisions), atomic decisions,
restart behaviour, two processes, bounded data retries and the Forex
monitor request budget.

Every database here is a temporary file. No real database is opened.
"""
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import pytest

import config
import db
import entry_rules_15m as rules
import m15_decisions as dec
import signal_engine_15m as eng
import signal_tracker as st
import strategy_15m as strat
from helpers import (
    EVENT_PRICE_EVENTS, EVENT_PRICES, build_legacy_db, dump_all)
from test_m15_strategy import NOW, crafted, db_row, with_crafted

ROOT = Path(__file__).resolve().parent.parent
STRATEGY = config.M15_STRATEGY_ID
CANDLE = "2026-12-08T10:00:00+00:00"          # candle evaluated at NOW


@pytest.fixture(autouse=True)
def clean_engine(tmp_db):
    eng.reset_state()
    yield
    eng.reset_state()


def table_sql(path, table):
    con = sqlite3.connect(str(path))
    try:
        return con.execute(
            "SELECT sql FROM sqlite_master WHERE name = ?",
            (table,)).fetchone()[0]
    finally:
        con.close()


def rows(path, sql="SELECT * FROM m15_decisions ORDER BY id"):
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql)]
    finally:
        con.close()


# ------------------------------------------------------------------
# migration v6
# ------------------------------------------------------------------

def test_v6_creates_the_table_with_the_unique_key(tmp_db):
    report = db.migrate(tmp_db)

    assert report["applied"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert db.LATEST_VERSION == 8
    con = sqlite3.connect(str(tmp_db))
    try:
        columns = {r[1] for r in con.execute(
            "PRAGMA table_info(m15_decisions)")}
        assert {"strategy", "market", "symbol", "candle_open", "decision",
                "reason", "detail", "signal_id", "decided_at"} <= columns
        args = (STRATEGY, "CRYPTO", "BTCUSDT", CANDLE, "QUALIFIED", "q",
                None, None, "t")
        sql = ("INSERT INTO m15_decisions (strategy, market, symbol, "
               "candle_open, decision, reason, detail, signal_id, "
               "decided_at) VALUES (?,?,?,?,?,?,?,?,?)")
        con.execute(sql, args)
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(sql, args)
    finally:
        con.close()


def test_v6_on_a_v5_legacy_database_only_adds_a_table(tmp_db, monkeypatch):
    build_legacy_db(tmp_db, EVENT_PRICE_EVENTS, with_open=True,
                    event_prices=EVENT_PRICES)        # production layout
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:5])
    monkeypatch.setattr(db, "LATEST_VERSION", 5)
    db.migrate(tmp_db)
    monkeypatch.undo()

    before = dump_all(tmp_db)
    sql_before = {t: table_sql(tmp_db, t)
                  for t in ("tracked_signals", "signal_events",
                            "subscribers")}
    assert db.migration_status(tmp_db)["pending"] == [6, 7, 8]

    report = db.migrate(tmp_db)

    assert report["applied"] == [6, 7, 8]
    assert report["backup"]                                # backup first
    after = dump_all(tmp_db)

    for table in ("tracked_signals", "signal_events", "subscribers"):
        assert after[table] == before[table]               # every value
        assert table_sql(tmp_db, table) == sql_before[table]

    con = sqlite3.connect(str(tmp_db))
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM signal_events "
            "WHERE event_price IS NOT NULL").fetchone()[0] > 0
        assert con.execute(
            "SELECT COUNT(*) FROM m15_decisions").fetchone()[0] == 0
    finally:
        con.close()

    assert db.migration_status(tmp_db)["problems"] == []


def test_v6_is_idempotent_and_older_code_still_accepts_the_database(
        tmp_db, monkeypatch):
    db.migrate(tmp_db)
    assert db.migrate(tmp_db)["applied"] == []

    # Simulates the previous release (latest version 5) opening a v6 DB:
    # nothing pending, no schema problem (the extra table is tolerated).
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:5])
    monkeypatch.setattr(db, "LATEST_VERSION", 5)
    status = db.migration_status(tmp_db)
    assert status["pending"] == [] and status["problems"] == []


def test_the_test_suite_never_migrates_a_real_database(tmp_db):
    """The path used by these tests is a temporary file."""
    assert "pytest" in str(tmp_db) and str(tmp_db) != "signals.db"
    assert os.environ["DATABASE_PATH"] == str(tmp_db)


# ------------------------------------------------------------------
# atomic claim / finish
# ------------------------------------------------------------------

def test_claim_is_atomic_first_wins_and_keeps_details(tmp_db):
    assert dec.claim(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE, dec.QUALIFIED,
                     "qualified", {"score": 83.0}) is True
    assert dec.claim(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE, dec.REJECTED,
                     "other") is False

    row = dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)
    assert row["decision"] == dec.QUALIFIED and row["reason"] == "qualified"
    assert json.loads(row["detail"]) == {"score": 83.0}
    assert row["decided_at"]


def test_a_final_decision_is_never_overwritten(tmp_db):
    dec.claim(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE, dec.QUALIFIED, "q")
    assert dec.finish(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE,
                      dec.CANCELLED, "price_passed_entry",
                      {"current": 100.5}) is True
    assert dec.finish(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE,
                      dec.PUBLISHED, "published", signal_id=7) is False

    row = dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)
    assert row["decision"] == dec.CANCELLED
    assert row["signal_id"] is None and row["updated_at"]


def test_same_candle_other_symbol_market_or_strategy_are_independent(
        tmp_db):
    assert dec.claim(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE, "X", "r")
    assert dec.claim(STRATEGY, "CRYPTO", "ETHUSDT", CANDLE, "X", "r")
    assert dec.claim(STRATEGY, "FOREX", "BTCUSDT", CANDLE, "X", "r")
    assert dec.claim("OTHER_V2", "CRYPTO", "BTCUSDT", CANDLE, "X", "r")


WORKER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import m15_decisions as m
go = float(sys.argv[2])
while time.time() < go:
    pass
won = []
for i in range(60):
    candle = "2026-12-08T%02d:%02d:00+00:00" % (i // 4, (i % 4) * 15)
    if m.claim("M15_ONLY_V1", "CRYPTO", "BTCUSDT", candle,
               "QUALIFIED", "qualified"):
        won.append(i)
print(",".join(map(str, won)))
"""


def test_two_processes_cannot_claim_the_same_decision(tmp_db):
    db.ensure_ready()                      # schema exists before the race
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    go = time.time() + 1.5
    procs = [subprocess.Popen(
        [sys.executable, "-I", "-c", WORKER, str(ROOT), str(go)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env) for _ in range(2)]
    outputs = []

    for proc in procs:
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err
        outputs.append({int(x) for x in out.strip().split(",") if x})

    first, second = outputs
    assert first.isdisjoint(second)                   # nobody won twice
    assert first | second == set(range(60))           # every candle won
    assert len(rows(tmp_db)) == 60


def test_two_engines_publish_a_candle_only_once(tmp_db, monkeypatch):
    """Two 'processes' (separate in-memory state) scanning the same candle:
    the database lets exactly one of them return the signal."""
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    scan = pd.Timestamp("2026-12-08T10:16:10+00:00")
    fetch = lambda s: pd.DataFrame()

    first = eng.analyze_symbol_15m("BTCUSDT", "CRYPTO", fetch, scan)
    eng.reset_state()                       # the second process has no memory
    second = eng.analyze_symbol_15m("BTCUSDT", "CRYPTO", fetch, scan)

    assert first is not None and second is None
    assert [r["decision"] for r in rows(tmp_db)] == ["QUALIFIED"]


# ------------------------------------------------------------------
# restart scenarios
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_restart_after_cancellation_never_republishes(tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    fetch = lambda s: pd.DataFrame()
    first_scan = pd.Timestamp("2026-12-08T10:16:10+00:00")
    signal = eng.analyze_symbol_15m("BTCUSDT", "CRYPTO", fetch, first_scan)
    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", first_scan,
        lambda s: {"bid": 100.5, "ask": 100.5, "spread": 0.0})
    assert result["reason"] == rules.REASON_PRICE_PASSED

    eng.reset_state()                                        # restart
    fetches = []
    again = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: fetches.append(s) or pd.DataFrame(),
        pd.Timestamp("2026-12-08T10:26:00+00:00"))

    assert again is None and fetches == []     # no request, no signal
    row = dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)
    assert row["decision"] == dec.CANCELLED
    assert row["reason"] == rules.REASON_PRICE_PASSED
    assert json.loads(row["detail"])["current"] == 100.5
    assert rows(tmp_db, "SELECT COUNT(*) AS n FROM tracked_signals")[0][
        "n"] == 0


@pytest.mark.pending_model
def test_restart_between_decision_and_publication_is_fail_closed(
        tmp_db, monkeypatch):
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    fetch = lambda s: pd.DataFrame()
    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", fetch,
        pd.Timestamp("2026-12-08T10:16:10+00:00"))
    assert signal is not None            # decision stored: QUALIFIED
    # ... the process dies here, before register_m15_signal ...

    eng.reset_state()
    again = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", fetch,
        pd.Timestamp("2026-12-08T10:17:10+00:00"))

    assert again is None                            # never a late duplicate
    assert dec.get(STRATEGY, "CRYPTO", "BTCUSDT",
                   CANDLE)["decision"] == dec.QUALIFIED
    assert rows(tmp_db, "SELECT COUNT(*) AS n FROM tracked_signals")[0][
        "n"] == 0


@pytest.mark.pending_model
def test_nothing_is_published_without_a_stored_decision(
        tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: NOW.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)

    db.ensure_ready()

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(dec, "get", broken)
    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", NOW,
        lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0})

    assert result == {"status": "rejected", "reason": "decision_not_stored"}
    assert rows(tmp_db, "SELECT COUNT(*) AS n FROM tracked_signals")[0][
        "n"] == 0


@pytest.mark.pending_model
def test_a_published_candle_is_recorded_with_its_signal_id(
        tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: NOW.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), NOW)
    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", NOW,
        lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0})

    row = dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)
    assert result["status"] == "registered"
    assert row["decision"] == dec.PUBLISHED
    assert row["signal_id"] == result["signal_id"]

    eng.reset_state()                                       # restart
    assert eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(),
        NOW + pd.Timedelta(seconds=30)) is None


def test_below_threshold_and_no_direction_are_stored_once(
        tmp_db, monkeypatch):
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    monkeypatch.setattr(config, "M15_MIN_SCORE", 101.0)
    fetches = []
    fetch = lambda s: fetches.append(s) or pd.DataFrame()

    assert eng.analyze_symbol_15m("BTCUSDT", "CRYPTO", fetch, NOW) is None
    assert eng.analyze_symbol_15m("BTCUSDT", "CRYPTO", fetch, NOW) is None
    eng.reset_state()
    assert eng.analyze_symbol_15m("BTCUSDT", "CRYPTO", fetch, NOW) is None

    assert len(fetches) == 1                       # restart did not refetch
    assert [(r["decision"], r["reason"]) for r in rows(tmp_db)] == [
        ("REJECTED", "score_below_threshold")]


# ------------------------------------------------------------------
# bounded data retries (no network, no API key)
# ------------------------------------------------------------------

STALE_NOW = pd.Timestamp("2026-12-08T10:31:00+00:00")  # expects 10:15 candle


def scans(count, fetch, now=STALE_NOW, market="FOREX", symbol="EUR/USD"):
    return [eng.analyze_symbol_15m(
        symbol, market, fetch, now + pd.Timedelta(seconds=10 * i))
        for i in range(count)]


def test_retries_for_the_same_candle_are_capped_at_three(
        tmp_db, monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))     # newest candle 10:00
    calls = []
    fetch = lambda s: calls.append(s) or pd.DataFrame()

    scans(12, fetch)                  # many scans inside the same minute

    assert config.M15_DATA_RETRIES == 3
    assert len(calls) == 1 + config.M15_DATA_RETRIES       # 4, never more
    row = dec.get(STRATEGY, "FOREX", "EUR/USD", "2026-12-08T10:15:00+00:00")
    assert row["decision"] == dec.DATA_UNAVAILABLE
    assert row["reason"] == "data_not_updated"
    assert row["attempts"] == 4


def test_after_giving_up_a_restart_makes_no_new_request(
        tmp_db, monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))
    scans(6, lambda s: pd.DataFrame())
    eng.reset_state()
    calls = []

    scans(6, lambda s: calls.append(s) or pd.DataFrame())

    assert calls == []


def test_a_new_candle_gets_a_fresh_budget(tmp_db, monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))
    calls = []
    fetch = lambda s: calls.append(s) or pd.DataFrame()

    scans(8, fetch, now=STALE_NOW)                       # candle 10:15
    scans(8, fetch, now=STALE_NOW + pd.Timedelta(minutes=15))  # 10:30

    assert len(calls) == 8                               # 4 + 4


def test_request_errors_count_as_attempts_and_do_not_leak_details(
        tmp_db, monkeypatch, caplog):
    calls = []

    def failing(symbol):
        calls.append(symbol)
        raise RuntimeError("https://api.example/x?apikey=SECRET123")

    caplog.set_level(logging.DEBUG)
    results = scans(10, failing)

    assert len(calls) == 4 and set(results) == {None}
    assert "SECRET123" not in caplog.text
    row = dec.get(STRATEGY, "FOREX", "EUR/USD", "2026-12-08T10:15:00+00:00")
    assert row["decision"] == dec.DATA_UNAVAILABLE
    assert row["reason"] == "fetch_error"
    assert "SECRET123" not in (row["detail"] or "")


def test_feed_that_recovers_inside_the_budget_is_evaluated(
        tmp_db, monkeypatch):
    calls = []
    state = {"latest": CANDLE}               # feed still one candle behind

    def fake_analyze(frame, symbol, market, now):
        return None, "no_direction", {"candle_open": state["latest"]}

    monkeypatch.setattr(strat, "analyze_15m", fake_analyze)
    fetch = lambda s: calls.append(s) or pd.DataFrame()

    scans(2, fetch)                                   # stale twice
    state["latest"] = "2026-12-08T10:15:00+00:00"     # feed caught up
    scans(1, fetch, now=STALE_NOW + pd.Timedelta(seconds=30))
    scans(4, fetch, now=STALE_NOW + pd.Timedelta(seconds=40))

    assert len(calls) == 3                  # 2 stale + 1 fresh, then done
    row = dec.get(STRATEGY, "FOREX", "EUR/USD", "2026-12-08T10:15:00+00:00")
    assert row["decision"] == dec.REJECTED


def test_insufficient_history_is_one_request_per_candle(
        tmp_db, monkeypatch):
    calls = []
    fetch = lambda s: calls.append(s) or pd.DataFrame(
        {"open_time": [], "open": [], "high": [], "low": [], "close": [],
         "volume": []})

    scans(10, fetch)

    assert len(calls) == 1
    row = dec.get(STRATEGY, "FOREX", "EUR/USD", "2026-12-08T10:15:00+00:00")
    assert row["decision"] == dec.INSUFFICIENT_DATA


CANDLE_15 = "2026-12-08T10:15:00+00:00"      # candle expected at STALE_NOW


def attempts_in_db(path, candle=CANDLE_15):
    found = rows(path, "SELECT attempts, decision FROM m15_decisions "
                       "WHERE candle_open = '%s'" % candle)
    return found[0] if found else None


def test_budget_survives_a_restart_after_every_single_attempt(
        tmp_db, monkeypatch):
    """Restart (all memory lost) before EVERY scan: never more than 4
    requests for the same candle, and the count is exact in the database."""
    with_crafted(monkeypatch, crafted("LONG"))        # feed always stale
    calls = []
    fetch = lambda s: calls.append(s) or pd.DataFrame()
    history = []

    for i in range(12):
        eng.reset_state()                                # restart
        eng.analyze_symbol_15m(
            "EUR/USD", "FOREX", fetch,
            STALE_NOW + pd.Timedelta(seconds=5 * i))
        history.append((len(calls), attempts_in_db(tmp_db)["attempts"]))

    assert [h[0] for h in history][:4] == [1, 2, 3, 4]
    assert len(calls) == 4 == config.M15_DATA_RETRIES + 1
    assert all(count <= 4 and count == used for count, used in history)
    final = attempts_in_db(tmp_db)
    assert final == {"attempts": 4, "decision": "DATA_UNAVAILABLE"}


def test_a_crash_in_the_middle_of_a_request_still_counts(
        tmp_db, monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))

    class Killed(BaseException):
        """Stands for kill -9: not an Exception, nothing catches it."""

    def dying(symbol):
        raise Killed()

    for _ in range(6):
        eng.reset_state()
        try:
            eng.analyze_symbol_15m("EUR/USD", "FOREX", dying, STALE_NOW)
        except Killed:
            pass

    row = attempts_in_db(tmp_db)
    assert row["attempts"] == 4                     # 4 counted, 2 refused
    assert row["decision"] == "DATA_UNAVAILABLE"


def test_a_restart_after_the_last_attempt_but_before_closing(
        tmp_db, monkeypatch):
    """The 4th request is counted, the process dies before it records the
    failure: the next process must not make a 5th request."""
    with_crafted(monkeypatch, crafted("LONG"))
    key = (STRATEGY, "FOREX", "EUR/USD", CANDLE_15)

    for _ in range(4):
        assert dec.begin_attempt(*key, 4)[0] is True
    assert dec.get(*key)["decision"] == dec.RETRYING

    calls = []
    eng.reset_state()
    eng.analyze_symbol_15m("EUR/USD", "FOREX",
                           lambda s: calls.append(s) or pd.DataFrame(),
                           STALE_NOW)

    assert calls == []
    assert dec.get(*key)["decision"] == dec.DATA_UNAVAILABLE


BUDGET_WORKER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import m15_decisions as m
go = float(sys.argv[2])
while time.time() < go:
    pass
granted = 0
for _ in range(10):
    ok, used, state = m.begin_attempt(
        "M15_ONLY_V1", "FOREX", "EUR/USD", "2026-12-08T10:15:00+00:00", 4)
    granted += 1 if ok else 0
print(granted)
"""


def test_two_processes_share_one_request_budget(tmp_db):
    db.ensure_ready()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    go = time.time() + 1.5
    procs = [subprocess.Popen(
        [sys.executable, "-I", "-c", BUDGET_WORKER, str(ROOT), str(go)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        for _ in range(2)]
    granted = []

    for proc in procs:
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err
        granted.append(int(out.strip()))

    assert sum(granted) == 4                      # never 5, never 8
    assert attempts_in_db(tmp_db)["decision"] == "DATA_UNAVAILABLE"


# ------------------------------------------------------------------
# fail-closed: stopped between storing the decision and publishing
# ------------------------------------------------------------------

KILLED_WORKER = r"""
import os, sys
sys.path.insert(0, sys.argv[1])
import m15_decisions as m
assert m.claim("M15_ONLY_V1", "CRYPTO", "BTCUSDT",
               "2026-12-08T10:00:00+00:00", "QUALIFIED", "qualified",
               {"score": 83.0})
os._exit(137)          # like kill -9: no cleanup, nothing published
"""


@pytest.mark.pending_model
def test_process_killed_between_decision_and_publication_is_fail_closed(
        tmp_db, monkeypatch):
    import publish_15m

    db.ensure_ready()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-I", "-c", KILLED_WORKER, str(ROOT)],
        env=env, timeout=120)
    assert proc.returncode == 137

    # The decision is stored, nothing was published.
    assert dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)[
        "decision"] == dec.QUALIFIED
    count = lambda: rows(
        tmp_db, "SELECT COUNT(*) AS n FROM tracked_signals")[0]["n"]
    assert count() == 0

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: NOW.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    quote = lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0}

    # 1. The scanner of the NEW process never returns that candle again,
    #    at any later time inside (or after) the entry window.
    for seconds in (10, 70, 130, 400, 1000):
        assert eng.analyze_symbol_15m(
            "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(),
            pd.Timestamp("2026-12-08T10:16:00+00:00")
            + pd.Timedelta(seconds=seconds)) is None

    # 2. Even a caller that holds the signal object cannot publish it: the
    #    QUALIFIED row belongs to a process that no longer exists.
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    result = publish_15m.register_m15_signal(signal, "CRYPTO", NOW, quote)
    assert result == {"status": "rejected", "reason": "decision_not_owned"}

    # 3. No recovery: row unchanged, nothing registered, nothing notified.
    assert dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)[
        "decision"] == dec.QUALIFIED
    assert count() == 0


@pytest.mark.pending_model
def test_only_the_owning_process_may_publish_a_qualified_decision(
        tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: NOW.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    quote = lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0}
    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), NOW)

    eng.reset_state()                    # "restart": ownership is gone
    assert publish_15m.register_m15_signal(
        signal, "CRYPTO", NOW, quote)["reason"] == "decision_not_owned"


# ------------------------------------------------------------------
# Forex monitor: PENDING every 60 s, ACTIVE every 300 s, request budget
# ------------------------------------------------------------------

@pytest.fixture
def bot(tmp_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeTokenValue")
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "td-key-123456")
    import main
    monkeypatch.setattr(main, "_forex_last_check", {})
    return main


def run_monitor(main, monkeypatch, schedule, ticks, mode):
    """
    schedule(tick) -> list of open signals {id, symbol, status}. Counts the
    Forex requests the monitor would make, with a fake 60-second clock.
    """
    clock = {"t": 0.0}
    requests = []
    monkeypatch.setattr(config, "STRATEGY_MODE", mode)
    monkeypatch.setattr(main, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(main, "get_open_signals",
                        lambda market: schedule(clock["t"] / 60))
    monkeypatch.setattr(main, "get_forex_data",
                        lambda **kw: requests.append(kw["symbol"])
                        or pd.DataFrame())
    monkeypatch.setattr(main, "process_signal_candles", lambda s, df: [])
    monkeypatch.setattr(main, "expire_overdue", lambda sid: None)
    monkeypatch.setattr(main, "timeout_stale_signal",
                        lambda sid, mark_price=None: None)
    monkeypatch.setattr(main, "last_closed_close", lambda df: None)

    for tick in range(ticks):
        clock["t"] = tick * 60.0
        main.monitor_forex_sync()

    return requests


SYMBOLS = list(config.FOREX_SYMBOLS)


def signals(status, count, offset=0):
    return [{"id": 100 + offset + i, "symbol": SYMBOLS[(offset + i) % 5],
             "status": status} for i in range(count)]


def test_active_forex_positions_are_checked_every_300_seconds(
        bot, monkeypatch):
    requests = run_monitor(
        bot, monkeypatch, lambda minute: signals("ACTIVE", 1), 60,
        "M15_ONLY")

    assert len(requests) == 12                     # one per 5 minutes / 1 h


def test_pending_forex_entries_are_checked_every_minute(bot, monkeypatch):
    requests = run_monitor(
        bot, monkeypatch, lambda minute: signals("PENDING_ENTRY", 1), 15,
        "M15_ONLY")

    assert len(requests) == 15


def test_legacy_mode_monitor_makes_no_selection(bot, monkeypatch):
    requests = run_monitor(
        bot, monkeypatch, lambda minute: signals("ACTIVE", 2), 10, "LEGACY")

    assert len(requests) == 20            # every call, as before


def test_request_budget_with_several_simultaneous_open_signals(
        bot, monkeypatch):
    """12 hours, up to all five Forex symbols open at once."""
    minutes = 12 * 60
    one_pending_then_active = lambda minute: (
        signals("PENDING_ENTRY", 1) if minute < 15 else signals("ACTIVE", 1))
    five_active = lambda minute: signals("ACTIVE", 5)
    mixed = lambda minute: (
        signals("PENDING_ENTRY", 2) if minute < 15
        else signals("ACTIVE", 3, offset=0)
        + (signals("PENDING_ENTRY", 2, offset=3) if 100 <= minute < 115
           else []))

    result = {}

    for name, schedule in (("one", one_pending_then_active),
                           ("five_active", five_active), ("mixed", mixed)):
        new = run_monitor(bot, monkeypatch, schedule, minutes, "M15_ONLY")
        bot._forex_last_check.clear()
        old = run_monitor(bot, monkeypatch, schedule, minutes, "LEGACY")
        bot._forex_last_check.clear()
        result[name] = (len(new), len(old))

    # 5 ACTIVE for 12 h: 5 x 144 requests instead of 5 x 720 at 60 s.
    assert result["five_active"][0] == 5 * 144
    assert result["five_active"][1] == 5 * 720
    assert result["one"][0] == 15 + (minutes - 15) // 5
    assert result["mixed"][0] < result["mixed"][1] / 3
    print("monitor requests per 12 h (new, every-call):", result)


def test_active_check_restarts_the_clock_per_signal(bot, monkeypatch):
    timeline = lambda minute: (
        signals("ACTIVE", 1) if minute < 7
        else signals("ACTIVE", 1) + signals("ACTIVE", 1, offset=1))
    requests = run_monitor(bot, monkeypatch, timeline, 12, "M15_ONLY")

    # signal A: minutes 0 and 5, 10 (+1 each 5) ; signal B appears at 7
    assert requests.count(SYMBOLS[0]) == 3          # minutes 0, 5, 10
    assert requests.count(SYMBOLS[1]) == 1          # minute 7; next is 12


# ------------------------------------------------------------------
# migration v6 safety on a temporary production-like database
# ------------------------------------------------------------------

def original_tables(dump):
    return {t: dump[t] for t in
            ("tracked_signals", "signal_events", "subscribers")}


def schema_objects(path):
    con = sqlite3.connect(str(path))
    try:
        return {(r[0], r[1]): r[2] for r in con.execute(
            "SELECT type, name, sql FROM sqlite_master")}
    finally:
        con.close()


def test_v6_leaves_every_existing_object_and_value_untouched(
        tmp_db, monkeypatch):
    build_legacy_db(tmp_db, EVENT_PRICE_EVENTS, with_open=True,
                    event_prices=EVENT_PRICES)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:5])
    monkeypatch.setattr(db, "LATEST_VERSION", 5)
    db.migrate(tmp_db)
    monkeypatch.undo()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_db))

    objects_before = schema_objects(tmp_db)
    data_before = original_tables(dump_all(tmp_db))

    report = db.migrate(tmp_db)

    # 1. A verified backup of the v5 database exists with identical data.
    backup = Path(report["backup"]["backup_path"])
    assert report["backup"]["integrity_check"] == "ok"
    assert original_tables(dump_all(backup)) == data_before
    assert schema_objects(backup) == objects_before
    # 2. Only the new tables and their indexes were added (v6 + v7 + v8).
    objects_after = schema_objects(tmp_db)
    added = set(objects_after) - set(objects_before)
    assert added == {("table", "m15_decisions"),
                     ("index", "idx_m15_decisions_time"),
                     ("index", "sqlite_autoindex_m15_decisions_1"),
                     ("table", "m15_outbox"),
                     ("table", "m15_outbox_deliveries"),
                     ("index", "idx_m15_outbox_state"),
                     ("index", "sqlite_autoindex_m15_outbox_1"),
                     ("index", "sqlite_autoindex_m15_outbox_deliveries_1"),
                     # v8 (V2 PREVIEW): three new tables, nothing existing
                     ("table", "v2_preview"),
                     ("table", "v2_preview_deliveries"),
                     ("table", "v2_preview_control"),
                     ("index", "idx_v2_preview_day"),
                     ("index", "sqlite_autoindex_v2_preview_1"),
                     ("index", "sqlite_autoindex_v2_preview_deliveries_1"),
                     ("index", "sqlite_autoindex_v2_preview_control_1")}
    assert {k: v for k, v in objects_after.items() if k not in added} \
        == {k: v for k, v in objects_before.items()
            if k[1] != "schema_migrations"} | {
        k: v for k, v in objects_after.items()
        if k[1] == "schema_migrations"}
    # 3. Every existing value is identical, event_price included.
    assert original_tables(dump_all(tmp_db)) == data_before
    con = sqlite3.connect(str(tmp_db))
    try:
        assert [r[0] for r in con.execute(
            "SELECT event_price FROM signal_events ORDER BY id")] \
            == EVENT_PRICES
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert con.execute(
            "SELECT version FROM schema_migrations "
            "ORDER BY version DESC LIMIT 1").fetchone()[0] == 8
    finally:
        con.close()
    # 4. Running it again changes nothing at all.
    assert db.migrate(tmp_db)["applied"] == []
    assert original_tables(dump_all(tmp_db)) == data_before


def test_a_failed_v6_rolls_back_and_leaves_the_v5_database_intact(
        tmp_db, monkeypatch):
    build_legacy_db(tmp_db, EVENT_PRICE_EVENTS, with_open=True,
                    event_prices=EVENT_PRICES)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:5])
    monkeypatch.setattr(db, "LATEST_VERSION", 5)
    db.migrate(tmp_db)
    monkeypatch.undo()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_db))
    before = dump_all(tmp_db)
    objects = schema_objects(tmp_db)

    def broken(conn):
        conn.execute("CREATE TABLE m15_decisions (x INTEGER)")
        raise RuntimeError("simulated failure inside v6")

    patched = db.MIGRATIONS[:5] + [(6, "broken", broken)]
    monkeypatch.setattr(db, "MIGRATIONS", patched)
    monkeypatch.setattr(db, "LATEST_VERSION", 6)

    with pytest.raises(RuntimeError):
        db.migrate(tmp_db)

    assert dump_all(tmp_db) == before
    assert schema_objects(tmp_db) == objects          # no half table left
