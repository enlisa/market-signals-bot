"""/users: admin-only aggregate user statistics."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import db

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def bot(monkeypatch, tmp_db):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    db.ensure_ready()
    return main


def update(chat_id, user_id=None, chat_type="private"):
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        message=msg,
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id or chat_id),
    ), msg


def run(coro):
    return asyncio.run(coro)


def add_user(chat_id, days_ago, blocked=False):
    stamp = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
    con = db.connect()
    con.execute("INSERT OR REPLACE INTO subscribers (chat_id, created_at, "
                "blocked_at) VALUES (?, ?, ?)",
                (chat_id, stamp, stamp if blocked else None))
    con.close()


def seen(user_id, days_ago):
    db.record_user_activity(user_id, now=NOW - timedelta(days=days_ago))


# ---------------- authorization ----------------

def test_admin_gets_statistics(bot, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", {42})
    add_user(42, 1)
    u, msg = update(42)

    run(bot.users_command(u, SimpleNamespace()))

    text = msg.reply_text.call_args[0][0]
    assert "USER STATISTICS" in text
    assert "Unique users who started the bot: 1" in text


def test_non_admin_is_refused_and_sees_no_numbers(bot, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", {42})
    add_user(7, 1)
    u, msg = update(7)

    run(bot.users_command(u, SimpleNamespace()))

    text = msg.reply_text.call_args[0][0]
    assert text == bot.NOT_AUTHORIZED_TEXT and "USER" not in text


def test_denied_when_no_admin_is_configured(bot, monkeypatch):
    """Unlike /scan, /users is never open to everybody."""
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", set())
    u, msg = update(7)

    run(bot.users_command(u, SimpleNamespace()))

    assert msg.reply_text.call_args[0][0] == bot.NOT_AUTHORIZED_TEXT


def test_command_is_registered(bot, monkeypatch):
    monkeypatch.setattr(bot, "prepare_database", lambda: None)
    from telegram.ext import Application

    bot.main()

    assert "users" in {h.command for h in Application.last.handlers}


# ---------------- counting ----------------

def test_unique_users_not_messages(bot):
    add_user(1, 5)
    for _ in range(5):                       # repeated /start, same user
        db.save_subscriber(1)
        seen(1, 0)
    add_user(2, 5)

    stats = db.get_user_stats(now=NOW)

    assert stats["total"] == 2


def test_group_and_channel_chats_are_not_users(bot):
    add_user(1, 1)
    add_user(-100123, 1)                     # supergroup / channel
    add_user(-555, 1)                        # group
    seen(-555, 0)                            # never recorded

    stats = db.get_user_stats(now=NOW)

    assert stats["total"] == 1 and stats["new_7d"] == 1
    assert stats["subscribed"] == 1


def test_group_chat_activity_is_not_recorded(bot):
    u, _ = update(-777, user_id=5, chat_type="supergroup")

    async def handler(update, context):
        return None

    run(bot.track_activity(handler)(u, SimpleNamespace()))

    assert db.get_user_stats(now=NOW)["tracking_since"] is None


def test_private_chat_activity_is_recorded_and_command_still_runs(bot):
    u, _ = update(5)
    called = []

    async def handler(update, context):
        called.append(1)

    run(bot.track_activity(handler)(u, SimpleNamespace()))

    assert called == [1]
    assert db.get_user_stats()["tracking_since"] is not None


def test_activity_failure_never_blocks_the_command(bot, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(db, "record_user_activity", boom)
    u, _ = update(5)
    called = []

    async def handler(update, context):
        called.append(1)

    run(bot.track_activity(handler)(u, SimpleNamespace()))

    assert called == [1]


# ---------------- date ranges ----------------

def test_new_users_last_7_days_boundaries(bot):
    add_user(1, 0)          # today
    add_user(2, 6.9)
    add_user(3, 7)          # exactly 7 days: counted (>= cutoff)
    add_user(4, 7.01)       # just outside
    add_user(5, 40)

    stats = db.get_user_stats(now=NOW)

    assert stats["total"] == 5 and stats["new_7d"] == 3


def test_active_users_last_30_days_boundaries(bot):
    for uid in (1, 2, 3, 4, 5):
        add_user(uid, 100)
    seen(1, 0)
    seen(2, 29.9)
    seen(3, 30)              # exactly 30 days: counted
    seen(4, 30.01)           # outside
    # user 5 never active

    stats = db.get_user_stats(now=NOW)

    assert stats["active_30d"] == 3


def test_active_counts_each_user_once_and_only_started_users(bot):
    add_user(1, 100)
    for d in (0, 1, 2):
        seen(1, d)
    seen(99, 0)              # used a command but never sent /start

    stats = db.get_user_stats(now=NOW)

    assert stats["active_30d"] == 1 and stats["total"] == 1


def test_subscribed_excludes_blocked_users(bot):
    add_user(1, 1)
    add_user(2, 1, blocked=True)

    stats = db.get_user_stats(now=NOW)

    assert stats["total"] == 2 and stats["subscribed"] == 1


def test_start_again_resubscribes_blocked_user(bot):
    add_user(1, 1, blocked=True)
    db.save_subscriber(1)

    assert db.get_user_stats(now=NOW)["subscribed"] == 1


def test_unparseable_created_at_is_in_total_but_not_new(bot):
    con = db.connect()
    con.execute("INSERT INTO subscribers (chat_id, created_at) "
                "VALUES (9, 'not a date')")
    con.close()

    stats = db.get_user_stats(now=NOW)

    assert stats["total"] == 1 and stats["new_7d"] == 0


# ---------------- privacy and safety ----------------

def test_report_contains_no_ids_or_personal_data(bot, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", {424242})
    add_user(424242, 1)
    add_user(987654321, 2)
    seen(987654321, 0)
    u, msg = update(424242)

    run(bot.users_command(u, SimpleNamespace()))

    text = msg.reply_text.call_args[0][0]
    assert "424242" not in text and "987654321" not in text
    assert "@" not in text
    assert set(db.get_user_stats()) == {
        "total", "new_7d", "active_30d", "subscribed", "tracking_since"}


def test_report_explains_tracking_limits(bot, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", {1})
    add_user(1, 1)
    u, msg = update(1)

    run(bot.users_command(u, SimpleNamespace()))
    assert "no activity data yet" in msg.reply_text.call_args[0][0]

    seen(1, 0)
    run(bot.users_command(u, SimpleNamespace()))
    assert "tracking since" in msg.reply_text.call_args[0][0]


def test_empty_database(bot):
    assert db.get_user_stats(now=NOW) == {
        "total": 0, "new_7d": 0, "active_30d": 0, "subscribed": 0,
        "tracking_since": None}


def test_existing_data_untouched_and_no_migration(bot):
    add_user(1, 3)
    before = db.migration_status()["version"]
    seen(1, 0)
    db.get_user_stats()

    assert db.migration_status()["version"] == before == db.LATEST_VERSION
    assert db.get_subscribers() == [1]
    con = db.connect()
    try:
        assert con.execute("SELECT COUNT(*) FROM subscribers"
                           ).fetchone()[0] == 1
    finally:
        con.close()


def test_stats_work_before_activity_table_exists(bot):
    add_user(1, 1)
    con = db.connect()
    con.execute("DROP TABLE IF EXISTS user_activity")
    con.close()

    assert db.get_user_stats(now=NOW)["active_30d"] == 0
