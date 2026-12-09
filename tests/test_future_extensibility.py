"""
Pins the extension points the future Early Entry Intelligence module relies
on (docs/EARLY_ENTRY_ARCHITECTURE.md). No early-entry logic exists yet.
"""
import sqlite3

import db
import signal_tracker as st


def test_future_migration_can_add_tables_with_backup(tmp_db, monkeypatch):
    db.migrate(tmp_db)
    con = sqlite3.connect(str(tmp_db))
    con.execute(
        "INSERT INTO subscribers (chat_id, created_at) VALUES (111, 'x')"
    )
    con.commit()
    con.close()

    def m5(conn):
        conn.execute(
            "CREATE TABLE IF NOT EXISTS setup_candidates "
            "(id INTEGER PRIMARY KEY, state TEXT NOT NULL)"
        )

    monkeypatch.setattr(
        db, "MIGRATIONS", db.MIGRATIONS + [(99, "future module", m5)]
    )
    monkeypatch.setattr(db, "LATEST_VERSION", 99)

    report = db.migrate(tmp_db)

    assert report["applied"] == [99]
    assert report["backup"]  # backup taken before the change
    con = sqlite3.connect(str(tmp_db))
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM subscribers"
        ).fetchone()[0] == 1
        con.execute("INSERT INTO setup_candidates (state) VALUES ('X')")
        # the extra table does not make the schema check fail
    finally:
        con.close()
    assert db.migration_status(tmp_db)["problems"] == []


def test_event_type_and_status_are_free_text(tmp_db):
    db.migrate(tmp_db)
    con = sqlite3.connect(str(tmp_db))
    try:
        sql = " ".join(
            r[0] or "" for r in con.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' "
                "AND name IN ('tracked_signals','signal_events')"
            )
        )
    finally:
        con.close()
    assert "CHECK" not in sql.upper()
    assert st.OPEN_STATUSES == ("PENDING_ENTRY", "ACTIVE")
