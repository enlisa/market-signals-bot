"""
Regression tests for the production failure:

    DATABASE MIGRATION STOPPED
    signal_events: unexpected column(s) not in any known layout:
    ['event_price']

The production signal_events table has `event_price` (the older name of
`price`). It must be preserved, never dropped or renamed, and the bot
must start and track signals on it. All databases here are temporary.
"""
import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import db
import signal_tracker as st
from helpers import (
    EVENT_PRICE_EVENTS, EVENT_PRICE_NOT_NULL_EVENTS, EVENT_PRICES,
    build_legacy_db, dump_all, sample_signal,
)

ROOT = Path(__file__).resolve().parent.parent
STUBS = ROOT / "tests" / "stubs"
RAILWAY_ERROR = (
    "signal_events: unexpected column(s) not in any known layout: "
    "['event_price']"
)


def events(path, columns="*"):
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            f"SELECT {columns} FROM signal_events ORDER BY id")]
    finally:
        con.close()


def cols(path):
    con = sqlite3.connect(str(path))
    try:
        return [r[1] for r in con.execute(
            "PRAGMA table_info(signal_events)")]
    finally:
        con.close()


@pytest.fixture(params=["nullable", "not_null"])
def prod_like_db(request, tmp_db):
    sql = (EVENT_PRICE_EVENTS if request.param == "nullable"
           else EVENT_PRICE_NOT_NULL_EVENTS)
    build_legacy_db(tmp_db, events_sql=sql, with_open=True,
                    event_prices=EVENT_PRICES)
    return tmp_db


# ---------------------------------------------------------------
# the exact Railway error
# ---------------------------------------------------------------

def test_event_price_is_not_a_schema_problem(prod_like_db):
    status = db.migration_status(prod_like_db)

    assert status["problems"] == []
    assert any("event_price" in n for n in status["notes"])


def test_migration_no_longer_raises_the_railway_error(prod_like_db):
    try:
        report = db.migrate(prod_like_db)
    except db.SchemaMismatchError as exc:  # pragma: no cover
        pytest.fail(f"Railway error is back: {exc}")

    assert report["applied"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert RAILWAY_ERROR not in str(report)


def test_event_price_and_every_record_preserved(prod_like_db):
    before = dump_all(prod_like_db)
    original_columns = cols(prod_like_db)

    db.migrate(prod_like_db)

    after = dump_all(prod_like_db)

    # event_price still exists, in its original position, with its values
    assert "event_price" in cols(prod_like_db)
    assert cols(prod_like_db)[:len(original_columns)] == original_columns
    assert [r["event_price"] for r in after["signal_events"]] == EVENT_PRICES

    # every original value of every table is unchanged
    for table, rows_before in before.items():
        assert len(after[table]) == len(rows_before)
        for old, new in zip(rows_before, after[table]):
            for key, value in old.items():
                assert new[key] == value, (table, key)


def test_price_is_backfilled_from_event_price_only(prod_like_db):
    db.migrate(prod_like_db)

    rows = events(prod_like_db)

    assert [r["price"] for r in rows] == EVENT_PRICES
    assert [r["event_price"] for r in rows] == EVENT_PRICES
    assert all(r["details"] is None for r in rows)


def test_migration_is_idempotent_on_event_price_db(prod_like_db):
    db.migrate(prod_like_db)
    after_first = dump_all(prod_like_db)
    report = db.migrate(prod_like_db)

    assert report["applied"] == []
    assert dump_all(prod_like_db) == after_first
    status = db.migration_status(prod_like_db)
    assert status["pending"] == [] and status["problems"] == []


def test_backup_taken_before_migration_keeps_event_price(prod_like_db):
    before = events(prod_like_db)

    report = db.migrate(prod_like_db)

    backup = Path(report["backup"]["backup_path"])
    assert report["backup"]["integrity_check"] == "ok"
    assert backup.exists()
    assert "price" not in cols(backup)          # the pre-migration layout
    assert events(backup) == before             # rollback copy is faithful


def test_nothing_changed_when_check_only(prod_like_db):
    digest = hashlib.sha256(Path(prod_like_db).read_bytes()).hexdigest()

    db.migration_status(prod_like_db)

    assert hashlib.sha256(
        Path(prod_like_db).read_bytes()).hexdigest() == digest


def test_new_database_does_not_get_event_price(tmp_db):
    db.migrate(tmp_db)

    assert "event_price" not in cols(tmp_db)
    assert "price" in cols(tmp_db)


# ---------------------------------------------------------------
# the application keeps working on that layout
# ---------------------------------------------------------------

def test_signal_tracking_on_event_price_database(prod_like_db):
    sig = sample_signal("ETHUSDT", "LONG", 100.0, 1.0,
                        "2026-12-08T10:00:00+00:00")
    sid, created = st.register_signal_ex(
        sig, "CRYPTO", execution_price=100.0,
        entry_time="2026-12-08T10:00:01+00:00", entry_mode="MARKET")
    assert created

    st.update_signal(sid, high=102.5, low=100.5,
                     candle_time="2026-12-08T10:01:00+00:00")
    st.update_signal(sid, high=103.5, low=101.5,
                     candle_time="2026-12-08T10:02:00+00:00")
    st.update_signal(sid, high=104.5, low=102.0,
                     candle_time="2026-12-08T10:03:00+00:00")

    rows = [r for r in events(prod_like_db) if r["signal_id"] == sid]

    assert [r["event_type"] for r in rows] == ["ENTRY", "TP1", "TP2", "TP3"]
    # both columns carry the same value, so old and new readers agree
    assert [r["price"] for r in rows] == [r["event_price"] for r in rows]
    assert rows[-1]["price"] == pytest.approx(
        sample_signal("ETHUSDT", "LONG", 100.0, 1.0,
                      "2026-12-08T10:00:00+00:00")["tp3"])

    # the existing open legacy signal can be closed too
    open_ids = {s["symbol"]: s["id"] for s in st.get_open_signals()}
    got = st.update_signal(open_ids["SOLUSDT"], high=9.5, low=8.0,
                           candle_time="2026-12-08T09:05:00+00:00")
    assert [e["type"] for e in got] == ["STOP_LOSS"]


def test_event_without_price_on_not_null_event_price(tmp_db):
    build_legacy_db(tmp_db, events_sql=EVENT_PRICE_NOT_NULL_EVENTS,
                    event_prices=EVENT_PRICES)
    db.migrate(tmp_db)

    with db.transaction(tmp_db) as conn:
        assert st.insert_event(conn, 1, "TIMEOUT",
                               "2026-12-08T10:00:00+00:00", None, None)

    last = events(tmp_db)[-1]
    assert last["event_type"] == "TIMEOUT"
    assert last["price"] is None
    assert last["event_price"] == 0.0     # only satisfies the constraint


def test_performance_and_subscribers_on_event_price_database(prod_like_db):
    db.migrate(prod_like_db)

    perf = st.get_performance()

    assert perf["closed"] == 2 and perf["tp3"] == 1 and perf["sl"] == 1
    assert sorted(db.get_subscribers()) == [111, 222]


def test_previous_code_layout_reader_still_sees_event_price(prod_like_db):
    """Rollback safety: an older reader selecting event_price still works."""
    db.migrate(prod_like_db)

    assert [r["event_price"] for r in events(prod_like_db)] == EVENT_PRICES


# ---------------------------------------------------------------
# similar schema compatibility problems
# ---------------------------------------------------------------

def test_extra_nullable_columns_are_preserved_not_fatal(tmp_db):
    build_legacy_db(tmp_db, events_sql=EVENT_PRICE_EVENTS)
    con = sqlite3.connect(str(tmp_db))
    con.execute("ALTER TABLE tracked_signals ADD COLUMN old_note TEXT")
    con.execute("ALTER TABLE subscribers ADD COLUMN username TEXT")
    con.execute("UPDATE tracked_signals SET old_note='keep me'")
    con.commit()
    con.close()

    status = db.migration_status(tmp_db)
    assert status["problems"] == []

    db.migrate(tmp_db)

    con = sqlite3.connect(str(tmp_db))
    assert {r[0] for r in con.execute(
        "SELECT old_note FROM tracked_signals")} == {"keep me"}
    assert "username" in {r[1] for r in con.execute(
        "PRAGMA table_info(subscribers)")}
    con.close()


def test_unknown_not_null_column_without_default_still_stops(tmp_db):
    # NOT NULL without default cannot be filled by the application.
    build_legacy_db(tmp_db, events_sql=EVENT_PRICE_EVENTS.replace(
        "event_price REAL,",
        "event_price REAL, other TEXT NOT NULL DEFAULT 'x',"))
    con = sqlite3.connect(str(tmp_db))
    con.execute("DROP TABLE subscribers")
    con.execute("CREATE TABLE subscribers (chat_id INTEGER PRIMARY KEY, "
                "created_at TEXT NOT NULL, strict TEXT NOT NULL)")
    con.commit()
    con.close()
    digest = hashlib.sha256(Path(tmp_db).read_bytes()).hexdigest()

    with pytest.raises(db.SchemaMismatchError) as exc:
        db.migrate(tmp_db)

    assert "strict" in str(exc.value)
    assert hashlib.sha256(Path(tmp_db).read_bytes()).hexdigest() == digest


def test_migrate_never_drops_or_renames(prod_like_db):
    src = Path(db.__file__).read_text()
    body = src[src.index("# MIGRATIONS (additive only)"):
               src.index("# MIGRATION DRIVER")]

    for forbidden in ("DROP TABLE", "DROP COLUMN", "RENAME", "DELETE FROM"):
        assert forbidden not in body.upper(), forbidden


# ---------------------------------------------------------------
# startup, exactly as Railway runs it
# ---------------------------------------------------------------

def test_python_main_py_starts_on_event_price_database(tmp_path):
    db_path = tmp_path / "vol" / "signals.db"
    build_legacy_db(db_path, events_sql=EVENT_PRICE_EVENTS,
                    with_open=True, event_prices=EVENT_PRICES)

    env = {k: v for k, v in os.environ.items()
           if k not in ("TELEGRAM_BOT_TOKEN", "TWELVE_DATA_API_KEY",
                        "DATABASE_PATH", "ADMIN_CHAT_IDS")}
    env.update({"TELEGRAM_BOT_TOKEN": "123456:ABC-test-token-value",
                "DATABASE_PATH": str(db_path), "ADMIN_CHAT_IDS": "42",
                "PYTHONPATH": str(STUBS)})

    r = subprocess.run([sys.executable, "main.py"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
    out = r.stdout + r.stderr

    assert r.returncode == 0, out
    assert "DATABASE MIGRATION STOPPED" not in out
    assert RAILWAY_ERROR not in out
    assert "STUB run_polling called" in out
    assert "Database migrated to v8" in out
    assert "event_price" in cols(db_path)
    assert [r["event_price"] for r in events(db_path)] == EVENT_PRICES
