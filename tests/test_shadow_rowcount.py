"""
Read-only verification of the shadow ledger: the row count.

SIMULATED: temporary databases only. The count is a single number; it must
never create the table, change a row, or expose candidate data.
"""
import hashlib
import logging
import os
import re
import sqlite3

import pytest

import config
import db
import shadow_ledger
import signal_engine as se
from tests.test_shadow_foundation import observe

LOGGER = "MarketScope.Crypto"
LINE = re.compile(
    r"^Shadow ledger rows: (\d+|unavailable) \(read-only count of "
    r"shadow_candidates; logged when it changes, at least hourly\)$")


def tree(path):
    return sorted(os.listdir(path.parent))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def fresh_report_state():
    shadow_ledger.reset_report_state()
    yield
    shadow_ledger.reset_report_state()


# ---------------------------------------------------------------------
# count_rows
# ---------------------------------------------------------------------

def test_missing_database_returns_none_and_creates_nothing(tmp_db):
    assert shadow_ledger.count_rows() is None
    assert not tmp_db.exists() and not tmp_db.parent.exists()


def test_missing_table_counts_as_zero_and_is_not_created(tmp_db):
    db.ensure_ready()
    before, files = digest(tmp_db), tree(tmp_db)
    assert shadow_ledger.count_rows() == 0
    con = sqlite3.connect(str(tmp_db))
    names = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert "shadow_candidates" not in names
    assert digest(tmp_db) == before and tree(tmp_db) == files


@pytest.mark.shadow
def test_counts_the_rows_that_were_recorded(tmp_db):
    for i, symbol in enumerate(("BTCUSDT", "ETHUSDT", "SOLUSDT")):
        assert observe(symbol=symbol,
                       candle=f"2026-12-08T10:0{i}:00+00:00") is True

    assert shadow_ledger.count_rows() == 3
    assert observe(symbol="BTCUSDT",
                   candle="2026-12-08T10:00:00+00:00") is False   # duplicate
    assert shadow_ledger.count_rows() == 3


SIDECARS = {"signals.db-wal", "signals.db-shm"}


def read_rows(path):
    con = sqlite3.connect(str(path))
    try:
        return con.execute("SELECT * FROM shadow_candidates").fetchall()
    finally:
        con.close()


@pytest.mark.shadow
def test_counting_never_modifies_the_database(tmp_db):
    observe()
    rows = read_rows(tmp_db)
    before, files = digest(tmp_db), set(tree(tmp_db))

    for _ in range(5):
        assert shadow_ledger.count_rows() == 1

    # The database file is byte-identical and every row is unchanged. The
    # only thing SQLite itself may add next to a WAL database is its own
    # empty -wal/-shm sidecar files (any connection does this); no other
    # file may appear.
    assert digest(tmp_db) == before
    assert set(tree(tmp_db)) - files <= SIDECARS
    assert read_rows(tmp_db) == rows


@pytest.mark.shadow
def test_the_connection_is_opened_read_only_and_cannot_write(
        tmp_db, monkeypatch):
    observe()
    seen = []
    real = sqlite3.connect

    def spy(target, *a, **kw):
        seen.append(str(target))
        conn = real(target, *a, **kw)
        seen.append(conn)
        return conn

    monkeypatch.setattr(shadow_ledger.sqlite3, "connect", spy)
    assert shadow_ledger.count_rows() == 1
    assert "mode=ro" in seen[0] and seen[0].startswith("file:")
    conn = seen[1]

    with pytest.raises(sqlite3.ProgrammingError):     # closed afterwards
        conn.execute("SELECT 1")


def test_a_read_only_connection_refuses_writes(tmp_db):
    """The same URI the counter uses cannot write or create anything."""
    import sqlite_readonly
    db.ensure_ready()
    con = sqlite3.connect(sqlite_readonly.readonly_uri(tmp_db), uri=True)
    con.execute("PRAGMA query_only=ON")

    for statement in ("DELETE FROM subscribers",
                      "CREATE TABLE shadow_candidates (x)",
                      "INSERT INTO subscribers (chat_id, created_at) "
                      "VALUES (1, 'x')"):
        with pytest.raises(sqlite3.OperationalError):
            con.execute(statement)

    con.close()


@pytest.mark.shadow
@pytest.mark.parametrize("folder", ["we#ird", "q?mark", "pct%20x",
                                    "sp ace", "both#and?x"])
def test_special_character_paths_open_the_intended_file(
        tmp_path, monkeypatch, folder):
    path = tmp_path / folder / "signals.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    db.reset_ready_cache()
    observe()
    before = sorted(p.name for p in tmp_path.iterdir())
    assert shadow_ledger.count_rows() == 1
    # no stray file next to the test folders (a mis-encoded URI would create
    # an empty file named after the part of the path before '#' or '?')
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert set(os.listdir(path.parent)) - {"signals.db"} <= SIDECARS
    db.reset_ready_cache()


def test_unreadable_database_returns_none_not_an_exception(tmp_db):
    tmp_db.parent.mkdir(parents=True)
    tmp_db.write_bytes(b"this is not a sqlite database" * 10)
    before = digest(tmp_db)
    assert shadow_ledger.count_rows() is None
    assert digest(tmp_db) == before


# ---------------------------------------------------------------------
# report_row_count: one line, only a number, throttled
# ---------------------------------------------------------------------

@pytest.mark.shadow
def test_report_logs_only_a_number(tmp_db, caplog):
    observe()
    caplog.set_level(logging.INFO)
    assert shadow_ledger.report_row_count() is True
    messages = [r.getMessage() for r in caplog.records
                if "Shadow ledger rows" in r.getMessage()]
    assert len(messages) == 1
    assert LINE.match(messages[0]), messages[0]
    assert "Shadow ledger rows: 1 " in messages[0]
    for word in ("BTCUSDT", "LONG", "entry", "score", "token", "key"):
        assert word.lower() not in messages[0].lower().replace(
            "read-only count of shadow_candidates", "")


@pytest.mark.shadow
def test_report_is_throttled_and_logs_changes_immediately(
        tmp_db, caplog):
    caplog.set_level(logging.INFO)
    clock = Clock()
    observe()

    def lines():
        return [r.getMessage() for r in caplog.records
                if "Shadow ledger rows" in r.getMessage()]

    assert shadow_ledger.report_row_count(clock=clock) is True
    for _ in range(11):                           # an hour of scans
        clock.t += 300
        assert shadow_ledger.report_row_count(clock=clock) is False
    assert len(lines()) == 1

    observe(symbol="ETHUSDT")                     # count changes -> logged
    clock.t += 300
    assert shadow_ledger.report_row_count(clock=clock) is True
    assert "rows: 2 " in lines()[-1]

    clock.t += 3600                               # hourly heartbeat
    assert shadow_ledger.report_row_count(clock=clock) is True
    assert len(lines()) == 3


def test_report_does_nothing_and_reads_nothing_when_disabled(
        tmp_db, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(config, "SHADOW_ENABLED", False)
    monkeypatch.setattr(shadow_ledger, "count_rows",
                        lambda *a, **k: pytest.fail("must not read"))
    assert shadow_ledger.report_row_count() is False
    assert not [r for r in caplog.records
                if "Shadow ledger rows" in r.getMessage()]
    assert not tmp_db.exists()


@pytest.mark.shadow
def test_unavailable_database_is_reported_as_unavailable(
        tmp_db, caplog):
    caplog.set_level(logging.INFO)          # database file does not exist
    assert shadow_ledger.report_row_count() is True
    line = [r.getMessage() for r in caplog.records
            if "Shadow ledger rows" in r.getMessage()][0]
    assert "rows: unavailable" in line and LINE.match(line)


def test_report_never_raises(monkeypatch):
    monkeypatch.setattr(config, "SHADOW_ENABLED", True)
    monkeypatch.setattr(shadow_ledger, "count_rows",
                        lambda *a, **k: 1 / 0)

    class BadLogger:
        def info(self, *a, **k):
            raise RuntimeError("logger down")

    assert shadow_ledger.report_row_count(BadLogger()) is False


# ---------------------------------------------------------------------
# scan integration: no effect on scanning
# ---------------------------------------------------------------------

@pytest.mark.shadow
def test_scan_market_reports_the_count_when_enabled(
        tmp_db, caplog, monkeypatch):
    observe()
    monkeypatch.setattr(se, "analyze_symbol", lambda s: None)
    caplog.set_level(logging.INFO, logger=LOGGER)
    assert se.scan_market() == []
    assert any(LINE.match(r.getMessage()) and "rows: 1 " in r.getMessage()
               for r in caplog.records)


def test_scan_market_is_silent_about_the_ledger_when_disabled(
        tmp_db, caplog, monkeypatch):
    monkeypatch.setattr(se, "analyze_symbol", lambda s: None)
    caplog.set_level(logging.INFO, logger=LOGGER)
    se.scan_market()
    assert not [r for r in caplog.records
                if "Shadow ledger rows" in r.getMessage()]
    assert not tmp_db.exists()


def test_scan_results_are_identical_when_the_reporter_breaks(monkeypatch):
    monkeypatch.setattr(config, "SHADOW_ENABLED", True)
    monkeypatch.setattr(
        se, "analyze_symbol",
        lambda sym: {"symbol": sym} if sym != "ETHUSDT" else None)
    expected = [s["symbol"] for s in se.scan_market()]
    monkeypatch.setattr(shadow_ledger, "report_row_count",
                        lambda *a, **k: 1 / 0)
    assert [s["symbol"] for s in se.scan_market()] == expected == [
        "BTCUSDT", "SOLUSDT"]


def test_strategy_constants_are_untouched():
    assert se.MIN_SCORE == config.MIN_SCORE == 80
    assert (se.TP1_R, se.TP2_R, se.TP3_R) == (2.0, 3.0, 4.0)
    assert config.EMA_PERIODS == [20, 50, 200]
