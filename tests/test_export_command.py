"""Admin-only /export: authorization, export integrity, historical fields."""
import asyncio
import csv
import gzip
import hashlib
import io
import json
import sqlite3
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import db
import export_service
from tests.helpers import EVENT_PRICE_EVENTS, build_legacy_db

TOKEN = "123456789:AAFakeToken_abcdefghijk"
ADMIN = 4242


@pytest.fixture
def bot(monkeypatch, tmp_db):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    import main
    main._export_state["last"].clear()
    main._export_state["busy"] = False
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", {ADMIN})
    return main


def run(coro):
    return asyncio.run(coro)


def make_update(user_id=ADMIN, chat_id=None, chat_type="private"):
    sent = []

    async def reply_document(document, filename=None, caption=None, **kw):
        sent.append({"filename": filename, "caption": caption,
                     "data": document.read()})

    msg = SimpleNamespace(reply_text=AsyncMock(),
                          reply_document=reply_document)
    update = SimpleNamespace(
        message=msg,
        effective_chat=SimpleNamespace(
            id=chat_id if chat_id is not None else user_id,
            type=chat_type),
        effective_user=SimpleNamespace(id=user_id))
    return update, msg, sent


def ctx(*args):
    return SimpleNamespace(args=list(args))


def legacy_db(path):
    """A production-like database: event_price only, no `price` column."""
    build_legacy_db(path, events_sql=EVENT_PRICE_EVENTS,
                    event_prices=[100.0, 104.0, 50.0, 51.0])
    con = sqlite3.connect(str(path))
    con.execute("INSERT INTO subscribers (chat_id, created_at) VALUES "
                "(777001, '2026-12-01 10:00:00')")
    con.commit()
    con.close()


def dump(path):
    con = sqlite3.connect(str(path))
    out = {}

    for (name,) in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "ORDER BY name").fetchall():
        out[name] = con.execute(f"SELECT * FROM {name}").fetchall()

    schema = con.execute(
        "SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    con.close()
    return out, schema


def zip_members(blob):
    archive = zipfile.ZipFile(io.BytesIO(blob))
    return {n: archive.read(n) for n in archive.namelist()}


def rows_of(data):
    return list(csv.reader(io.StringIO(data.decode())))


# ---------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------

def test_non_admin_is_refused_and_gets_no_data(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update(user_id=7)
    run(bot.export_command(update, ctx()))
    assert msg.reply_text.call_args[0][0] == bot.NOT_AUTHORIZED_TEXT
    assert sent == []


def test_never_open_when_no_admin_is_configured(bot, tmp_db, monkeypatch):
    legacy_db(tmp_db)
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", set())
    update, msg, sent = make_update(user_id=7)
    run(bot.export_command(update, ctx()))
    assert msg.reply_text.call_args[0][0] == bot.NOT_AUTHORIZED_TEXT
    assert sent == []


def test_admin_must_write_from_a_private_chat(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update(user_id=ADMIN, chat_id=-100123,
                                    chat_type="supergroup")
    run(bot.export_command(update, ctx()))
    assert msg.reply_text.call_args[0][0] == bot.NOT_AUTHORIZED_TEXT
    assert sent == []


def test_a_group_id_in_the_admin_list_does_not_authorise_members(
        bot, tmp_db, monkeypatch):
    legacy_db(tmp_db)
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", {-100123})
    update, msg, sent = make_update(user_id=99, chat_id=-100123,
                                    chat_type="group")
    run(bot.export_command(update, ctx()))
    assert msg.reply_text.call_args[0][0] == bot.NOT_AUTHORIZED_TEXT
    assert sent == []


def test_missing_user_or_chat_is_refused(bot):
    update, msg, sent = make_update()
    update.effective_user = None
    assert bot.export_authorized(update) is False
    update.effective_user = SimpleNamespace(id=ADMIN)
    update.effective_chat = None
    assert bot.export_authorized(update) is False


def test_command_is_registered_without_activity_tracking(bot, monkeypatch):
    monkeypatch.setattr(bot, "prepare_database", lambda: None)
    from telegram.ext import Application
    bot.main()
    handler = [h for h in Application.last.handlers
               if h.command == "export"][0]
    assert handler.callback is bot.export_command   # not track_activity()


# ---------------------------------------------------------------------
# Export integrity and historical fields
# ---------------------------------------------------------------------

def test_csv_zip_matches_the_database_exactly(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    assert len(sent) == 1 and sent[0]["filename"].endswith(".zip")
    files = zip_members(sent[0]["data"])
    assert set(files) == {"tracked_signals.csv", "signal_events.csv",
                          "manifest.json"}
    con = sqlite3.connect(str(tmp_db))

    for table in ("tracked_signals", "signal_events"):
        columns = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
        source = con.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
        exported = rows_of(files[f"{table}.csv"])
        assert exported[0] == columns                   # every column
        assert len(exported) - 1 == len(source) > 0

        for want, got in zip(source, exported[1:]):
            for value, cell in zip(want, got):
                assert cell == ("" if value is None else str(value))

    con.close()
    manifest = json.loads(files["manifest.json"])
    assert manifest["tables"]["tracked_signals"]["rows"] == 3
    assert manifest["tables"]["signal_events"]["rows"] == 4
    assert manifest["tables"]["tracked_signals"]["sha256"] == \
        hashlib.sha256(files["tracked_signals.csv"]).hexdigest()
    assert manifest["exported_at_utc"].endswith("+00:00")


def test_event_price_is_preserved_exactly(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    files = zip_members(sent[0]["data"])
    events = rows_of(files["signal_events.csv"])
    assert "event_price" in events[0]
    index = events[0].index("event_price")
    assert [r[index] for r in events[1:]] == ["100.0", "104.0", "50.0",
                                              "51.0"]
    facts = json.loads(files["manifest.json"])["event_price"]
    assert facts["event_price_column_present"] is True
    assert facts["price_column_present"] is False
    assert facts["event_price_non_null"] == 4


def test_modern_database_exports_price_and_event_price(bot, tmp_db):
    db.ensure_ready()
    con = db.connect()
    con.execute("ALTER TABLE signal_events ADD COLUMN event_price REAL")
    con.execute(
        "INSERT INTO tracked_signals (signal_key, symbol, market, "
        "direction, entry, stop_loss, tp1, tp2, tp3, signal_time, "
        "status, created_at) VALUES ('k','BTCUSDT','CRYPTO','LONG',100,99,"
        "102,103,104,'2026-12-01T10:00:00+00:00','CLOSED',"
        "'2026-12-01T10:00:00+00:00')")
    con.execute(
        "INSERT INTO signal_events (signal_id, event_type, event_time, "
        "price, event_price) VALUES (1,'TP3','2026-12-01T11:00:00+00:00',"
        "104.0, 104.5)")
    con.close()
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    files = zip_members(sent[0]["data"])
    header, row = rows_of(files["signal_events.csv"])
    assert row[header.index("price")] == "104.0"
    assert row[header.index("event_price")] == "104.5"
    facts = json.loads(files["manifest.json"])["event_price"]
    assert facts["event_price_differs_from_price"] == 1


def test_export_does_not_modify_the_database(bot, tmp_db):
    legacy_db(tmp_db)
    before = dump(tmp_db)
    main_hash = hashlib.sha256(tmp_db.read_bytes()).hexdigest()
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert len(sent) == 2
    assert dump(tmp_db) == before
    assert hashlib.sha256(tmp_db.read_bytes()).hexdigest() == main_hash
    names = {t for t in dump(tmp_db)[0]}
    assert "user_activity" not in names          # no activity tracking
    assert "schema_migrations" not in names      # no migration


def test_export_connection_is_read_only(tmp_db):
    legacy_db(tmp_db)
    conn = export_service.open_readonly(tmp_db)

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM tracked_signals")

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("CREATE TABLE x (a)")

    conn.close()


def test_sqlite_copy_is_consistent_and_removes_personal_tables_in_copy_only(
        bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert sent[1]["filename"].endswith(".db.gz")
    copy = tmp_db.parent / "copy.db"
    copy.write_bytes(gzip.decompress(sent[1]["data"]))
    con = sqlite3.connect(str(copy))
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute(
        "SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 3
    assert [r[0] for r in con.execute(
        "SELECT event_price FROM signal_events ORDER BY id")] == [
        100.0, 104.0, 50.0, 51.0]
    assert con.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0] == 0
    con.close()
    source = sqlite3.connect(str(tmp_db))
    assert sorted(r[0] for r in source.execute(
        "SELECT chat_id FROM subscribers")) == [111, 222, 777001]
    source.close()


def test_no_secrets_or_ids_in_any_output(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    blobs = [s["data"] for s in sent] + [
        zip_members(sent[0]["data"])[n] for n in
        ("manifest.json", "tracked_signals.csv", "signal_events.csv")]
    blobs.append(gzip.decompress(sent[1]["data"]))
    captions = " ".join(s["caption"] for s in sent) + " ".join(
        c[0][0] for c in msg.reply_text.call_args_list)

    for needle in (TOKEN.encode(), b"AAFakeToken", str(tmp_db).encode(),
                   b"ADMIN_CHAT_IDS", b"TWELVE_DATA_API_KEY"):
        assert not any(needle in b for b in blobs), needle

    assert TOKEN not in captions and str(tmp_db) not in captions
    assert b"777001" not in zip_members(sent[0]["data"])[
        "manifest.json"]
    assert b"777001" not in gzip.decompress(sent[1]["data"])


# ---------------------------------------------------------------------
# Behaviour and failure handling
# ---------------------------------------------------------------------

def test_unknown_argument_shows_usage_and_exports_nothing(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("everything")))
    assert msg.reply_text.call_args[0][0] == bot.EXPORT_USAGE and not sent


def test_cooldown_blocks_a_second_export(bot, tmp_db, monkeypatch):
    legacy_db(tmp_db)
    clock = [1000.0]
    monkeypatch.setattr(bot, "_export_clock", lambda: clock[0])
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    run(bot.export_command(update, ctx()))
    assert len(sent) == 1
    assert "Please wait" in msg.reply_text.call_args[0][0]
    clock[0] += 61
    run(bot.export_command(update, ctx()))
    assert len(sent) == 2


def test_parallel_export_is_refused(bot, tmp_db):
    legacy_db(tmp_db)
    bot._export_state["busy"] = True
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    assert "already running" in msg.reply_text.call_args[0][0] and not sent
    bot._export_state["busy"] = False


def test_missing_database_fails_safely_and_creates_nothing(bot, tmp_db):
    assert not tmp_db.exists()
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    assert "database file was not found" in msg.reply_text.call_args[0][0]
    assert not tmp_db.exists() and not sent
    assert bot._export_state["busy"] is False


def test_database_without_signal_tables_fails_safely(bot, tmp_db):
    tmp_db.parent.mkdir(parents=True)
    con = sqlite3.connect(str(tmp_db))
    con.execute("CREATE TABLE other (a)")
    con.commit()
    con.close()
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    assert "does not contain the signal tables" in \
        msg.reply_text.call_args[0][0]
    assert not sent


def test_upload_limit_is_enforced(bot, tmp_db, monkeypatch):
    legacy_db(tmp_db)
    monkeypatch.setattr(export_service, "MAX_UPLOAD_BYTES", 10)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    assert "upload limit" in msg.reply_text.call_args[0][0] and not sent


def test_unexpected_error_hides_details(bot, tmp_db, monkeypatch):
    legacy_db(tmp_db)

    def boom(*a, **k):
        raise RuntimeError(f"secret detail {TOKEN} {tmp_db}")

    monkeypatch.setattr(export_service, "export_signals_zip", boom)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    text = msg.reply_text.call_args[0][0]
    assert text == "Export failed. See the server log."
    assert TOKEN not in text and str(tmp_db) not in text
    assert bot._export_state["busy"] is False


def test_zip_verification_detects_tampering(tmp_db, tmp_path):
    legacy_db(tmp_db)
    result = export_service.export_signals_zip(tmp_db, tmp_path)
    manifest = json.loads(zip_members(result["path"].read_bytes())[
        "manifest.json"])
    manifest["tables"]["tracked_signals"]["rows"] += 1

    with pytest.raises(export_service.ExportError):
        export_service.verify_zip(result["path"], manifest)


def test_temporary_files_are_removed(bot, tmp_db, monkeypatch, tmp_path):
    legacy_db(tmp_db)
    import tempfile
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert len(sent) == 2 and list(scratch.iterdir()) == []


def test_other_commands_and_signal_logic_are_untouched():
    from pathlib import Path
    for name in ("signal_engine.py", "forex_signal_engine.py",
                 "signal_tracker.py", "notifications.py", "config.py"):
        assert "export_service" not in Path(name).read_text()


# ---------------------------------------------------------------------
# Improvement 1: audit logging
# ---------------------------------------------------------------------

import logging
import re
import threading

AUDIT_TS = re.compile(r"ts=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00")


def audit_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if "EXPORT_AUDIT" in r.getMessage()]


def assert_clean(text, tmp_db):
    assert not re.search(rf"\b{ADMIN}\b", text)
    for needle in (TOKEN, "AAFakeToken", str(tmp_db), "777001",
                   "Traceback", "TELEGRAM_BOT_TOKEN"):
        assert needle not in text, needle


def test_audit_log_start_and_success(bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    lines = audit_lines(caplog)
    assert len(lines) == 2
    assert "event=start outcome=started kind=csv+sqlite" in lines[0]
    assert "event=success outcome=delivered kind=csv+sqlite" in lines[1]
    assert "signals=3 events=4 counts_verified=True" in lines[1]
    assert all(AUDIT_TS.search(line) for line in lines)
    assert_clean("\n".join(r.getMessage() for r in caplog.records)
                 + "\n".join(str(r.exc_text) for r in caplog.records),
                 tmp_db)


def test_audit_log_csv_only_marks_counts_not_applicable(
        bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    lines = audit_lines(caplog)
    assert "kind=csv " in lines[1] + " " and "counts_verified=False" in \
        lines[1]


def test_audit_log_failure_is_logged_with_a_safe_reason(
        bot, tmp_db, caplog):
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))               # no database
    lines = audit_lines(caplog)
    assert len(lines) == 2 and "event=start" in lines[0]
    assert "event=failure outcome=refused" in lines[1]
    assert 'reason="The database file was not found."' in lines[1]
    assert AUDIT_TS.search(lines[1])
    assert_clean("\n".join(r.getMessage() for r in caplog.records), tmp_db)


def test_audit_log_unexpected_error_logs_only_the_class(
        bot, tmp_db, caplog, monkeypatch):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)

    def boom(*a, **k):
        raise RuntimeError(f"secret {TOKEN} {tmp_db} 777001")

    monkeypatch.setattr(export_service, "export_signals_zip", boom)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx()))
    lines = audit_lines(caplog)
    assert "event=failure outcome=error" in lines[1]
    assert "error_type=RuntimeError" in lines[1]
    assert all(r.exc_info is None for r in caplog.records)
    everything = "\n".join(r.getMessage() for r in caplog.records)
    assert_clean(everything, tmp_db)
    assert "secret" not in everything


def test_audit_log_covers_a_delivery_failure(bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()

    async def broken(document, filename=None, caption=None, **kw):
        raise ConnectionError(f"telegram down {TOKEN}")

    msg.reply_document = broken
    run(bot.export_command(update, ctx()))
    lines = audit_lines(caplog)
    assert "event=failure outcome=error" in lines[-1]
    assert "error_type=ConnectionError" in lines[-1]
    assert not any(l for l in lines if "event=success" in l)
    assert_clean("\n".join(r.getMessage() for r in caplog.records), tmp_db)


def test_refused_requests_are_not_audited_as_exports(bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update(user_id=7)
    run(bot.export_command(update, ctx()))
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("bogus")))
    assert audit_lines(caplog) == []


# ---------------------------------------------------------------------
# Improvement 2: row counts of every table verified before delivery
# ---------------------------------------------------------------------

def test_copy_counts_every_table_and_expects_personal_tables_empty(
        tmp_db, tmp_path):
    legacy_db(tmp_db)
    result = export_service.export_sqlite_copy(tmp_db, tmp_path)
    assert result["counts_verified"] is True
    assert result["source_counts"] == {
        "signal_events": 4, "subscribers": 3, "tracked_signals": 3}
    assert result["copy_counts"] == {
        "signal_events": 4, "subscribers": 0, "tracked_signals": 3}
    assert result["rows"] == {"tracked_signals": 3, "signal_events": 4}
    assert export_service.expected_copy_counts(
        {"a": 5, "subscribers": 9, "user_activity": 2}) == {
        "a": 5, "subscribers": 0, "user_activity": 0}


def tamper_second_count(monkeypatch, change):
    real = export_service._row_counts
    calls = []

    def wrapper(conn):
        counts = real(conn)
        calls.append(1)

        if len(calls) == 2:                  # the second call is the copy
            change(counts)

        return counts

    monkeypatch.setattr(export_service, "_row_counts", wrapper)


@pytest.mark.parametrize("change", [
    lambda c: c.update(tracked_signals=c["tracked_signals"] + 1),
    lambda c: c.update(signal_events=c["signal_events"] - 1),
    lambda c: c.update(subscribers=1),
    lambda c: c.pop("signal_events"),
    lambda c: c.update(extra_table=0),
])
def test_any_count_mismatch_fails_safely_and_leaves_no_file(
        tmp_db, tmp_path, monkeypatch, change):
    legacy_db(tmp_db)
    out = tmp_path / "out"
    out.mkdir()
    tamper_second_count(monkeypatch, change)

    with pytest.raises(export_service.ExportError,
                       match="does not match the source row counts"):
        export_service.export_sqlite_copy(tmp_db, out)

    assert list(out.iterdir()) == []


def test_mismatch_sends_nothing_at_all_and_is_audited(
        bot, tmp_db, monkeypatch, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    tamper_second_count(monkeypatch,
                        lambda c: c.update(tracked_signals=0))
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert sent == []                                # not even the CSV zip
    assert "does not match the source row counts" in \
        msg.reply_text.call_args[0][0]
    lines = audit_lines(caplog)
    assert "event=failure outcome=refused" in lines[-1]
    assert "event=success" not in "".join(lines)
    assert bot._export_state["busy"] is False


def test_live_writes_during_the_copy_never_cause_a_false_mismatch(
        tmp_db, tmp_path):
    db.ensure_ready()
    con = db.connect()
    con.execute("ALTER TABLE signal_events ADD COLUMN event_price REAL")
    con.execute("INSERT INTO subscribers (chat_id, created_at) "
                "VALUES (1, 'x')")
    con.close()
    stop = threading.Event()
    errors = []

    def writer():
        c = db.connect()
        n = 0

        while not stop.is_set():
            n += 1
            try:
                c.execute("BEGIN IMMEDIATE")
                c.execute(
                    "INSERT INTO tracked_signals (signal_key, symbol, "
                    "market, direction, entry, stop_loss, tp1, tp2, tp3, "
                    "signal_time, status, created_at) VALUES "
                    "(?, 'ETHUSDT','CRYPTO','LONG',1,0.5,2,3,4,'t',"
                    "'CLOSED','t')", (f"w{n}",))
                c.execute(
                    "INSERT INTO signal_events (signal_id, event_type, "
                    "event_time, price, event_price) VALUES ("
                    "(SELECT MAX(id) FROM tracked_signals),'ENTRY','t',1,1)")
                c.execute("COMMIT")
            except Exception as exc:                  # pragma: no cover
                errors.append(repr(exc))

        c.close()

    thread = threading.Thread(target=writer)
    thread.start()

    try:
        for _ in range(6):
            result = export_service.export_sqlite_copy(tmp_db, tmp_path)
            assert result["counts_verified"] is True
            assert result["copy_counts"]["subscribers"] == 0
            assert result["source_counts"]["subscribers"] == 1
    finally:
        stop.set()
        thread.join()

    assert errors == []


# ---------------------------------------------------------------------
# Improvement 3: the SQLite copy is NOT a restore backup (documented)
# ---------------------------------------------------------------------

def test_warning_is_in_usage_caption_manifest_and_docs(bot, tmp_db):
    from pathlib import Path
    legacy_db(tmp_db)
    assert "NOT a restore backup" in bot.EXPORT_USAGE
    assert "excludes subscribers and user_activity" in bot.EXPORT_USAGE
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    caption = sent[1]["caption"]
    assert "NOT a restore backup" in caption
    assert "subscribers" in caption and "user_activity" in caption
    manifest = json.loads(zip_members(sent[0]["data"])["manifest.json"])
    assert any("NOT a restore backup" in n for n in manifest["notes"])
    doc = Path("docs/EXPORT_COMMAND.md").read_text()
    assert "WARNING: the SQLite copy is NOT a restore backup" in doc
    assert "excludes the contents of `subscribers` and" in doc
    assert "`user_activity`" in doc
    assert "python db.py --backup" in doc


def test_unknown_argument_usage_carries_the_warning(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("zzz")))
    assert "NOT a restore backup" in msg.reply_text.call_args[0][0]


# ---------------------------------------------------------------------
# G1: URI-special characters in the database path
# ---------------------------------------------------------------------

from pathlib import Path

SPECIAL_DIRS = [
    "we#ird", "q?mark", "sp ace", "pct%20x", "amp&eq=1", "plus+sign",
    "semi;colon", "ünï-çødé", "both#and?x", "tilde~(paren)", "a%23b",
    "file:colon", "100%", "quote'\"s", "[brackets]", "hash#?%&=+ mix",
]


def tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


@pytest.mark.parametrize("name", SPECIAL_DIRS)
def test_special_characters_in_the_path_open_the_intended_db_read_only(
        name, tmp_path):
    folder = tmp_path / name
    path = folder / f"s#{name[:3]}?.db"
    legacy_db(path)
    before_tree = tree(tmp_path)
    before_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    conn = export_service.open_readonly(path)

    assert conn.execute(
        "SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 3
    assert conn.execute("PRAGMA database_list").fetchone()[2] == \
        str(path.resolve())

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM tracked_signals")

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("CREATE TABLE intruder (a)")

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO subscribers (chat_id, created_at) "
                     "VALUES (9, 'x')")

    conn.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before_hash
    assert tree(tmp_path) == before_tree          # no stray file anywhere


@pytest.mark.parametrize("name", ["we#ird", "q?mark", "sp ace", "pct%20x"])
def test_exports_work_from_a_path_with_special_characters(name, tmp_path):
    path = tmp_path / name / "s.db"
    legacy_db(path)
    out = tmp_path / "out"
    out.mkdir()
    archive = export_service.export_signals_zip(path, out)
    assert archive["rows"] == {"tracked_signals": 3, "signal_events": 4}
    copy = export_service.export_sqlite_copy(path, out)
    assert copy["counts_verified"] is True
    assert not [p for p in tmp_path.rglob("*") if p.name in
                ("we", "q", "pct", "sp")]           # truncated-path strays


def test_a_missing_special_path_creates_nothing(tmp_path):
    ghost = tmp_path / "no#such?dir" / "s.db"

    with pytest.raises(export_service.ExportError,
                       match="database file was not found"):
        export_service.open_readonly(ghost)

    assert tree(tmp_path) == []


def test_wrong_file_opened_is_detected(tmp_path, monkeypatch):
    real = tmp_path / "real.db"
    other = tmp_path / "other.db"
    legacy_db(real)
    legacy_db(other)
    monkeypatch.setattr(
        export_service, "quote",
        lambda value, safe="/": str(other.resolve()))

    with pytest.raises(export_service.ExportError,
                       match="could not be opened read-only"):
        export_service.open_readonly(real)


def test_uri_always_keeps_mode_ro(tmp_path, monkeypatch):
    seen = []
    real_connect = sqlite3.connect
    path = tmp_path / "we#ird?" / "s.db"
    legacy_db(path)

    def spy(target, *a, **k):
        seen.append(target)
        return real_connect(target, *a, **k)

    monkeypatch.setattr(export_service.sqlite3, "connect", spy)
    export_service.open_readonly(path).close()
    uri = seen[0]
    assert uri.endswith("?mode=ro") and uri.count("?") == 1
    assert "#" not in uri and "%23" in uri and "%3F" in uri


# ---------------------------------------------------------------------
# G2: partial Telegram delivery is reported explicitly
# ---------------------------------------------------------------------

def fail_second_upload(msg, sent):
    calls = [0]

    async def reply_document(document, filename=None, caption=None, **kw):
        calls[0] += 1

        if calls[0] == 2:
            raise ConnectionError(f"upload failed {TOKEN}")

        sent.append({"filename": filename, "caption": caption,
                     "data": document.read()})

    msg.reply_document = reply_document


def test_partial_delivery_is_reported_clearly(bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    fail_second_upload(msg, sent)
    run(bot.export_command(update, ctx("db")))
    assert len(sent) == 1 and sent[0]["filename"].endswith(".zip")
    text = msg.reply_text.call_args[0][0]
    assert text.startswith("Export PARTIAL")
    assert f"Delivered: CSV zip ({sent[0]['filename']})" in text
    assert re.search(
        r"SQLite copy \(marketscope-backup-\d{8}T\d{6}Z\.db\.gz\) "
        r"may not have been delivered", text)
    assert "NOT delivered" not in text and "not delivered" not in text
    assert "check this chat before retrying" in text
    assert "/export db again" in text
    assert TOKEN not in text and str(tmp_db) not in text
    assert "Export failed" not in text
    assert bot._export_state["busy"] is False


def test_partial_delivery_is_never_audited_as_success(
        bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    fail_second_upload(msg, sent)
    run(bot.export_command(update, ctx("db")))
    lines = audit_lines(caplog)
    assert len(lines) == 2 and "event=start" in lines[0]
    assert ("event=failure outcome=partial kind=csv+sqlite "
            "delivered=csv_zip delivery_unconfirmed=sqlite_copy "
            "error_type=ConnectionError") in lines[1]
    assert "not_delivered" not in lines[1]
    joined = " ".join(lines)
    assert "event=success" not in joined and "outcome=delivered" not in \
        joined
    assert AUDIT_TS.search(lines[1])
    assert_clean("\n".join(r.getMessage() for r in caplog.records), tmp_db)
    assert all(r.levelno >= logging.ERROR for r in caplog.records
               if "outcome=partial" in r.getMessage())


def test_first_upload_failing_is_not_called_partial(bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()

    async def broken(document, filename=None, caption=None, **kw):
        raise ConnectionError("down")

    msg.reply_document = broken
    run(bot.export_command(update, ctx("db")))
    assert msg.reply_text.call_args[0][0] == \
        "Export failed. See the server log."
    lines = audit_lines(caplog)
    assert "outcome=error" in lines[-1] and "partial" not in lines[-1]


def test_csv_only_upload_failure_is_not_partial(bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()

    async def broken(document, filename=None, caption=None, **kw):
        raise ConnectionError("down")

    msg.reply_document = broken
    run(bot.export_command(update, ctx()))
    assert "PARTIAL" not in msg.reply_text.call_args[0][0]
    assert "outcome=error" in audit_lines(caplog)[-1]


def test_partial_delivery_cleans_up_and_allows_a_retry(
        bot, tmp_db, monkeypatch, tmp_path):
    import tempfile
    legacy_db(tmp_db)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    clock = [500.0]
    monkeypatch.setattr(bot, "_export_clock", lambda: clock[0])
    update, msg, sent = make_update()
    fail_second_upload(msg, sent)
    run(bot.export_command(update, ctx("db")))
    assert list(scratch.iterdir()) == []
    update2, msg2, sent2 = make_update()
    clock[0] += 61
    run(bot.export_command(update2, ctx("db")))
    assert len(sent2) == 2 and "PARTIAL" not in " ".join(
        c[0][0] for c in msg2.reply_text.call_args_list)


def test_full_success_is_unchanged_and_logged_as_delivered(
        bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert len(sent) == 2
    assert "event=success outcome=delivered" in audit_lines(caplog)[-1]
    assert "PARTIAL" not in " ".join(
        c[0][0] for c in msg.reply_text.call_args_list)


def test_partial_wording_never_claims_certainty_about_the_failed_file(
        bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    fail_second_upload(msg, sent)
    run(bot.export_command(update, ctx("db")))
    text = msg.reply_text.call_args[0][0]
    assert "may not have been delivered" in text
    assert text.count("Delivered:") == 1            # only the confirmed zip
    assert sent[0]["filename"] in text
    assert "Export failed" not in text and "success" not in text.lower()


def test_documentation_describes_partial_delivery_and_audit_fields():
    doc = Path("docs/EXPORT_COMMAND.md").read_text()
    assert "may not have been delivered" in doc
    assert "outcome=partial" in doc and "delivery_unconfirmed" in doc
