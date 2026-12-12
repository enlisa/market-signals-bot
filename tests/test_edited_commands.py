"""
Edited commands (update.message is None) must be ignored by every handler
wrapped in track_activity instead of raising inside the handler.

SIMULATED: fake update objects. Whether the installed python-telegram-bot
really delivers edited commands to CommandHandler could not be checked here
(the library cannot be installed in this environment).
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import db

COMMANDS = ["start_command", "status_command", "scan_command",
            "scan_forex_command", "test_forex_command",
            "performance_command", "users_command"]


@pytest.fixture
def bot(monkeypatch, tmp_db):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    return main


def edited_update():
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        message=None, edited_message=msg, effective_message=msg,
        effective_chat=SimpleNamespace(id=5, type="private"),
        effective_user=SimpleNamespace(id=5)), msg


@pytest.mark.parametrize("name", COMMANDS)
def test_edited_command_is_ignored_without_error_or_db_write(
        bot, monkeypatch, name):
    recorded = []
    monkeypatch.setattr(db, "record_user_activity",
                        lambda user_id: recorded.append(user_id))
    handler = bot.track_activity(getattr(bot, name))
    update, msg = edited_update()
    asyncio.run(handler(update, SimpleNamespace(args=[])))   # no raise
    assert recorded == []
    msg.reply_text.assert_not_called()


@pytest.mark.parametrize("name", COMMANDS)
def test_a_normal_command_still_reaches_its_handler(
        bot, monkeypatch, name):
    called = []

    async def fake(update, context):
        called.append(name)

    monkeypatch.setattr(db, "record_user_activity", lambda user_id: None)
    handler = bot.track_activity(fake)
    update = SimpleNamespace(
        message=SimpleNamespace(reply_text=AsyncMock()),
        effective_chat=SimpleNamespace(id=5, type="private"),
        effective_user=SimpleNamespace(id=5))
    asyncio.run(handler(update, SimpleNamespace(args=[])))
    assert called == [name]
