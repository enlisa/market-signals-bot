"""shadow_validate: URI-safe read-only opening of special-character paths."""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

import shadow_validate as sv
import sqlite_readonly
from tests.helpers import EVENT_PRICE_EVENTS, build_legacy_db

SPECIAL_DIRS = [
    "plain", "we#ird", "q?mark", "sp ace", "pct%20x", "a%23b",
    "amp&eq=1", "plus+sign", "semi;colon", "ünï-çødé", "both#and?x",
    "file:colon", "100%", "quote'\"s", "[brackets]", "hash#?%&=+ mix",
]


def make_db(path):
    build_legacy_db(path, events_sql=EVENT_PRICE_EVENTS,
                    event_prices=[1.0, 2.0, 3.0, 4.0])


def tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def assert_read_only(conn):
    for statement in ("DELETE FROM tracked_signals",
                      "CREATE TABLE intruder (a)",
                      "INSERT INTO subscribers (chat_id, created_at) "
                      "VALUES (9, 'x')"):
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(statement)


# ---------------------------------------------------------------------
# Helper module
# ---------------------------------------------------------------------

def test_uri_is_percent_encoded_and_keeps_the_query(tmp_path):
    path = tmp_path / "we#ird?x%y z" / "s.db"
    path.parent.mkdir()
    uri = sqlite_readonly.readonly_uri(path)
    assert uri.endswith("?mode=ro") and uri.count("?") == 1
    assert "#" not in uri and "%23" in uri and "%3F" in uri
    assert "%25" in uri and "%20" in uri
    assert sqlite_readonly.readonly_uri(path, "immutable=1").endswith(
        "?immutable=1")


def test_verify_opened_accepts_the_intended_file_only(tmp_path):
    first, second = tmp_path / "a.db", tmp_path / "b.db"
    make_db(first)
    make_db(second)
    conn = sqlite3.connect(sqlite_readonly.readonly_uri(first), uri=True)
    sqlite_readonly.verify_opened(conn, first)          # no exception

    with pytest.raises(sqlite_readonly.OpenedDatabaseMismatch):
        sqlite_readonly.verify_opened(conn, second)

    with pytest.raises(sqlite3.ProgrammingError):        # closed on mismatch
        conn.execute("SELECT 1")


# ---------------------------------------------------------------------
# open_readonly: immutable mode
# ---------------------------------------------------------------------

@pytest.mark.parametrize("name", SPECIAL_DIRS)
def test_immutable_mode_opens_the_intended_database(name, tmp_path):
    path = tmp_path / name / f"s#{name[:2]}?.db"
    make_db(path)
    before_tree, before_hash = tree(tmp_path), sha(path)
    conn, mode = sv.open_readonly(path)
    assert mode == "immutable"
    assert conn.execute("PRAGMA database_list").fetchone()[2] == \
        str(path.resolve())
    assert conn.execute(
        "SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 3
    assert [r[0] for r in conn.execute(
        "SELECT event_price FROM signal_events ORDER BY id")] == [
        1.0, 2.0, 3.0, 4.0]
    assert_read_only(conn)
    conn.close()
    assert sha(path) == before_hash
    assert tree(tmp_path) == before_tree     # nothing created anywhere


@pytest.mark.parametrize("name", ["we#ird", "q?mark", "pct%20x", "a b"])
def test_clean_wal_database_without_sidecars_stays_immutable(
        name, tmp_path):
    path = tmp_path / name / "s.db"
    make_db(path)
    writer = sqlite3.connect(str(path))
    assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    writer.close()                           # checkpointed, no -wal left
    assert not (path.parent / "s.db-wal").exists()
    before_tree, before_hash = tree(tmp_path), sha(path)
    conn, mode = sv.open_readonly(path)
    assert mode == "immutable"
    assert conn.execute(
        "SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 3
    assert_read_only(conn)
    conn.close()
    assert tree(tmp_path) == before_tree and sha(path) == before_hash


# ---------------------------------------------------------------------
# open_readonly: mode=ro (a non-empty -wal file exists)
# ---------------------------------------------------------------------

@pytest.mark.parametrize("name", ["we#ird", "q?mark", "sp ace", "pct%20x",
                                  "both#and?x", "ünï-çødé"])
def test_wal_with_pending_frames_uses_mode_ro_and_sees_them(
        name, tmp_path):
    path = tmp_path / name / "s.db"
    make_db(path)
    writer = sqlite3.connect(str(path), isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO subscribers (chat_id, created_at) "
                   "VALUES (999, 'x')")
    wal = path.parent / "s.db-wal"
    assert wal.exists() and wal.stat().st_size > 0

    try:
        before_tree, before_hash = tree(tmp_path), sha(path)
        conn, mode = sv.open_readonly(path)
        assert mode == "ro"
        assert conn.execute("PRAGMA database_list").fetchone()[2] == \
            str(path.resolve())
        # the committed but un-checkpointed row is visible: only mode=ro
        # on the intended file can show it
        assert conn.execute(
            "SELECT COUNT(*) FROM subscribers "
            "WHERE chat_id = 999").fetchone()[0] == 1
        assert_read_only(conn)
        conn.close()
        assert sha(path) == before_hash
        assert tree(tmp_path) == before_tree
    finally:
        writer.close()


# ---------------------------------------------------------------------
# Failing safely
# ---------------------------------------------------------------------

def test_a_different_opened_database_raises_validation_error(
        tmp_path, monkeypatch):
    real, other = tmp_path / "real.db", tmp_path / "other.db"
    make_db(real)
    make_db(other)
    attempts = []

    def wrong_uri(path, query="mode=ro"):
        attempts.append(query)
        return sqlite_readonly.readonly_uri.__wrapped__(other, query)

    original = sqlite_readonly.readonly_uri
    wrong_uri.__wrapped__ = original
    monkeypatch.setattr(sqlite_readonly, "readonly_uri", wrong_uri)

    with pytest.raises(sv.ValidationError, match="differs from the "
                       "requested file"):
        sv.open_readonly(real)

    assert len(attempts) == 1            # no fallback to the other mode


def test_missing_database_with_special_path_creates_nothing(tmp_path):
    ghost = tmp_path / "no#such?dir" / "s.db"

    with pytest.raises(sv.ValidationError, match="not found"):
        sv.open_readonly(ghost)

    assert tree(tmp_path) == []


def test_non_sqlite_file_is_refused_and_untouched(tmp_path):
    path = tmp_path / "we#ird" / "junk.db"
    path.parent.mkdir()
    path.write_bytes(b"not a database" * 100)
    before_tree, before_hash = tree(tmp_path), sha(path)

    with pytest.raises(sv.ValidationError):
        sv.run_validation(path, tmp_path / "none")

    assert tree(tmp_path) == before_tree and sha(path) == before_hash


# ---------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------

@pytest.mark.parametrize("name", ["we#ird", "q?mark", "sp ace", "pct%20x",
                                  "both#and?x", "a%23b"])
def test_run_validation_end_to_end_on_a_special_path(name, tmp_path):
    path = tmp_path / name / "s.db"
    make_db(path)
    candles = tmp_path / "candles"
    candles.mkdir()
    before_tree, before_hash = tree(tmp_path), sha(path)
    report = sv.run_validation(path, candles)
    assert report["input"]["unchanged"] is True
    assert report["input"]["integrity_check"] == "ok"
    assert report["input"]["open_mode"] == "immutable"
    assert report["input"]["sha256_before"] == before_hash == \
        report["input"]["sha256_after"]
    assert report["historical_validation"]["summary"]["signals"] == 3
    assert report["input"]["event_price"]["non_null"] == 4
    assert tree(tmp_path) == before_tree     # no stray file in the tree


def test_cli_end_to_end_on_a_special_path(tmp_path):
    path = tmp_path / "db" / "we#ird?" / "s.db"
    make_db(path)
    candles = tmp_path / "candles"
    candles.mkdir()
    tested = tmp_path / "db"
    before_tree = tree(tested)
    out = tmp_path / "out"
    code = sv.main(["--db", str(path), "--candles-dir", str(candles),
                    "--out-dir", str(out)])
    assert code == 0
    assert tree(tested) == before_tree
    data = json.loads((out / "report.json").read_text())
    assert data["input"]["unchanged"] is True
