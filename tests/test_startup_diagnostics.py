"""Startup diagnostics: public bot id and database path, never secrets.

SIMULATED test: the Telegram Application is the repository's stub (or the
installed library with polling replaced). No Telegram or Railway connection
is made.
"""
import logging

import pytest

SECRET_PART = "AAFakeSecretPartThatMustNeverBeLogged_0123456789"
TOKEN = f"123456789:{SECRET_PART}"
KEY = "twelve-data-key-that-must-never-appear-0123456789"


@pytest.fixture
def bot(monkeypatch, tmp_db):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    import main
    monkeypatch.setattr(main, "TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(main, "TWELVE_DATA_API_KEY", KEY)
    monkeypatch.setattr(main, "prepare_database", lambda: None)
    return main


@pytest.fixture(autouse=True)
def restore_logging():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in handlers:
        root.addHandler(h)
    root.setLevel(level)


@pytest.mark.parametrize("token,expected", [
    ("123456789:AAsecret", "123456789"),
    ("  987654321:xyz ", "987654321"),
    ("12345:abc", "12345"),
    ("", None), (None, None), ("no-colon-at-all", None),
    ("abc:def", None), ("1234:short", None),
    ("1234567890123456:too-long-id", None),
])
def test_public_bot_id_only_returns_the_numeric_part(bot, token, expected):
    assert bot.public_bot_id(token) == expected


def test_public_bot_id_never_returns_any_secret_part(bot):
    value = bot.public_bot_id(TOKEN)
    assert value == "123456789"
    assert SECRET_PART not in str(value) and ":" not in str(value)


def test_startup_logs_bot_id_and_database_path(bot, tmp_db, capsys):
    bot.main()
    err = capsys.readouterr().err
    line = [l for l in err.splitlines() if "Startup diagnostics" in l]
    assert len(line) == 1
    assert "telegram_bot_id=123456789" in line[0]
    assert f"database_path={tmp_db}" in line[0]
    assert "database_path_absolute=True" in line[0]
    assert "forex_api_key_configured=True" in line[0]


def test_startup_never_logs_the_token_or_any_key(bot, capsys):
    bot.main()
    out = capsys.readouterr()
    text = out.err + out.out
    assert SECRET_PART not in text
    assert TOKEN not in text
    assert KEY not in text
    assert "AAFakeSecret" not in text


def test_a_malformed_token_logs_unavailable_not_the_token(
        bot, monkeypatch, capsys):
    monkeypatch.setattr(bot, "TELEGRAM_TOKEN", "x-not-a-real-token-value")
    bot.main()
    err = capsys.readouterr().err
    assert "telegram_bot_id=unavailable" in err
    assert "x-not-a-real-token-value" not in err


def test_different_tokens_give_different_ids_so_deployments_can_be_told_apart(
        bot, monkeypatch, capsys):
    monkeypatch.setattr(bot, "TELEGRAM_TOKEN", "555555555:OtherSecret_zzzzzzzzzz")
    bot.main()
    err = capsys.readouterr().err
    assert "telegram_bot_id=555555555" in err
    assert "OtherSecret" not in err
    assert "telegram_bot_id=123456789" not in err


def test_startup_commands_and_jobs_are_unchanged(bot):
    from telegram.ext import Application
    bot.main()
    app = Application.last
    assert {h.command for h in app.handlers} == {
        "start", "status", "scan", "scanforex", "testforex",
        "performance", "users", "export"}
    assert {j["name"] for j in app.job_queue.jobs} == {
        "crypto_scan", "forex_scan", "crypto_monitor", "forex_monitor"}


@pytest.mark.parametrize("enabled", [True, False])
def test_startup_logs_whether_the_shadow_ledger_is_enabled(
        bot, monkeypatch, capsys, enabled):
    import config
    monkeypatch.setattr(config, "SHADOW_ENABLED", enabled)
    bot.main()
    line = [l for l in capsys.readouterr().err.splitlines()
            if "Startup diagnostics" in l]
    assert len(line) == 1
    assert f"shadow_enabled={enabled}" in line[0]


def test_shadow_flag_in_the_log_follows_the_environment_default(
        bot, monkeypatch, capsys):
    """Missing variable -> the real default (off) is what gets logged."""
    import importlib.util
    from pathlib import Path
    import config

    monkeypatch.delenv("SHADOW_ENABLED", raising=False)
    spec = importlib.util.spec_from_file_location(
        "config_fresh_for_log",
        Path(config.__file__))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setattr(config, "SHADOW_ENABLED", fresh.SHADOW_ENABLED)
    bot.main()
    assert "shadow_enabled=False" in capsys.readouterr().err


# ---------------------------------------------------------------------
# admin id COUNTS in the startup line (never the values)
# ---------------------------------------------------------------------

def startup_line(capsys):
    line = [l for l in capsys.readouterr().err.splitlines()
            if "Startup diagnostics" in l]
    assert len(line) == 1
    return line[0]


@pytest.mark.parametrize("ids,users,groups", [
    (frozenset(), 0, 0),
    (frozenset({123456789}), 1, 0),
    (frozenset({123456789, 987654321}), 2, 0),
    (frozenset({-1001234567890}), 0, 1),
    (frozenset({123456789, -1001234567890, -555}), 1, 2),
])
def test_startup_logs_only_counts_of_admin_user_and_group_ids(
        bot, monkeypatch, capsys, ids, users, groups):
    import config
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", ids)
    bot.main()
    line = startup_line(capsys)
    assert f"admin_user_ids={users} " in line
    assert f"admin_group_ids={groups} " in line
    assert f"admin_ids_configured={bool(ids)}" in line


def test_startup_never_logs_an_admin_id_value(bot, monkeypatch, capsys):
    import config
    values = {246813579, 975318642, -1007654321098}
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset(values))
    bot.main()
    out = capsys.readouterr()
    for value in values:
        assert str(value) not in out.err + out.out
        assert str(abs(value)) not in out.err + out.out


def test_the_existing_admin_user_keeps_access(bot, monkeypatch):
    import config
    from types import SimpleNamespace
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({123456789}))
    admin = SimpleNamespace(
        effective_user=SimpleNamespace(id=123456789),
        effective_chat=SimpleNamespace(id=123456789, type="private"))
    other = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1, type="private"))
    assert bot.is_authorized(admin) and bot.users_authorized(admin)
    assert bot.export_authorized(admin)
    assert not bot.is_authorized(other)
    assert bot.admin_id_counts() == (1, 0)


def test_counts_helper_returns_no_values(bot, monkeypatch):
    import config
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({42, -7}))
    result = bot.admin_id_counts()
    assert result == (1, 1)
    assert all(isinstance(x, int) for x in result)
