import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import db
from helpers import (
    LEGACY_EVENTS, build_legacy_db, dump_all,
)

ROOT = Path(__file__).resolve().parent.parent


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def cols(path, table):
    con = sqlite3.connect(str(path))
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    finally:
        con.close()


# ---------------------------------------------------------------
# fresh database
# ---------------------------------------------------------------

def test_fresh_database_reaches_latest_schema(tmp_db):
    report = db.migrate(tmp_db)

    assert report["fresh"] is True
    assert report["applied"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert report["backup"] is None  # nothing to back up

    assert {"price", "details"} <= cols(tmp_db, "signal_events")
    assert {"r_model", "signal_candle_time", "cost_to_risk",
            "risk_distance"} <= cols(tmp_db, "tracked_signals")
    assert "blocked_at" in cols(tmp_db, "subscribers")
    assert db.migration_status(tmp_db)["pending"] == []


def test_migration_is_idempotent(tmp_db):
    db.migrate(tmp_db)
    before = dump_all(tmp_db)
    second = db.migrate(tmp_db)

    assert second["applied"] == []
    assert second["backup"] is None
    assert dump_all(tmp_db) == before


# ---------------------------------------------------------------
# legacy database (the production error: no price column)
# ---------------------------------------------------------------

def test_legacy_migration_preserves_every_record(tmp_db):
    build_legacy_db(tmp_db, with_open=True)
    before = dump_all(tmp_db)

    report = db.migrate(tmp_db)

    assert report["applied"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert "price" in cols(tmp_db, "signal_events")
    assert "details" in cols(tmp_db, "signal_events")

    after = dump_all(tmp_db)

    # Every original row is still there with identical original values.
    for table in ("tracked_signals", "signal_events", "subscribers"):
        assert len(after[table]) == len(before[table])

        for old, new in zip(before[table], after[table]):
            for key, value in old.items():
                assert new[key] == value, (table, key)

    assert report["counts_before"] == report["counts_after"]


def test_backup_is_created_and_verified_before_migration(tmp_db):
    build_legacy_db(tmp_db)
    original_hash_rows = dump_all(tmp_db)

    report = db.migrate(tmp_db)
    backup = report["backup"]

    assert backup is not None
    backup_path = Path(backup["backup_path"])

    assert backup_path.exists()
    assert backup_path.parent == tmp_db.parent / "backups"
    assert backup["integrity_check"] == "ok"
    assert backup["counts"]["tracked_signals"] == 3
    assert backup["counts"]["signal_events"] == 4
    assert backup["counts"]["subscribers"] == 2

    # The backup holds the PRE-migration content and old schema.
    assert dump_all(backup_path) == original_hash_rows
    assert "price" not in cols(backup_path, "signal_events")

    sidecar = Path(str(backup_path) + ".json")
    assert json.loads(sidecar.read_text())["sha256"] == sha(backup_path)


def test_backup_never_overwrites_existing_backup(tmp_db):
    build_legacy_db(tmp_db)

    first = db.backup_database(tmp_db)
    second = db.backup_database(tmp_db)

    assert first["backup_path"] != second["backup_path"]
    assert Path(first["backup_path"]).exists()
    assert Path(second["backup_path"]).exists()


def test_backup_verification_detects_a_bad_copy(tmp_db, tmp_path):
    build_legacy_db(tmp_db)
    report = db.backup_database(tmp_db)

    tampered = tmp_path / "tampered.db"
    tampered.write_bytes(Path(report["backup_path"]).read_bytes())

    con = sqlite3.connect(str(tampered))
    con.execute("DELETE FROM signal_events WHERE id = 1")
    con.commit()
    con.close()

    source = sqlite3.connect(str(tmp_db))
    source.row_factory = sqlite3.Row

    with pytest.raises(db.BackupError):
        db.verify_backup(source, tampered)

    source.close()


def test_failed_backup_aborts_migration_without_changes(
        tmp_db, monkeypatch):
    build_legacy_db(tmp_db)
    before = sha(tmp_db)

    def boom(*a, **k):
        raise db.BackupError("disk full")

    monkeypatch.setattr(db, "backup_database", boom)

    with pytest.raises(db.BackupError):
        db.migrate(tmp_db)

    assert "price" not in cols(tmp_db, "signal_events")
    assert sha(tmp_db) == before


def test_legacy_variant_with_price_but_no_details(tmp_db):
    build_legacy_db(
        tmp_db,
        events_sql=LEGACY_EVENTS.replace(
            "event_time TEXT NOT NULL,",
            "event_time TEXT NOT NULL, price REAL,"),
    )
    db.migrate(tmp_db)

    assert {"price", "details"} <= cols(tmp_db, "signal_events")


# ---------------------------------------------------------------
# schema differs from the expectation -> STOP, change nothing
# ---------------------------------------------------------------

def test_unknown_not_null_column_stops_migration_and_changes_nothing(tmp_db):
    build_legacy_db(tmp_db)
    con = sqlite3.connect(str(tmp_db))
    con.execute("DROP TABLE subscribers")
    con.execute(
        "CREATE TABLE subscribers (chat_id INTEGER PRIMARY KEY, "
        "created_at TEXT NOT NULL, mystery TEXT NOT NULL)")
    con.commit()
    con.close()
    before = sha(tmp_db)

    with pytest.raises(db.SchemaMismatchError) as exc:
        db.migrate(tmp_db)

    assert "mystery" in str(exc.value)
    assert sha(tmp_db) == before
    assert not (tmp_db.parent / "backups").exists()


def test_unknown_nullable_column_is_preserved_and_reported(tmp_db):
    build_legacy_db(
        tmp_db,
        events_sql=LEGACY_EVENTS.replace(
            "event_time TEXT NOT NULL,",
            "event_time TEXT NOT NULL, mystery TEXT,"),
    )

    status = db.migration_status(tmp_db)
    assert status["problems"] == []
    assert any("mystery" in n for n in status["notes"])

    db.migrate(tmp_db)

    assert "mystery" in cols(tmp_db, "signal_events")


def test_missing_required_column_stops_migration(tmp_db):
    build_legacy_db(tmp_db)
    con = sqlite3.connect(str(tmp_db))
    con.execute("DROP TABLE subscribers")
    con.execute("CREATE TABLE subscribers (chat_id INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    before = sha(tmp_db)

    with pytest.raises(db.SchemaMismatchError) as exc:
        db.migrate(tmp_db)

    assert "created_at" in str(exc.value)
    assert sha(tmp_db) == before


def test_duplicate_events_stop_migration_and_roll_back(tmp_db):
    # Legacy events table WITHOUT the unique constraint, with duplicates.
    build_legacy_db(
        tmp_db,
        events_sql=LEGACY_EVENTS.replace(
            ",\n    UNIQUE(signal_id, event_type)", ""),
    )
    con = sqlite3.connect(str(tmp_db))
    con.execute("INSERT INTO signal_events (signal_id, event_type, "
                "event_time) VALUES (1, 'TP3', 'x')")
    con.commit()
    con.close()
    rows_before = dump_all(tmp_db)

    with pytest.raises(db.SchemaMismatchError) as exc:
        db.migrate(tmp_db)

    assert "duplicate" in str(exc.value).lower()
    # Transaction rolled back: still no price column, same rows.
    assert "price" not in cols(tmp_db, "signal_events")
    assert dump_all(tmp_db) == rows_before


def test_failure_mid_migration_rolls_everything_back(tmp_db, monkeypatch):
    build_legacy_db(tmp_db)
    rows_before = dump_all(tmp_db)

    def failing(conn):
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(
        db, "MIGRATIONS",
        db.MIGRATIONS[:2] + [(3, "boom", failing)],
    )

    with pytest.raises(RuntimeError):
        db.migrate(tmp_db)

    assert "price" not in cols(tmp_db, "signal_events")
    assert "schema_migrations" not in {
        r[0] for r in sqlite3.connect(str(tmp_db)).execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert dump_all(tmp_db) == rows_before


def test_duplicate_open_signals_skip_guard_index_without_deleting(
        tmp_db):
    build_legacy_db(tmp_db, with_open=True)
    con = sqlite3.connect(str(tmp_db))
    con.execute(
        "INSERT INTO tracked_signals (signal_key, symbol, market, "
        "direction, entry, stop_loss, tp1, tp2, tp3, signal_time, "
        "status, created_at) VALUES ('k5','SOLUSDT','CRYPTO','LONG',"
        "10,9,12,13,14,'t','ACTIVE','t')")
    con.commit()
    con.close()

    db.migrate(tmp_db)

    con = sqlite3.connect(str(tmp_db))
    n = con.execute("SELECT COUNT(*) FROM tracked_signals").fetchone()[0]
    idx = {r[1] for r in con.execute(
        "PRAGMA index_list(tracked_signals)")}
    con.close()

    assert n == 5
    assert "ux_open_signal_per_symbol" not in idx


# ---------------------------------------------------------------
# status / CLI / auto-migrate switch
# ---------------------------------------------------------------

def test_check_is_read_only(tmp_db):
    build_legacy_db(tmp_db)
    before = sha(tmp_db)

    status = db.migration_status(tmp_db)

    assert status["pending"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert status["problems"] == []
    assert status["columns_to_add"]["signal_events"] == ["details", "price"]
    assert sha(tmp_db) == before


def test_cli_check_and_mismatch_exit_codes(tmp_db):
    build_legacy_db(tmp_db)
    before = sha(tmp_db)

    ok = subprocess.run(
        [sys.executable, "db.py", "--check", str(tmp_db)],
        cwd=ROOT, capture_output=True, text=True)

    assert ok.returncode == 0
    assert json.loads(ok.stdout)["pending"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert sha(tmp_db) == before


def test_auto_migrate_disabled_refuses_pending(tmp_db):
    build_legacy_db(tmp_db)
    before = sha(tmp_db)

    with pytest.raises(db.MigrationError):
        db.ensure_ready(tmp_db, auto_migrate=False)

    assert sha(tmp_db) == before


# ---------------------------------------------------------------
# subscribers
# ---------------------------------------------------------------

def test_subscribers_preserved_and_blocked_flag(tmp_db):
    build_legacy_db(tmp_db)
    db.reset_ready_cache()

    assert sorted(db.get_subscribers()) == [111, 222]

    db.save_subscriber(333)
    assert sorted(db.get_subscribers()) == [111, 222, 333]

    db.mark_subscriber_blocked(222)
    assert sorted(db.get_subscribers()) == [111, 333]
    # the row is kept
    assert 222 in db.get_subscribers(include_blocked=True)

    db.save_subscriber(222)  # /start again
    assert 222 in db.get_subscribers()
