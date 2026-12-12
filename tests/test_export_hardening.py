"""
Regression tests for the export risks G3-G6.

SIMULATED: the Telegram message/update objects are fakes and the database is
a temporary file. No Telegram, Railway or production connection is made, so
real Telegram timeout behaviour is NOT proven here.

G3  a failing status reply must not raise out of the handler
G4  edited messages (update.message is None) must not crash /export
G5  the CSV row count is cross-checked with an independent COUNT(*)
G6  upload timeouts, cancellation and temporary-folder cleanup
"""
import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import export_service
from tests.test_export_command import (   # noqa: F401  (fixtures + helpers)
    ADMIN, TOKEN, bot, ctx, legacy_db, make_update, run, zip_members)


def audit_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if "EXPORT_AUDIT" in r.getMessage()]


@pytest.fixture
def private_tmp(tmp_path, monkeypatch):
    """Temporary export folders go here so leftovers can be detected."""
    import tempfile
    folder = tmp_path / "systmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


# ======================================================================
# G3: replies that fail
# ======================================================================

def failing_reply(message_text=f"telegram down {TOKEN}"):
    return AsyncMock(side_effect=ConnectionError(message_text))


def test_g3_refusal_reply_failure_does_not_raise(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update(user_id=7)           # not an admin
    msg.reply_text = failing_reply()
    run(bot.export_command(update, ctx()))               # must not raise
    assert sent == []


def test_g3_usage_busy_and_cooldown_replies_failures_do_not_raise(
        bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    msg.reply_text = failing_reply()
    run(bot.export_command(update, ctx("bogus")))        # usage
    bot._export_state["busy"] = True
    run(bot.export_command(update, ctx()))               # busy
    bot._export_state["busy"] = False
    bot._export_state["last"][ADMIN] = bot._export_clock()
    run(bot.export_command(update, ctx()))               # cooldown
    assert sent == []


def test_g3_failed_export_reply_failure_is_audited_and_does_not_raise(
        bot, tmp_db, caplog):
    # a database without the signal tables -> ExportError -> failure reply
    tmp_db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(tmp_db))
    con.execute("CREATE TABLE unrelated (id INTEGER)")
    con.commit()
    con.close()
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    msg.reply_text = failing_reply()
    run(bot.export_command(update, ctx()))               # must not raise
    lines = audit_lines(caplog)
    assert any("event=failure outcome=refused" in l for l in lines)
    assert bot._export_state["busy"] is False


def test_g3_partial_report_reply_failure_still_audits_partial(
        bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    calls = [0]

    async def reply_document(document, filename=None, caption=None, **kw):
        calls[0] += 1
        if calls[0] == 2:
            raise ConnectionError("upload failed")
        sent.append(filename)

    msg.reply_document = reply_document
    msg.reply_text = failing_reply()
    run(bot.export_command(update, ctx("db")))           # must not raise
    assert len(sent) == 1
    assert any("outcome=partial" in l for l in audit_lines(caplog))
    assert not any("outcome=delivered" in l for l in audit_lines(caplog))


def test_g3_a_failed_preparing_reply_does_not_abort_the_export(
        bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    msg.reply_text = failing_reply()
    run(bot.export_command(update, ctx()))
    assert len(sent) == 1 and sent[0]["filename"].endswith(".zip")


def test_g3_reply_failures_log_only_the_exception_class(
        bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update(user_id=7)
    msg.reply_text = failing_reply()
    run(bot.export_command(update, ctx()))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "ConnectionError" in text
    assert TOKEN not in text and "AAFakeToken" not in text
    assert "telegram down" not in text


# ======================================================================
# G4: edited messages
# ======================================================================

def edited_update(base_update, msg):
    base_update.message = None
    base_update.edited_message = msg
    base_update.effective_message = msg
    return base_update


def test_g4_edited_message_is_answered_through_effective_message(
        bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(edited_update(update, msg), ctx()))
    assert len(sent) == 1 and sent[0]["filename"].endswith(".zip")


def test_g4_edited_non_admin_is_refused_not_crashed(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update(user_id=7)
    run(bot.export_command(edited_update(update, msg), ctx()))
    assert msg.reply_text.call_args[0][0] == bot.NOT_AUTHORIZED_TEXT
    assert sent == []


def test_g4_update_without_any_message_does_nothing_safely(
        bot, tmp_db, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    update.message = None
    update.effective_message = None
    run(bot.export_command(update, ctx()))               # no AttributeError
    assert sent == []
    assert audit_lines(caplog) == []
    assert bot._export_state["busy"] is False
    assert ADMIN not in bot._export_state["last"]        # no cooldown burnt


def test_g4_a_normal_message_still_works(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert [s["filename"].split(".")[-1] for s in sent] == ["zip", "gz"]


# ======================================================================
# G5: independent COUNT(*) cross-check
# ======================================================================

def table_count(path, table):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def test_g5_manifest_records_the_independent_source_count(
        bot, tmp_db, tmp_path):
    legacy_db(tmp_db)
    out = tmp_path / "out"
    out.mkdir()
    result = export_service.export_signals_zip(tmp_db, out)
    manifest = json.loads(zip_members(result["path"].read_bytes())[
        "manifest.json"])

    for table in ("tracked_signals", "signal_events"):
        info = manifest["tables"][table]
        assert info["source_row_count"] == table_count(tmp_db, table)
        assert info["source_row_count"] == info["rows"]


def test_g5_a_count_mismatch_refuses_the_export_and_leaves_no_zip(
        bot, tmp_db, tmp_path, monkeypatch):
    legacy_db(tmp_db)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(export_service, "_count",
                        lambda conn, table: 999)
    with pytest.raises(export_service.ExportError,
                       match="source row count"):
        export_service.export_signals_zip(tmp_db, out)
    assert list(out.iterdir()) == []


def test_g5_the_handler_sends_nothing_on_a_count_mismatch(
        bot, tmp_db, monkeypatch, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(export_service, "_count",
                        lambda conn, table: 999)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert sent == []
    text = msg.reply_text.call_args[0][0]
    assert text.startswith("Export failed:") and "source row count" in text
    assert any("outcome=refused" in l for l in audit_lines(caplog))


def test_g5_verify_zip_rejects_a_tampered_source_count(
        bot, tmp_db, tmp_path):
    legacy_db(tmp_db)
    out = tmp_path / "out"
    out.mkdir()
    result = export_service.export_signals_zip(tmp_db, out)
    manifest = json.loads(zip_members(result["path"].read_bytes())[
        "manifest.json"])
    manifest["tables"]["signal_events"]["source_row_count"] += 1
    with pytest.raises(export_service.ExportError,
                       match="source row count"):
        export_service.verify_zip(result["path"], manifest)


def test_g5_verify_zip_still_accepts_a_manifest_without_the_new_field(
        bot, tmp_db, tmp_path):
    legacy_db(tmp_db)
    out = tmp_path / "out"
    out.mkdir()
    result = export_service.export_signals_zip(tmp_db, out)
    manifest = json.loads(zip_members(result["path"].read_bytes())[
        "manifest.json"])

    for info in manifest["tables"].values():
        info.pop("source_row_count")

    export_service.verify_zip(result["path"], manifest)   # no raise


def test_g5_event_price_and_every_row_are_still_exported(
        bot, tmp_db, tmp_path):
    legacy_db(tmp_db)
    out = tmp_path / "out"
    out.mkdir()
    result = export_service.export_signals_zip(tmp_db, out)
    files = zip_members(result["path"].read_bytes())
    manifest = json.loads(files["manifest.json"])
    assert manifest["tables"]["signal_events"]["rows"] == 4
    assert manifest["event_price"]["event_price_non_null"] == 4
    assert b"event_price" in files["signal_events.csv"].splitlines()[0]


# ======================================================================
# G6: upload timeouts, cancellation, cleanup
# ======================================================================

def test_g6_uploads_carry_explicit_timeouts(bot, tmp_db):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    seen = []

    async def reply_document(document, filename=None, caption=None, **kw):
        seen.append(kw)

    msg.reply_document = reply_document
    run(bot.export_command(update, ctx("db")))
    assert len(seen) == 2
    for kw in seen:
        for name in ("read_timeout", "write_timeout",
                     "connect_timeout", "pool_timeout"):
            assert kw[name] == bot.EXPORT_UPLOAD_TIMEOUT_SECONDS == 120
    assert bot.EXPORT_UPLOAD_HARD_LIMIT_SECONDS > \
        bot.EXPORT_UPLOAD_TIMEOUT_SECONDS


def test_g6_a_hanging_first_upload_ends_as_a_reported_failure(
        bot, tmp_db, monkeypatch, caplog, private_tmp):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(bot, "EXPORT_UPLOAD_HARD_LIMIT_SECONDS", 0.05)
    update, msg, sent = make_update()

    async def hang(document, filename=None, caption=None, **kw):
        await asyncio.sleep(30)

    msg.reply_document = hang
    started = time.monotonic()
    run(bot.export_command(update, ctx()))
    assert time.monotonic() - started < 5
    assert msg.reply_text.call_args[0][0] == \
        "Export failed. See the server log."
    assert any("outcome=error" in l and "error_type=TimeoutError" in l
               for l in audit_lines(caplog))
    assert bot._export_state["busy"] is False
    assert list(private_tmp.iterdir()) == []


def test_g6_a_hanging_second_upload_is_reported_as_partial(
        bot, tmp_db, monkeypatch, caplog):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(bot, "EXPORT_UPLOAD_HARD_LIMIT_SECONDS", 0.05)
    update, msg, sent = make_update()
    calls = [0]

    async def reply_document(document, filename=None, caption=None, **kw):
        calls[0] += 1
        if calls[0] == 2:
            await asyncio.sleep(30)
        sent.append(filename)

    msg.reply_document = reply_document
    run(bot.export_command(update, ctx("db")))
    assert len(sent) == 1
    assert "may not have been delivered" in msg.reply_text.call_args[0][0]
    assert any("outcome=partial" in l and "delivery_unconfirmed=sqlite_copy"
               in l for l in audit_lines(caplog))


def test_g6_cancellation_during_upload_is_audited_and_cleans_up(
        bot, tmp_db, caplog, private_tmp):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()

    async def scenario():
        gate = asyncio.Event()

        async def reply_document(document, filename=None, caption=None, **kw):
            gate.set()
            await asyncio.sleep(30)

        msg.reply_document = reply_document
        task = asyncio.ensure_future(bot.export_command(update, ctx()))
        await asyncio.wait_for(gate.wait(), 10)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    lines = audit_lines(caplog)
    assert any("outcome=cancelled" in l and
               "delivery_unconfirmed=csv_zip" in l for l in lines)
    assert not any("outcome=delivered" in l for l in lines)
    assert bot._export_state["busy"] is False
    assert list(private_tmp.iterdir()) == []


def test_g6_cancellation_waits_for_the_build_thread_before_cleanup(
        bot, tmp_db, monkeypatch, caplog, private_tmp):
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    update, msg, sent = make_update()
    started = threading.Event()
    record = {}
    real = export_service.export_signals_zip

    def slow(db_path, folder, **kw):
        started.set()
        time.sleep(0.4)
        record["folder_still_there"] = os.path.isdir(folder)
        return real(db_path, folder, **kw)

    monkeypatch.setattr(export_service, "export_signals_zip", slow)

    async def scenario():
        task = asyncio.ensure_future(bot.export_command(update, ctx()))

        while not started.is_set():
            await asyncio.sleep(0.01)

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        # the handler has fully unwound: the worker must be finished
        assert "folder_still_there" in record

    asyncio.run(scenario())
    assert record["folder_still_there"] is True       # not deleted under it
    assert list(private_tmp.iterdir()) == []          # and removed after
    assert any("outcome=cancelled" in l for l in audit_lines(caplog))
    assert bot._export_state["busy"] is False
    assert sent == []


def test_g6_busy_flag_is_released_after_every_outcome(
        bot, tmp_db, monkeypatch):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    msg.reply_document = AsyncMock(side_effect=ConnectionError("x"))
    run(bot.export_command(update, ctx()))
    assert bot._export_state["busy"] is False


def test_g6_cleanup_errors_cannot_turn_a_delivery_into_a_failure(
        bot, tmp_db, monkeypatch, caplog):
    import sys
    import tempfile
    legacy_db(tmp_db)
    caplog.set_level(logging.INFO)
    seen = {}
    real = tempfile.TemporaryDirectory

    class Recording(real):
        def __init__(self, *a, **kw):
            seen.update(kw)
            super().__init__(*a, **kw)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", Recording)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert len(sent) == 2
    assert any("event=success outcome=delivered" in l
               for l in audit_lines(caplog))

    if sys.version_info >= (3, 10):
        assert seen.get("ignore_cleanup_errors") is True


def test_g6_no_leftover_files_after_a_normal_export(
        bot, tmp_db, private_tmp):
    legacy_db(tmp_db)
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert len(sent) == 2
    assert list(private_tmp.iterdir()) == []


# ======================================================================
# unchanged guarantees
# ======================================================================

def test_the_source_database_is_never_modified(bot, tmp_db):
    import hashlib
    legacy_db(tmp_db)
    con = sqlite3.connect(str(tmp_db))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    digest = lambda: hashlib.sha256(tmp_db.read_bytes()).hexdigest()
    before, tree = digest(), sorted(os.listdir(tmp_db.parent))
    update, msg, sent = make_update()
    run(bot.export_command(update, ctx("db")))
    assert digest() == before
    assert sorted(os.listdir(tmp_db.parent)) == tree
