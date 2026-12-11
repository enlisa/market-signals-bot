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
