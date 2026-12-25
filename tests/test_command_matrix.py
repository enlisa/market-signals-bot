"""
Security matrix for every Telegram command (SIMULATED updates, no Telegram).

For each command: who may run it, what happens to a stranger, and that no
reply ever carries a token, API key, admin id or database path.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import db
from tests.test_telegram_security import TOKEN, bot, ctx, make_update, run  # noqa: F401

ADMIN = 4242
STRANGER = 777
KEY = "td-key-123456"


def update(chat_id, user_id=None, chat_type="private"):
    msg = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    return SimpleNamespace(
        message=msg, effective_message=msg,
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id or chat_id),
    ), msg


def texts(msg):
    return [str(c[0][0]) for c in msg.reply_text.call_args_list if c[0]]


@pytest.fixture
def armed(bot, monkeypatch, tmp_db):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({ADMIN}))
    calls = []
    monkeypatch.setattr(bot, "scan_market", lambda: calls.append("crypto") or [])
    monkeypatch.setattr(bot, "scan_forex_market", lambda: calls.append("fx") or [])
    monkeypatch.setattr(bot, "get_forex_data",
                        lambda *a: calls.append("fxdata"))
    monkeypatch.setattr(bot, "forex_session_open", lambda: True)
    bot.calls = calls
    return bot


RESTRICTED = ["scan_command", "scan_forex_command", "test_forex_command",
              "users_command"]


@pytest.mark.parametrize("name", RESTRICTED)
def test_stranger_is_refused_and_nothing_runs(armed, name):
    upd, msg = update(STRANGER)
    run(getattr(armed, name)(upd, ctx()))
    assert texts(msg) == [armed.NOT_AUTHORIZED_TEXT]
    assert armed.calls == []


@pytest.mark.parametrize("name", RESTRICTED)
def test_group_member_is_refused_when_only_a_user_is_admin(armed, name):
    upd, msg = update(-100555, user_id=STRANGER, chat_type="supergroup")
    run(getattr(armed, name)(upd, ctx()))
    assert texts(msg) == [armed.NOT_AUTHORIZED_TEXT]
    assert armed.calls == []


def test_export_refuses_strangers_groups_and_missing_admin(armed, monkeypatch):
    for upd in (update(STRANGER)[0],
                update(-100555, user_id=ADMIN, chat_type="supergroup")[0]):
        assert armed.export_authorized(upd) is False
    assert armed.export_authorized(update(ADMIN)[0]) is True
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset())
    assert armed.export_authorized(update(ADMIN)[0]) is False
    assert armed.users_authorized(update(ADMIN)[0]) is False   # never open


def test_users_stays_closed_even_when_scan_commands_are_open(
        armed, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset())
    upd, msg = update(STRANGER)
    run(armed.users_command(upd, ctx()))
    assert texts(msg) == [armed.NOT_AUTHORIZED_TEXT]


def test_known_limitation_group_id_in_admin_list_authorises_members(
        armed, monkeypatch):
    """
    CHARACTERISATION of a pre-existing behaviour, reported as a finding:
    for /scan, /scanforex and /testforex a GROUP id in ADMIN_CHAT_IDS
    authorises every member of that group (only /export and the
    sender-id rule protect against it). Keep admin ids = personal user ids.
    """
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({-100555}))
    assert armed.is_authorized(
        update(-100555, user_id=STRANGER, chat_type="supergroup")[0])
    assert not armed.export_authorized(
        update(-100555, user_id=STRANGER, chat_type="supergroup")[0])


@pytest.mark.parametrize("name", ["start_command", "status_command",
                                  "performance_command"] + RESTRICTED)
def test_no_reply_ever_leaks_a_secret(armed, monkeypatch, name):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({ADMIN}))
    secrets = [TOKEN, TOKEN.split(":")[1], KEY, str(ADMIN),
               str(db.get_db_path()), "/app/data"]
    for who in (STRANGER, ADMIN):
        upd, msg = update(who)
        run(getattr(armed, name)(upd, ctx()))
        joined = "\n".join(texts(msg))
        for secret in secrets:
            assert secret not in joined, (name, who, secret)


def test_status_reports_key_presence_not_value(armed):
    upd, msg = update(STRANGER)
    run(armed.status_command(upd, ctx()))
    out = "\n".join(texts(msg))
    assert "Configured" in out and KEY not in out
    assert "PAPER ONLY" in out and "Automatic trading: Disabled" in out


def test_forex_commands_say_key_missing_without_calling_the_api(
        armed, monkeypatch):
    monkeypatch.setattr(armed, "TWELVE_DATA_API_KEY", "")
    for name in ("scan_forex_command", "test_forex_command"):
        upd, msg = update(ADMIN)
        run(getattr(armed, name)(upd, ctx()))
        assert texts(msg) == ["Twelve Data API key is missing."]
    assert armed.calls == []


def test_forex_scan_outside_session_does_not_fetch(armed, monkeypatch):
    monkeypatch.setattr(armed, "forex_session_open", lambda: False)
    upd, msg = update(ADMIN)
    run(armed.scan_forex_command(upd, ctx()))
    assert "Monday-Friday" in texts(msg)[0] and armed.calls == []


def test_every_command_has_exactly_one_handler_and_export_is_unwrapped(
        armed, monkeypatch):
    import re, inspect
    src = inspect.getsource(armed.main)
    names = re.findall(r'CommandHandler\(\s*"(\w+)"', src)
    assert sorted(names) == sorted(set(names))
    assert set(names) == {"start", "status", "scan", "scanforex",
                          "testforex", "performance", "users", "export",
                        "v1e1preview"}
    assert 'CommandHandler("export", export_command)' in src
