import asyncio
import hashlib
import io
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import db
import logging_utils
import signal_tracker as st
from helpers import build_legacy_db, sample_signal

ROOT = Path(__file__).resolve().parent.parent
STUBS = ROOT / "tests" / "stubs"

TOKEN = "123456789:AAFakeTokenValueForTestsOnly_abcdefghijk"

COMMANDS = {"start", "status", "scan", "scanforex", "testforex", "users",
            "performance", "performance4h"}


@pytest.fixture
def bot(tmp_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "td-key-123456")
    import main
    monkeypatch.setattr(main, "TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(main, "TWELVE_DATA_API_KEY", "td-key-123456")
    monkeypatch.setattr(config, "MANUAL_SCAN_COOLDOWN_SECONDS", 0)
    main._manual_scan_times.clear()
    return main


def make_update(chat_id=1, user_id=None):
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        message=msg,
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=user_id or chat_id),
    ), msg


def ctx():
    return SimpleNamespace(application=SimpleNamespace(
        bot=SimpleNamespace(send_message=AsyncMock())))


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------
# command compatibility
# ---------------------------------------------------------------

def test_all_six_commands_are_registered(bot, monkeypatch):
    monkeypatch.setattr(bot, "prepare_database", lambda: None)
    from telegram.ext import Application

    bot.main()
    app = Application.last

    assert {h.command for h in app.handlers} == COMMANDS
    assert app.polling is True
    assert {j["name"] for j in app.job_queue.jobs} == {
        "crypto_scan", "forex_scan", "crypto_monitor", "forex_monitor"}
    assert {j["name"]: (j["interval"], j["first"])
            for j in app.job_queue.jobs} == {
        "crypto_scan": (300, 10), "forex_scan": (900, 20),
        "crypto_monitor": (60, 30), "forex_monitor": (900, 450)}
    assert app.error_handlers


def test_missing_token_raises_same_error(bot, monkeypatch):
    monkeypatch.setattr(bot, "TELEGRAM_TOKEN", None)

    with pytest.raises(RuntimeError, match="TELEGRAM_BOT_TOKEN is missing"):
        bot.main()


def test_start_subscribes_and_keeps_existing_subscribers(bot, tmp_db):
    build_legacy_db(tmp_db)
    db.reset_ready_cache()
    update, msg = make_update(chat_id=999)

    run(bot.start_command(update, ctx()))

    assert 999 in db.get_subscribers()
    assert {111, 222} <= set(db.get_subscribers())
    text = msg.reply_text.call_args[0][0]
    assert "/performance" in text and "PAPER ONLY" in text


def test_status_and_performance_work_for_everyone(bot, monkeypatch, tmp_db):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({42}))
    build_legacy_db(tmp_db)
    db.reset_ready_cache()

    update, msg = make_update(chat_id=7)       # NOT an admin
    run(bot.status_command(update, ctx()))
    assert "PAPER ONLY" in msg.reply_text.call_args[0][0]
    assert "administrator only" in msg.reply_text.call_args[0][0]

    update, msg = make_update(chat_id=7)
    run(bot.performance_command(update, ctx()))
    texts = [c[0][0] for c in msg.reply_text.call_args_list]
    assert len(texts) == 3                       # ALL, CRYPTO, FOREX
    assert "PERFORMANCE REPORT · ALL MARKETS" in texts[0]
    assert "PERFORMANCE REPORT · CRYPTO" in texts[1]
    assert "PERFORMANCE REPORT · FOREX" in texts[2]
    assert "not proof of future profitability" in texts[0]
    assert "insufficient data" in texts[0]
    assert all(len(t) < 4096 for t in texts)


# ---------------------------------------------------------------
# authorization
# ---------------------------------------------------------------

@pytest.mark.parametrize("handler", ["scan_command",
                                     "scan_forex_command",
                                     "test_forex_command"])
def test_admin_commands_denied_to_non_admin(bot, monkeypatch, handler):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({42}))
    called = []
    monkeypatch.setattr(bot, "scan_market",
                        lambda: called.append(1) or [])
    monkeypatch.setattr(bot, "scan_forex_market",
                        lambda: called.append(1) or [])
    monkeypatch.setattr(bot, "get_forex_data",
                        lambda *a: called.append(1))
    monkeypatch.setattr(bot, "forex_session_open", lambda: True)

    update, msg = make_update(chat_id=7)
    run(getattr(bot, handler)(update, ctx()))

    msg.reply_text.assert_awaited_once()
    assert "restricted to the administrator" in \
        msg.reply_text.call_args[0][0]
    assert called == []          # nothing was scanned / fetched


def test_admin_commands_allowed_for_admin(bot, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({42}))
    monkeypatch.setattr(bot, "scan_market", lambda: [])

    update, msg = make_update(chat_id=42)
    run(bot.scan_command(update, ctx()))

    texts = [c[0][0] for c in msg.reply_text.call_args_list]
    assert "Scanning Crypto markets..." in texts
    assert "No valid Crypto signals found." in texts


def test_admin_matched_by_user_id_too(bot, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({42}))
    update, _ = make_update(chat_id=-100123, user_id=42)  # group chat

    assert bot.is_authorized(update) is True


def test_commands_stay_open_when_admin_ids_unset(bot, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset())
    monkeypatch.setattr(bot, "scan_market", lambda: [])
    update, msg = make_update(chat_id=5)

    run(bot.scan_command(update, ctx()))

    assert "No valid Crypto signals found." in \
        msg.reply_text.call_args[0][0]


def test_admin_ids_parsing(monkeypatch):
    monkeypatch.setenv("ADMIN_CHAT_IDS", " 12 , -100345;abc,, 7 ")
    assert config._env_id_set("ADMIN_CHAT_IDS") == {12, -100345, 7}
    monkeypatch.delenv("ADMIN_CHAT_IDS")
    assert config._env_id_set("ADMIN_CHAT_IDS") == frozenset()


def test_manual_scan_cooldown(bot, monkeypatch):
    monkeypatch.setattr(config, "MANUAL_SCAN_COOLDOWN_SECONDS", 60)
    bot._manual_scan_times.clear()
    monkeypatch.setattr(bot, "scan_market", lambda: [])

    u1, m1 = make_update(chat_id=1)
    run(bot.scan_command(u1, ctx()))
    u2, m2 = make_update(chat_id=1)
    run(bot.scan_command(u2, ctx()))

    assert "Please wait" in m2.reply_text.call_args[0][0]


# ---------------------------------------------------------------
# publishing: no blocking, dedupe, cooldown, paper-only messages
# ---------------------------------------------------------------

def crypto_sig(candle="2026-12-08T10:00:00+00:00"):
    return sample_signal("BTCUSDT", "LONG", 100.0, 1.0, candle)


def test_publish_registers_broadcasts_and_dedupes(
        bot, monkeypatch, tmp_db):
    db.ensure_ready()
    db.save_subscriber(1)
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(bot, "get_book_ticker", lambda s: {
        "bid": 99.9, "ask": 100.0, "spread": 0.1})
    app = ctx().application

    run(bot.publish_new_signals(app, [crypto_sig()], "CRYPTO"))
    assert app.bot.send_message.await_count == 1
    text = app.bot.send_message.call_args.kwargs["text"]
    assert "CRYPTO PAPER MARKET ENTRY" in text
    assert app.bot.send_message.call_args.kwargs["parse_mode"] == "HTML"
    assert "not a probability of profit" in text
    assert "Est. cost / risk" in text

    # same candle scanned again -> nothing new
    run(bot.publish_new_signals(app, [crypto_sig()], "CRYPTO"))
    # a different candle, same symbol while still open -> nothing new
    run(bot.publish_new_signals(
        app, [crypto_sig("2026-12-08T10:03:00+00:00")], "CRYPTO"))

    assert app.bot.send_message.await_count == 1
    assert len(st.get_open_signals("CRYPTO")) == 1


def test_publish_cost_filter_optional(bot, monkeypatch, tmp_db):
    db.ensure_ready()
    db.save_subscriber(1)
    monkeypatch.setattr(bot, "get_book_ticker", lambda s: {
        "bid": 99.9, "ask": 100.0, "spread": 0.1})
    monkeypatch.setattr(config, "MAX_COST_TO_RISK", 0.05)
    app = ctx().application

    run(bot.publish_new_signals(app, [crypto_sig()], "CRYPTO"))

    assert app.bot.send_message.await_count == 0
    assert st.get_open_signals() == []


def test_publish_event_loop_not_blocked(bot, monkeypatch, tmp_db):
    """The blocking quote request must run in a worker thread."""
    import threading
    db.ensure_ready()
    db.save_subscriber(1)
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    main_thread = threading.get_ident()
    seen = []

    def quote(symbol):
        seen.append(threading.get_ident())
        return {"bid": 99.9, "ask": 100.0, "spread": 0.1}

    monkeypatch.setattr(bot, "get_book_ticker", quote)
    app = ctx().application
    run(bot.publish_new_signals(app, [crypto_sig()], "CRYPTO"))

    assert seen and seen[0] != main_thread


def test_forex_publish_uses_reference_entry(bot, monkeypatch, tmp_db):
    db.ensure_ready()
    db.save_subscriber(1)
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "FOREX", 0)
    sig = sample_signal("EUR/USD", "SHORT", 1.1, 0.001,
                        "2026-12-08T10:00:00+00:00")
    sig["entry_candle_open_time"] = "2026-12-08T10:00:00+00:00"
    sig["entry_time"] = "2026-12-08T10:01:00+00:00"
    app = ctx().application

    run(bot.publish_new_signals(app, [sig], "FOREX"))

    text = app.bot.send_message.call_args.kwargs["text"]
    assert "FOREX PAPER REFERENCE ENTRY" in text
    assert "Spread and slippage are not included" in text
    row = st.get_open_signals("FOREX")[0]
    assert row["entry_mode"] == "PAPER_REFERENCE"


# ---------------------------------------------------------------
# broadcast robustness
# ---------------------------------------------------------------

def test_broadcast_marks_blocked_chat_and_continues(
        bot, monkeypatch, tmp_db):
    from telegram.error import Forbidden
    db.ensure_ready()
    for c in (1, 2, 3):
        db.save_subscriber(c)
    monkeypatch.setattr(bot, "BROADCAST_DELAY_SECONDS", 0)

    async def send(chat_id, text, **kwargs):
        if chat_id == 2:
            raise Forbidden("bot was blocked by the user")

    app = SimpleNamespace(bot=SimpleNamespace(
        send_message=AsyncMock(side_effect=send)))

    run(bot.broadcast(app, "hello"))

    assert app.bot.send_message.await_count == 3
    assert sorted(db.get_subscribers()) == [1, 3]
    assert 2 in db.get_subscribers(include_blocked=True)


def test_broadcast_retries_once_after_flood_control(
        bot, monkeypatch, tmp_db):
    from telegram.error import RetryAfter
    db.ensure_ready()
    db.save_subscriber(1)
    monkeypatch.setattr(bot, "BROADCAST_DELAY_SECONDS", 0)
    slept = []
    real_sleep = asyncio.sleep

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    attempts = []

    async def send(chat_id, text, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise RetryAfter(3)

    app = SimpleNamespace(bot=SimpleNamespace(
        send_message=AsyncMock(side_effect=send)))
    run(bot.broadcast(app, "hello"))

    assert len(attempts) == 2
    assert slept[0] == 4


# ---------------------------------------------------------------
# monitoring
# ---------------------------------------------------------------

def test_monitor_closes_signal_and_flags_late_alert(
        bot, monkeypatch, tmp_db):
    import pandas as pd
    db.ensure_ready()
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    start = now - pd.Timedelta(minutes=120)

    sig = crypto_sig(start.isoformat())
    sig["time"] = start.isoformat()
    sid, _ = st.register_signal_ex(
        sig, "CRYPTO", execution_price=100.0,
        entry_time=start.isoformat(), entry_mode="MARKET")

    rows = []
    for i in range(1, 100):
        t = start + pd.Timedelta(minutes=i)
        high, low = (100.4, 99.6)
        if i == 40:
            high = 102.5            # TP1 long ago
        if i == 60:
            low = 98.5              # stop long ago
        rows.append({"open_time": t, "open": 100, "high": high,
                     "low": low, "close": 100, "volume": 1})
    df = pd.DataFrame(rows)

    monkeypatch.setattr(bot, "get_market_data", lambda **k: df)
    events = bot.monitor_crypto_sync()

    assert [e["type"] for e in events] == ["TP1", "STOP_LOSS"]
    assert all(e.get("late") for e in events)
    text = bot.format_event(events[-1])
    assert "DELAYED ALERT" in text
    # TP1 then stop = 0.00R under the scale-out model -> BREAK EVEN, not LOSS
    assert "BREAK EVEN" in text and "+0.00R" in text
    assert "LOSS" not in text
    assert st.get_open_signals() == []


def test_monitor_times_out_stale_active_signal(bot, monkeypatch, tmp_db):
    import pandas as pd
    db.ensure_ready()
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    start = now - pd.Timedelta(hours=13)
    sig = crypto_sig(start.isoformat())
    sig["time"] = start.isoformat()
    sid, _ = st.register_signal_ex(
        sig, "CRYPTO", execution_price=100.0,
        entry_time=start.isoformat(), entry_mode="MARKET")

    rows = [{"open_time": now - pd.Timedelta(minutes=i), "open": 100,
             "high": 100.2, "low": 99.8, "close": 100.1, "volume": 1}
            for i in range(1, 30)]
    monkeypatch.setattr(bot, "get_market_data",
                        lambda **k: pd.DataFrame(rows))

    events = bot.monitor_crypto_sync()

    assert [e["type"] for e in events] == ["TIMEOUT"]
    assert "MAXIMUM HOLDING TIME" in bot.format_event(events[0])


# ---------------------------------------------------------------
# startup behaviour on a database copy
# ---------------------------------------------------------------

def test_prepare_database_stops_on_schema_mismatch(
        bot, tmp_db, caplog):
    build_legacy_db(tmp_db)
    import sqlite3
    con = sqlite3.connect(str(tmp_db))
    con.execute("DROP TABLE subscribers")
    con.execute("CREATE TABLE subscribers (surprise INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    before = hashlib.sha256(tmp_db.read_bytes()).hexdigest()
    db.reset_ready_cache()

    with pytest.raises(SystemExit) as exc:
        bot.prepare_database()

    assert exc.value.code == 1
    assert "created_at" in caplog.text
    assert hashlib.sha256(tmp_db.read_bytes()).hexdigest() == before


def run_main(env_extra, tmp_path):
    env = {k: v for k, v in os.environ.items()
           if k not in ("TELEGRAM_BOT_TOKEN", "TWELVE_DATA_API_KEY",
                        "DATABASE_PATH", "ADMIN_CHAT_IDS")}
    env.update(env_extra)
    env["PYTHONPATH"] = str(STUBS)       # stub only when telegram missing
    return subprocess.run(
        [sys.executable, "main.py"], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(
    "telegram" in sys.modules and
    not str(getattr(sys.modules["telegram"], "__file__", "")).startswith(
        str(STUBS)),
    reason="real python-telegram-bot installed; stub subprocess n/a")
def test_startup_command_python_main_py(tmp_path):
    """`python main.py` with the existing Railway variable names."""
    db_path = tmp_path / "vol" / "signals.db"
    build_legacy_db(db_path, with_open=True)

    # 1) missing token -> same RuntimeError as before
    r = run_main({"DATABASE_PATH": str(db_path)}, tmp_path)
    assert r.returncode == 1
    assert "TELEGRAM_BOT_TOKEN is missing" in r.stderr

    # 2) full start on a legacy DB copy: backup, migrate, poll, no leak
    r = run_main({"TELEGRAM_BOT_TOKEN": TOKEN,
                  "TWELVE_DATA_API_KEY": "td-key-123456",
                  "DATABASE_PATH": str(db_path),
                  "ADMIN_CHAT_IDS": "42"}, tmp_path)
    out = r.stdout + r.stderr

    assert r.returncode == 0, out
    assert "STUB run_polling called" in out
    assert "Database migrated to v5" in out
    assert "Backup verified" in out
    assert "Administrator commands restricted to 1 id(s)" in out
    assert TOKEN not in out and "td-key-123456" not in out
    assert list((db_path.parent / "backups").glob("*.db"))

    import sqlite3
    con = sqlite3.connect(str(db_path))
    assert con.execute(
        "SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 4
    assert con.execute(
        "SELECT COUNT(*) FROM subscribers").fetchone()[0] == 2
    con.close()

    # 3) second start: no new backup, no migration
    before = len(list((db_path.parent / "backups").glob("*.db")))
    r = run_main({"TELEGRAM_BOT_TOKEN": TOKEN,
                  "DATABASE_PATH": str(db_path)}, tmp_path)
    assert r.returncode == 0
    assert len(list((db_path.parent / "backups").glob("*.db"))) == before
    assert "ADMIN_CHAT_IDS is not set" in r.stderr + r.stdout


@pytest.mark.skipif(
    "telegram" in sys.modules and
    not str(getattr(sys.modules["telegram"], "__file__", "")).startswith(
        str(STUBS)),
    reason="real python-telegram-bot installed; stub subprocess n/a")
def test_startup_refuses_mismatched_database(tmp_path):
    db_path = tmp_path / "vol" / "signals.db"
    build_legacy_db(db_path)
    import sqlite3
    con = sqlite3.connect(str(db_path))
    con.execute("DROP TABLE subscribers")
    con.execute("CREATE TABLE subscribers (surprise INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    r = run_main({"TELEGRAM_BOT_TOKEN": TOKEN,
                  "DATABASE_PATH": str(db_path)}, tmp_path)

    assert r.returncode == 1
    assert "DATABASE MIGRATION STOPPED" in r.stderr + r.stdout
    assert "created_at" in r.stderr + r.stdout
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert "STUB run_polling called" not in r.stdout


# ---------------------------------------------------------------
# secrets in logs
# ---------------------------------------------------------------

def capture_logs():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging_utils.RedactingFormatter("%(message)s"))
    logger = logging.getLogger("secret_test")
    logger.handlers = [handler]
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return logger, stream


def test_telegram_token_url_is_redacted():
    logger, stream = capture_logs()
    logger.info("HTTP Request: POST https://api.telegram.org/bot%s/"
                "getUpdates \"HTTP/1.1 200 OK\"", TOKEN)

    out = stream.getvalue()
    assert TOKEN not in out and "AAFakeToken" not in out
    assert "api.telegram.org/bot***REDACTED***/getUpdates" in out


def test_env_secrets_redacted_everywhere_including_tracebacks(
        monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "td-super-secret-9999")
    logger, stream = capture_logs()

    try:
        raise RuntimeError("failed with key td-super-secret-9999 "
                           f"token {TOKEN}")
    except RuntimeError:
        logger.exception("boom apikey td-super-secret-9999")

    out = stream.getvalue()
    assert "td-super-secret-9999" not in out
    assert TOKEN not in out
    assert "***REDACTED***" in out


def test_auth_header_pattern_redacted():
    assert "abc123" not in logging_utils.redact(
        "Authorization: apikey abc123")
    assert "abc123" not in logging_utils.redact("api_key=abc123")


def test_configure_logging_silences_httpx_and_redacts(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    handler = logging_utils.configure_logging(logging.INFO)

    for name in ("httpx", "httpcore", "telegram", "urllib3"):
        assert logging.getLogger(name).level == logging.WARNING

    assert isinstance(handler.formatter, logging_utils.RedactingFormatter)

    # an INFO line from httpx would not be emitted at all
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    # root has exactly one handler: nothing bypasses the redactor
    assert len(logging.getLogger().handlers) == 1


# ---------------------------------------------------------------
# paper-trading-only guarantees
# ---------------------------------------------------------------

def project_sources():
    return [p for p in ROOT.glob("*.py")]


def test_paper_only_flags():
    assert config.PAPER_TRADING is True
    assert config.AUTOMATIC_TRADING is False


def test_no_order_execution_or_broker_code():
    forbidden = [
        r"api/v3/order", r"/fapi/", r"create_order", r"new_order",
        r"place_order", r"submit_order", r"X-MBX-APIKEY", r"hmac",
        r"ccxt", r"binance\.client", r"requests\.post", r"\.post\(",
        r"plus500", r"bybit", r"api_secret", r"BINANCE_API_KEY",
    ]
    offenders = []

    for path in project_sources():
        text = path.read_text()
        for pattern in forbidden:
            if re.search(pattern, text, re.IGNORECASE):
                offenders.append((path.name, pattern))

    assert offenders == []


def test_only_public_get_endpoints_are_used():
    import market_data
    assert market_data.KLINES_PATH == "/api/v3/klines"
    assert market_data.BOOK_TICKER_PATH == "/api/v3/ticker/bookTicker"
    text = (ROOT / "http_client.py").read_text()
    assert "requests.get(" in text


def test_environment_variable_names_are_backward_compatible():
    names = set()
    for path in project_sources():
        names |= set(re.findall(
            r"""(?:getenv|environ\.get)\(\s*["']([A-Z_0-9]+)["']""",
            path.read_text()))
        names |= set(re.findall(
            r"""_env_(?:str|int|float|bool|id_set)\(\s*["']([A-Z_0-9]+)["']""",
            path.read_text()))

    existing = {"TELEGRAM_BOT_TOKEN", "TWELVE_DATA_API_KEY",
                "DATABASE_PATH"}
    optional_new = {
        "ADMIN_CHAT_IDS", "DB_AUTO_MIGRATE", "COOLDOWN_MINUTES_CRYPTO",
        "COOLDOWN_MINUTES_FOREX", "MAX_HOLD_MINUTES_CRYPTO",
        "MAX_HOLD_MINUTES_FOREX", "CRYPTO_FEE_RATE", "MAX_COST_TO_RISK",
        "BINANCE_PRIMARY_URL", "BINANCE_FALLBACK_URL",
        "TWELVE_DATA_MAX_PER_MINUTE", "HTTP_MAX_ATTEMPTS",
        "HTTP_BASE_DELAY", "HTTP_MAX_DELAY",
        "MANUAL_SCAN_COOLDOWN_SECONDS", "BACKTEST_DAYS",
        "MANUAL_SCAN_COOLDOWN_SECONDS", "BACKTEST_DAYS",
        "ENTRY_MODEL", "ENTRY_VALIDITY_MINUTES_CRYPTO",
        "ENTRY_VALIDITY_MINUTES_FOREX",
        # selective filters and score model (all optional, safe defaults)
        "SCORE_MODEL", "SELECTIVE_FILTERS", "MAX_EXTENSION_ATR",
        "MIN_TREND_SEPARATION_ATR", "MIN_VOLUME_RATIO_CRYPTO",
        "REVERSAL_LOCKOUT_MINUTES", "REPEAT_LEVEL_MINUTES",
        "REPEAT_LEVEL_RISK_MULTIPLE",
        # separate 4H PAPER strategy (disabled unless FOURH_ENABLED)
        "FOURH_ENABLED", "FOURH_CANDLE_LIMIT", "FOURH_MAX_HOLD_CANDLES",
        "FOURH_COOLDOWN_CANDLES", "FOURH_MAX_OPEN_PER_MARKET",
        "FOURH_CRYPTO_FEE_RATE", "FOURH_CRYPTO_SLIPPAGE_RATE",
        "FOURH_FOREX_SPREAD_PIPS", "FOURH_FOREX_SLIPPAGE_PIPS",
    }

    assert existing <= names
    assert names - existing <= optional_new, names - existing - optional_new
