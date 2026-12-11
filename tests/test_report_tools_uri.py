"""audit_history.py and shadow_report.py: URI-safe read-only opening."""

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

import audit_history
import shadow_report
import sqlite_readonly
from tests.helpers import EVENT_PRICE_EVENTS, build_legacy_db
from tests.test_shadow_simulator import add_candidate, short_hold  # noqa

SPECIAL_DIRS = [
    "plain", "we#ird", "q?mark", "sp ace", "pct%20x", "a%23b",
    "amp&eq=1", "ünï-çødé", "both#and?x", "100%", "hash#?%&=+ mix",
]


def tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_signals_db(path):
    build_legacy_db(path, events_sql=EVENT_PRICE_EVENTS,
                    event_prices=[1.0, 2.0, 3.0, 4.0])
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=DELETE")     # no WAL sidecar files
    con.close()


def assert_read_only(conn):
    for statement in ("DELETE FROM tracked_signals",
                      "CREATE TABLE intruder (a)"):
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(statement)


# ---------------------------------------------------------------------
# audit_history.py
# ---------------------------------------------------------------------

@pytest.mark.parametrize("name", SPECIAL_DIRS)
def test_audit_history_reads_the_intended_database(name, tmp_path):
    path = tmp_path / name / f"s#{name[:2]}?.db"
    make_signals_db(path)
    before_tree, before_hash = tree(tmp_path), sha(path)
    signals, events = audit_history.load(path)
    assert len(signals) == 3 and len(events) == 4
    conn = audit_history.open_read_only(path)
    assert conn.execute("PRAGMA database_list").fetchone()[2] == \
        str(path.resolve())
    assert_read_only(conn)
    conn.close()
    assert sha(path) == before_hash
    assert tree(tmp_path) == before_tree


@pytest.mark.parametrize("name", ["we#ird", "q?mark", "pct%20x"])
def test_audit_history_cli_on_a_special_path(name, tmp_path, capsys):
    path = tmp_path / "db" / name / "s.db"
    make_signals_db(path)
    tested = tmp_path / "db"
    before_tree, before_hash = tree(tested), sha(path)
    out = tmp_path / "report.md"
    assert audit_history.main([str(path), "--out", str(out)]) == 0
    assert out.read_text()
    assert tree(tested) == before_tree and sha(path) == before_hash


def test_audit_history_refuses_when_a_different_file_is_opened(
        tmp_path, monkeypatch):
    real, other = tmp_path / "real.db", tmp_path / "other.db"
    make_signals_db(real)
    make_signals_db(other)
    original = sqlite_readonly.readonly_uri
    monkeypatch.setattr(
        sqlite_readonly, "readonly_uri",
        lambda path, query="mode=ro": original(other, query))

    with pytest.raises(SystemExit, match="differs from the requested"):
        audit_history.load(real)


def test_audit_history_missing_file_still_fails_and_creates_nothing(
        tmp_path):
    ghost = tmp_path / "no#such?dir" / "s.db"

    with pytest.raises(sqlite3.OperationalError):
        audit_history.load(ghost)

    assert tree(tmp_path) == []


def test_audit_history_not_a_marketscope_db_message_is_unchanged(tmp_path):
    path = tmp_path / "we#ird" / "x.db"
    path.parent.mkdir()
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE other (a)")
    con.commit()
    con.close()
    before_tree = tree(tmp_path)

    with pytest.raises(SystemExit, match="not a MarketScope DB"):
        audit_history.load(path)

    assert tree(tmp_path) == before_tree


# ---------------------------------------------------------------------
# shadow_report.py
# ---------------------------------------------------------------------

@pytest.fixture
def shadow_db(tmp_db, short_hold):
    add_candidate(tmp_db)
    con = sqlite3.connect(str(tmp_db))
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()
    return tmp_db


@pytest.mark.parametrize("name", SPECIAL_DIRS)
def test_shadow_report_reads_the_intended_database(
        name, shadow_db, tmp_path):
    path = tmp_path / "copies" / name / f"s#{name[:2]}?.db"
    path.parent.mkdir(parents=True)
    shutil.copy(shadow_db, path)
    before_tree, before_hash = tree(tmp_path / "copies"), sha(path)
    conn = shadow_report.open_database_read_only(path)
    assert conn.execute("PRAGMA database_list").fetchone()[2] == \
        str(path.resolve())
    rows = shadow_report.load_rows(conn)
    assert len(rows) == 1                      # the intended file's data
    assert_read_only(conn)
    conn.close()
    assert sha(path) == before_hash
    assert tree(tmp_path / "copies") == before_tree


@pytest.mark.parametrize("name", ["we#ird", "q?mark", "pct%20x",
                                  "both#and?x"])
def test_shadow_report_cli_on_a_special_path(
        name, shadow_db, tmp_path, capsys):
    path = tmp_path / "copies" / name / "s.db"
    path.parent.mkdir(parents=True)
    shutil.copy(shadow_db, path)
    before_tree = tree(tmp_path / "copies")
    shadow_report.main([str(path)])
    out = capsys.readouterr().out
    assert json.loads(out)["totals"]["candidates"] == 1
    assert tree(tmp_path / "copies") == before_tree


def test_shadow_report_report_output_is_unchanged_by_the_fix(
        shadow_db, tmp_path, capsys):
    plain = tmp_path / "plain.db"
    odd = tmp_path / "we#ird" / "s.db"
    odd.parent.mkdir()
    shutil.copy(shadow_db, plain)
    shutil.copy(shadow_db, odd)
    shadow_report.main([str(plain)])
    first = capsys.readouterr().out
    shadow_report.main([str(odd)])
    second = capsys.readouterr().out
    assert first == second


def test_shadow_report_refuses_when_a_different_file_is_opened(
        shadow_db, tmp_path, monkeypatch):
    real, other = tmp_path / "real.db", tmp_path / "other.db"
    shutil.copy(shadow_db, real)
    shutil.copy(shadow_db, other)
    original = sqlite_readonly.readonly_uri
    monkeypatch.setattr(
        sqlite_readonly, "readonly_uri",
        lambda path, query="mode=ro": original(other, query))

    with pytest.raises(SystemExit, match="differs from the requested"):
        shadow_report.open_database_read_only(real)


def test_shadow_report_missing_file_still_fails_and_creates_nothing(
        tmp_path):
    ghost = tmp_path / "no#such?dir" / "s.db"

    with pytest.raises(sqlite3.OperationalError):
        shadow_report.open_database_read_only(ghost).execute("SELECT 1")

    assert tree(tmp_path) == []
