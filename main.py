"""
MarketScope Telegram bot: Crypto and Forex PAPER signals.

PAPER TRADING ONLY. This program never places orders and never connects
to a broker account.

Start command (unchanged): python main.py
"""

import os
import sys
import asyncio
import functools
import io
import json
import logging
import tempfile
import threading
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from telegram import Update
from telegram.error import Forbidden, RetryAfter
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

import config
import db
import export_service
from logging_utils import configure_logging

from signal_engine import scan_market
from forex_signal_engine import scan_forex_market
from signal_engine_15m import scan_market_15m, scan_forex_market_15m
from publish_15m import register_m15_signal
import outbox_15m
import preview_v2
import signal_tracker as _tracker
from notifications_15m import format_m15_signal, format_m15_delivery
import signal_card

from market_data import get_market_data, get_book_ticker
from forex_data import get_forex_data

from signal_tracker import (
    DB_PATH,
    SignalRejected,
    parse_time,
    can_register,
    register_signal_ex,
    get_open_signals,
    update_signal,
    timeout_stale_signal,
    expire_overdue,
    get_performance,
    get_dashboard,
)


# =========================================================
# CONFIGURATION (environment variable names unchanged)
# =========================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY")

CRYPTO_SCAN_INTERVAL = 300
FOREX_SCAN_INTERVAL = 900

# 15M-only strategy: checked every minute, but a symbol is analysed once
# per closed 15m candle (see signal_engine_15m).
M15_SCAN_INTERVAL = 60
# In M15_ONLY mode Forex entries expire 15 minutes after the candle close,
# so Forex positions are monitored as often as Crypto ones. LEGACY keeps
# FOREX_MONITOR_INTERVAL unchanged.
M15_FOREX_MONITOR_INTERVAL = 60

# M15_ONLY: how often unfinished Telegram outbox rows are looked at.
M15_OUTBOX_INTERVAL = 30

CRYPTO_MONITOR_INTERVAL = 60
FOREX_MONITOR_INTERVAL = 900

CRYPTO_SYMBOLS = list(config.CRYPTO_SYMBOLS)
FOREX_SYMBOLS = list(config.FOREX_SYMBOLS)

LOCAL_TIMEZONE = ZoneInfo("Europe/Zurich")

FOREX_SESSION_START = 7
FOREX_SESSION_END = 20

BROADCAST_DELAY_SECONDS = 0.05

logger = logging.getLogger("MarketScope")


# =========================================================
# SUBSCRIBERS (stored in the same SQLite database)
# =========================================================

def initialize_subscribers():
    db.ensure_ready()


def save_subscriber(chat_id):
    db.save_subscriber(chat_id)


def get_subscribers():
    return db.get_subscribers()


# =========================================================
# AUTHORIZATION AND MANUAL-SCAN THROTTLE
# =========================================================

def admin_ids():
    return config.ADMIN_CHAT_IDS


def is_authorized(update):
    """
    /scan, /scanforex and /testforex are administrator commands.
    If ADMIN_CHAT_IDS is not set the commands stay open (previous
    behaviour) and a warning is logged at startup.
    """
    allowed = admin_ids()

    if not allowed:
        return True

    ids = set()

    if update.effective_chat is not None:
        ids.add(update.effective_chat.id)

    if update.effective_user is not None:
        ids.add(update.effective_user.id)

    return bool(ids & allowed)


def admin_id_counts():
    """
    (user ids, group ids) configured in ADMIN_CHAT_IDS, as COUNTS only.
    A Telegram user id is positive and a group/channel id negative; a group
    id never authorises anyone (only the sender's user id does), so
    admin_group_ids > 0 flags a configuration worth correcting. The id
    values themselves are never returned or logged.
    """
    ids = admin_ids() or ()
    users = sum(1 for i in ids if i > 0)
    groups = sum(1 for i in ids if i < 0)
    return users, groups


def users_authorized(update):
    """
    /users shows user statistics, so unlike the scan commands it is never
    open: ADMIN_CHAT_IDS must be set and match.
    """
    return bool(admin_ids()) and is_authorized(update)


def export_authorized(update):
    """
    /export sends historical data, so it is the strictest command: an
    administrator must be configured, the SENDER's own user id must be in
    ADMIN_CHAT_IDS (a group id in that list does not authorise its
    members) and the command must come from a private chat.
    """
    allowed = admin_ids()
    user = update.effective_user
    chat = update.effective_chat

    return bool(
        allowed
        and user is not None
        and user.id in allowed
        and chat is not None
        and getattr(chat, "type", None) == "private"
    )


def track_activity(handler):
    """Record that a private-chat user used a command, then run it."""
    @functools.wraps(handler)
    async def wrapper(update, context):
        # An edited command arrives with no `update.message`; every wrapped
        # handler answers through it, so such an update is ignored here
        # instead of raising AttributeError inside the handler.
        if getattr(update, "message", None) is None:
            return None

        try:
            chat = update.effective_chat
            user = update.effective_user

            if (
                chat is not None
                and user is not None
                and getattr(chat, "type", "private") == "private"
                and chat.id > 0
            ):
                await asyncio.to_thread(db.record_user_activity, user.id)

        except Exception:
            logger.exception("Could not record user activity")

        return await handler(update, context)

    return wrapper


_manual_scan_times = {}
_manual_scan_lock = threading.Lock()


def manual_scan_wait(market):
    """Seconds the caller must still wait (0 = allowed now)."""
    cooldown = config.MANUAL_SCAN_COOLDOWN_SECONDS

    if cooldown <= 0:
        return 0

    with _manual_scan_lock:
        now = time.monotonic()
        last = _manual_scan_times.get(market)

        if last is not None and now - last < cooldown:
            return int(cooldown - (now - last)) + 1

        _manual_scan_times[market] = now

    return 0


# =========================================================
# SESSION CONTROL
# =========================================================

def forex_session_open():
    now = datetime.now(LOCAL_TIMEZONE)

    return (
        now.weekday() < 5
        and FOREX_SESSION_START <= now.hour < FOREX_SESSION_END
    )


# =========================================================
# CRYPTO PAPER MARKET QUOTE
# =========================================================

def get_crypto_execution_quote(symbol):
    """
    Crypto paper entry: LONG uses ask, SHORT uses bid. Uses the same
    retry/fallback logic as the candle data.
    """
    quote = get_book_ticker(symbol)
    quote["time"] = datetime.now(timezone.utc)

    return quote


def _levels(direction, entry, risk_distance):
    multiples = config.TP_MULTIPLES

    if direction == "LONG":
        return (
            entry - risk_distance,
            *(entry + m * risk_distance for m in multiples),
        )

    return (
        entry + risk_distance,
        *(entry - m * risk_distance for m in multiples),
    )


def estimate_cost_to_risk(spread, entry, risk_distance):
    """(spread + estimated round-trip fees) / risk. An estimate only."""
    if risk_distance <= 0:
        return None

    fees = 2.0 * config.CRYPTO_FEE_RATE * entry

    return ((spread or 0.0) + fees) / risk_distance


def prepare_crypto_market_entry(signal):
    quote = get_crypto_execution_quote(signal["symbol"])

    direction = str(signal["direction"]).upper()

    if direction == "LONG":
        execution_price = quote["ask"]
    elif direction == "SHORT":
        execution_price = quote["bid"]
    else:
        raise ValueError("Invalid signal direction")

    reference_entry = float(signal["entry"])
    reference_stop = float(signal["stop_loss"])

    risk_distance = abs(reference_entry - reference_stop)

    if risk_distance <= 0:
        raise ValueError("Invalid original risk distance")

    stop_loss, tp1, tp2, tp3 = _levels(
        direction, execution_price, risk_distance
    )

    prepared = dict(signal)

    prepared["entry"] = execution_price
    prepared["stop_loss"] = stop_loss
    prepared["tp1"] = tp1
    prepared["tp2"] = tp2
    prepared["tp3"] = tp3

    prepared["entry_mode"] = "MARKET"
    prepared["entry_bid"] = quote["bid"]
    prepared["entry_ask"] = quote["ask"]
    prepared["spread"] = quote["spread"]
    prepared["risk_reward"] = config.TP3_R
    prepared["entry_time"] = quote["time"].isoformat()
    prepared["cost_to_risk"] = estimate_cost_to_risk(
        quote["spread"], execution_price, risk_distance
    )

    return prepared, quote, execution_price


# =========================================================
# FOREX PAPER REFERENCE ENTRY
# =========================================================

def prepare_forex_reference_entry(signal):
    """
    Forex paper entry: the close of the signal's last closed 1m candle.
    No bid/ask is requested; spread and slippage are NOT included.
    """
    direction = str(signal["direction"]).upper()

    if direction not in ("LONG", "SHORT"):
        raise ValueError("Invalid Forex direction")

    reference_entry = float(signal["entry"])
    reference_stop = float(signal["stop_loss"])

    risk_distance = abs(reference_entry - reference_stop)

    if reference_entry <= 0 or risk_distance <= 0:
        raise ValueError("Invalid Forex reference price or risk")

    stop_loss, tp1, tp2, tp3 = _levels(
        direction, reference_entry, risk_distance
    )

    prepared = dict(signal)

    prepared["entry"] = reference_entry
    prepared["stop_loss"] = stop_loss
    prepared["tp1"] = tp1
    prepared["tp2"] = tp2
    prepared["tp3"] = tp3

    prepared["entry_mode"] = "PAPER_REFERENCE"
    prepared["entry_bid"] = None
    prepared["entry_ask"] = None
    prepared["spread"] = None
    prepared["risk_reward"] = config.TP3_R

    entry_candle_open_time = signal.get("entry_candle_open_time")

    if not entry_candle_open_time:
        raise ValueError(
            "Forex signal is missing entry_candle_open_time"
        )

    entry_time = parse_time(
        signal.get("entry_time")
        or (
            pd.Timestamp(entry_candle_open_time)
            + pd.Timedelta(minutes=1)
        ).isoformat()
    )

    prepared["entry_time"] = entry_time.isoformat()
    prepared["entry_candle_open_time"] = (
        pd.Timestamp(entry_candle_open_time).isoformat()
    )

    return prepared, reference_entry, entry_time


# =========================================================
# FORMATTING
# =========================================================

# Message design lives in notifications.py (presentation only).
from notifications import (
    NotificationGuard,
    format_dashboard_message,
    format_event_message,
    format_price,
    format_score_info,
    format_signal_message,
    strip_tags,
)

# One guard per process: an event is announced at most once.
NOTIFICATION_GUARD = NotificationGuard()


def format_signal(signal, market):
    if signal.get("strategy") == config.M15_STRATEGY_ID:
        return format_m15_signal(signal, market)

    return format_signal_message(signal, market)


def crypto_scanner():
    """LEGACY scanner unless STRATEGY_MODE=M15_ONLY."""
    if config.STRATEGY_MODE == "M15_ONLY":
        return scan_market_15m

    return scan_market


def forex_scanner():
    if config.STRATEGY_MODE == "M15_ONLY":
        return scan_forex_market_15m

    return scan_forex_market


def format_event(event, now=None):
    return format_event_message(event, now=now)


# =========================================================
# TELEGRAM BROADCAST
# =========================================================

async def broadcast(application, message):
    if preview_v2.active():
        # V1 is silent in V1E1_PREVIEW mode. Preview messages and their
        # follow-ups use their own per-chat path, never this one.
        logger.info("V1 broadcast suppressed (PUBLISH_MODE=V1E1_PREVIEW)")
        return

    chat_ids = await asyncio.to_thread(get_subscribers)

    for chat_id in chat_ids:
        plain = False

        for attempt in range(3):
            try:
                try:
                    if plain:
                        await application.bot.send_message(
                            chat_id=chat_id,
                            text=strip_tags(message),
                        )
                    else:
                        await application.bot.send_message(
                            chat_id=chat_id,
                            text=message,
                            parse_mode="HTML",
                        )

                except Exception as exc:
                    # Telegram rejected the markup: resend once as plain
                    # text so formatting can never lose a notification.
                    if (
                        type(exc).__name__ == "BadRequest"
                        and not plain
                        and "parse" in str(exc).lower()
                    ):
                        plain = True
                        continue

                    raise

                break

            except RetryAfter as exc:
                # Telegram flood control: wait as instructed, retry once.
                delay = getattr(exc, "retry_after", 1)

                if isinstance(delay, timedelta):
                    delay = delay.total_seconds()

                await asyncio.sleep(min(float(delay) + 1, 30))

            except Forbidden:
                # The user blocked the bot. Stop sending, keep the row.
                logger.warning(
                    "Chat %s blocked the bot; sending disabled", chat_id
                )
                await asyncio.to_thread(
                    db.mark_subscriber_blocked, chat_id
                )
                break

            except Exception:
                logger.exception(
                    "Could not send Telegram message to %s", chat_id
                )
                break

        await asyncio.sleep(BROADCAST_DELAY_SECONDS)


# =========================================================
# M15_ONLY: DURABLE OUTBOX DELIVERY
# =========================================================

async def m15_card_for(message):
    """
    (PNG bytes, HTML caption) of the Premium Signal Card for this message,
    built once per message in a worker thread. (None, None) means: send the
    text message (card disabled, no signal attached, Pillow or a font
    missing, any rendering error).
    """
    if getattr(message, "signal", None) is None \
            or not signal_card.card_enabled():
        return None, None

    if hasattr(message, "card_done"):
        return message.card_png, message.card_caption

    png = caption = None

    try:
        png = await asyncio.to_thread(
            signal_card.render_signal_card, message.signal, message.market)
        caption = signal_card.card_caption(message.signal, message.market)
    except Exception as exc:
        # Never lose a notification because of a picture.
        logger.warning("M15 card not built (%s); sending text instead",
                       type(exc).__name__)
        png = caption = None

    message.card_png, message.card_caption = png, caption
    message.card_done = True

    return png, caption


async def send_m15_message(application, chat_id, message, still_timely):
    """
    One recipient, with the outcome classified for the outbox:

      SENT     Telegram accepted it.
      BLOCKED  the user blocked the bot (stored, never retried).
      FAILED   Telegram definitely rejected it (nothing was delivered).
      LATE     the time rules no longer allowed a (re)try.
      UNKNOWN  timeout / network error: it may or may not have arrived.
               It is NOT retried, so no duplicate can result.

    The Premium Signal Card (a photo with a short caption) is used when it
    could be built; if Telegram definitely rejects the photo or its caption
    the text message is sent instead. A timeout of the photo is UNKNOWN
    like any other and is never followed by a text resend.
    """
    png, caption = await m15_card_for(message)
    use_photo = png is not None
    plain = False

    for _ in range(5 if use_photo else 3):
        if not still_timely():
            return outbox_15m.D_LATE

        try:
            if use_photo:
                await application.bot.send_photo(
                    chat_id=chat_id, photo=io.BytesIO(png),
                    caption=strip_tags(caption) if plain else caption,
                    parse_mode=None if plain else "HTML")
            elif plain:
                await application.bot.send_message(
                    chat_id=chat_id, text=strip_tags(message))
            else:
                await application.bot.send_message(
                    chat_id=chat_id, text=message, parse_mode="HTML")

            return outbox_15m.D_SENT

        except RetryAfter as exc:
            # Flood control: Telegram did not send it. Safe to retry.
            delay = getattr(exc, "retry_after", 1)

            if isinstance(delay, timedelta):
                delay = delay.total_seconds()

            await asyncio.sleep(min(float(delay) + 1, 30))

        except Forbidden:
            await asyncio.to_thread(db.mark_subscriber_blocked, chat_id)

            return outbox_15m.D_BLOCKED

        except Exception as exc:
            name = type(exc).__name__

            if name == "BadRequest":
                if not plain and "parse" in str(exc).lower():
                    plain = True        # markup rejected: not sent
                    continue

                if use_photo:
                    # The photo itself was rejected: not sent. Use the
                    # text message instead.
                    use_photo = False
                    plain = False
                    continue

                return outbox_15m.D_FAILED

            logger.warning("M15 Telegram send outcome unknown: %s", name)

            return outbox_15m.D_UNKNOWN

    return outbox_15m.D_FAILED


async def deliver_m15_signal(application, signal_id, market):
    if preview_v2.active():
        await asyncio.to_thread(outbox_15m.suppress, signal_id)

        return {"status": "suppressed", "state": outbox_15m.SUPPRESSED,
                "reason": outbox_15m.REASON_V1_DISABLED}

    async def send_one(chat_id, message, still_timely):
        return await send_m15_message(application, chat_id, message,
                                      still_timely)

    subscribers = await asyncio.to_thread(get_subscribers)

    return await outbox_15m.deliver(
        signal_id,
        send_one,
        subscribers,
        lambda payload: format_m15_delivery(payload, market),
        pause=BROADCAST_DELAY_SECONDS,
    )


async def m15_outbox_job(context):
    """Finish what an interrupted process left in the outbox."""
    try:
        if preview_v2.active():
            # V1 never notifies in this mode: recovery would resend it.
            await asyncio.to_thread(outbox_15m.suppress)
            return

        ids = await asyncio.to_thread(outbox_15m.recover)

        for signal_id in ids:
            row = await asyncio.to_thread(outbox_15m.get, signal_id)
            result = await deliver_m15_signal(
                context.application, signal_id, row["market"])
            logger.info("M15 outbox %s recovered: %s", signal_id,
                        result.get("state"))

    except Exception:
        logger.exception("M15 outbox job failed")


# =========================================================
# V1-E1 PREVIEW (PUBLISH_MODE=V1E1_PREVIEW): V1 is silent, only the preview sends
# =========================================================

async def send_preview_message(application, chat_id, text):
    """One recipient. Returns an outcome of preview_v2 (never retried after
    an unknown outcome, so no duplicate can result)."""
    plain = False

    for _ in range(3):
        try:
            if plain:
                await application.bot.send_message(
                    chat_id=chat_id, text=strip_tags(text))
            else:
                await application.bot.send_message(
                    chat_id=chat_id, text=text, parse_mode="HTML")

            return preview_v2.D_SENT

        except RetryAfter as exc:
            delay = getattr(exc, "retry_after", 1)

            if isinstance(delay, timedelta):
                delay = delay.total_seconds()

            await asyncio.sleep(min(float(delay) + 1, 30))

        except Forbidden:
            await asyncio.to_thread(db.mark_subscriber_blocked, chat_id)

            return preview_v2.D_BLOCKED

        except Exception as exc:
            if type(exc).__name__ == "BadRequest":
                if not plain and "parse" in str(exc).lower():
                    plain = True
                    continue

                return preview_v2.D_FAILED

            logger.warning("V2 preview send outcome unknown: %s",
                           type(exc).__name__)

            return preview_v2.D_UNKNOWN

    return preview_v2.D_FAILED


async def deliver_preview(application, signal_id, text):
    chat_ids = await asyncio.to_thread(get_subscribers)
    todo = await asyncio.to_thread(
        preview_v2.claim_deliveries, signal_id, chat_ids)
    sent = 0

    for chat_id in todo:
        started = await asyncio.to_thread(
            preview_v2.begin_delivery, signal_id, chat_id)

        if not started:
            continue

        outcome = await send_preview_message(application, chat_id, text)
        await asyncio.to_thread(
            preview_v2.end_delivery, signal_id, chat_id, outcome)
        sent += outcome == preview_v2.D_SENT
        await asyncio.sleep(BROADCAST_DELAY_SECONDS)

    return sent


async def publish_v2_preview(application, signal, market, result):
    """V1 is silenced (its outbox row only), then the V2 gate decides."""
    signal_id = result["signal_id"]
    await asyncio.to_thread(outbox_15m.suppress, signal_id)
    verdict = await asyncio.to_thread(
        preview_v2.decide, signal_id, result["prepared"], market,
        pd.Timestamp(_tracker.utc_now()))

    if verdict["decision"] != preview_v2.SEND:
        logger.info("V2 preview %s %s signal %s silent: %s",
                    market, signal.get("symbol"), signal_id,
                    "; ".join(verdict["reasons"]) or verdict["decision"])
        return verdict

    sent = await deliver_preview(application, signal_id, verdict["text"])
    logger.info("V2 preview %s %s signal %s sent to %s chat(s)",
                market, signal.get("symbol"), signal_id, sent)

    return verdict


async def broadcast_events(application, events):
    """Event messages. V1 mode: unchanged. V1E1_PREVIEW: V1 is silent; a
    follow-up goes only to chats that really received the signal:
    a confirmed (SENT) preview, or a V1 delivery confirmed SENT before the
    switch (labelled as such). Suppressed V1 signals get nothing."""
    for event in NOTIFICATION_GUARD.filter_new(events):
        if not preview_v2.active():
            await broadcast(application, format_event(event))
            continue

        try:
            signal_id = (event.get("signal") or {}).get("id")
            targets = {} if signal_id is None else await asyncio.to_thread(
                preview_v2.followup_targets, signal_id)
            formatted = format_event(event) if targets else None

        except Exception:
            logger.exception("V1-E1 follow-up could not be prepared")
            targets, formatted = {}, None

        for chat_id, kind in targets.items():
            text = (preview_v2.event_text(event, formatted)
                    if kind == "preview"
                    else preview_v2.legacy_event_text(event, formatted))
            outcome = await send_preview_message(application, chat_id, text)

            if outcome != preview_v2.D_SENT:
                logger.info("V1-E1 follow-up not delivered: %s", outcome)

            await asyncio.sleep(BROADCAST_DELAY_SECONDS)


async def v1e1preview_command(update, context):
    """
    /v1e1preview [on|off|status]: the kill switch. Administrators only.

    A refusal answers with the same text as every other administrator
    command. Each call writes INFO lines (received, authorized, replied);
    they hold only the action word (on/off/status) and yes/no results,
    never an id, a name or the message text.
    """
    message = getattr(update, "message", None)

    if message is None:
        # An edited command carries no `update.message`.
        logger.info("v1e1preview: ignored (update without a message)")
        return

    args = getattr(context, "args", None) or []
    arg = str(args[0]).lower() if args else "status"
    action = arg if arg in ("on", "off") else "status"

    logger.info("v1e1preview: received action=%s", action)

    authorized = users_authorized(update)
    logger.info("v1e1preview: authorized=%s", "yes" if authorized else "no")

    if not authorized:
        replied = await _reply_logged(message, NOT_AUTHORIZED_TEXT)
        logger.info("v1e1preview: replied=%s (refused)",
                    "yes" if replied else "no")
        return

    if action == "off":
        await asyncio.to_thread(preview_v2.set_stand_down, True)
    elif action == "on":
        await asyncio.to_thread(preview_v2.set_stand_down, False)

    stood = await asyncio.to_thread(preview_v2.stand_down_active)
    counts = await asyncio.to_thread(preview_v2.summary)
    replied = await _reply_logged(
        message,
        "V1-E1 PREVIEW – PAPER ONLY\n"
        f"Mode: {config.PUBLISH_MODE}\n"
        f"Kill switch: {'ON (silent)' if stood else 'off'}\n"
        f"Decisions: {counts or 'none'}")
    logger.info("v1e1preview: replied=%s", "yes" if replied else "no")


async def _reply_logged(message, text):
    """Reply and report the outcome; only the exception CLASS is logged."""
    try:
        await message.reply_text(text)
        return True
    except Exception as exc:
        logger.warning("v1e1preview reply could not be sent (%s).",
                       type(exc).__name__)
        return False


# =========================================================
# DUPLICATE PROTECTION AND REGISTRATION
# =========================================================

def signal_already_registered(signal, market):
    ok, reason = can_register(signal, market)

    return not ok and reason == "duplicate_key"


def register_new_signal_sync(signal, market):
    """
    Blocking work (quote request + database transaction) for ONE signal.
    Runs in a worker thread so the Telegram event loop is never blocked.
    """
    if signal.get("strategy") == config.M15_STRATEGY_ID:
        return register_m15_signal(signal, market)

    ok, reason = can_register(signal, market)

    if not ok:
        return {"status": "rejected", "reason": reason}

    if market == "CRYPTO":
        prepared, quote, execution_price = (
            prepare_crypto_market_entry(signal)
        )

        cost = prepared.get("cost_to_risk")

        if (
            config.MAX_COST_TO_RISK is not None
            and cost is not None
            and cost > config.MAX_COST_TO_RISK
        ):
            return {
                "status": "rejected",
                "reason": f"cost_filter ({cost:.2f})",
            }

        signal_id, created = register_signal_ex(
            prepared,
            market="CRYPTO",
            execution_price=execution_price,
            bid=quote["bid"],
            ask=quote["ask"],
            spread=quote["spread"],
            entry_time=quote["time"],
            entry_mode="MARKET",
        )

        entry_price = execution_price

    elif market == "FOREX":
        prepared, reference_price, entry_time = (
            prepare_forex_reference_entry(signal)
        )

        signal_id, created = register_signal_ex(
            prepared,
            market="FOREX",
            execution_price=reference_price,
            entry_time=entry_time,
            entry_mode="PAPER_REFERENCE",
        )

        entry_price = reference_price

    else:
        raise ValueError(f"Unsupported market: {market}")

    if not created:
        return {"status": "rejected", "reason": "duplicate_key"}

    return {
        "status": "registered",
        "prepared": prepared,
        "signal_id": signal_id,
        "entry_price": entry_price,
    }


async def publish_new_signals(application, signals, market):

    if not signals:
        logger.info("No new %s signals.", market)
        return

    for signal in signals:
        symbol = str(signal.get("symbol", "?")).upper()

        try:
            result = await asyncio.to_thread(
                register_new_signal_sync, signal, market
            )

        except SignalRejected as exc:
            logger.info(
                "%s %s signal not registered: %s",
                market, symbol, exc,
            )
            continue

        except Exception:
            logger.exception(
                "Could not register signal: %s", symbol
            )
            continue

        if result["status"] != "registered":
            logger.info(
                "%s %s signal skipped: %s",
                market, symbol, result["reason"],
            )
            continue

        if signal.get("strategy") == config.M15_STRATEGY_ID \
                and preview_v2.active():
            try:
                await publish_v2_preview(
                    application, signal, market, result)
            except Exception:
                logger.exception("V2 preview failed (V1 stays silent)")
            continue

        if signal.get("strategy") == config.M15_STRATEGY_ID:
            # The signal and its outbox row are already stored. Delivery
            # re-checks the time at send time and may cancel the signal.
            delivery = await deliver_m15_signal(
                application, result["signal_id"], market)
            logger.info(
                "M15 %s %s signal %s notification: %s %s",
                market, symbol, result["signal_id"],
                delivery.get("state"), delivery.get("reason") or "",
            )
            continue

        await broadcast(
            application,
            format_signal(result["prepared"], market),
        )

        logger.info(
            "New %s paper entry: %s %s | ID: %s | "
            "Entry: %s | Score: %s",
            market,
            symbol,
            signal["direction"],
            result["signal_id"],
            result["entry_price"],
            signal.get("quality_score", "N/A"),
        )


# =========================================================
# CANDLE PROCESSING
# =========================================================

def process_signal_candles(signal, df):

    events = []

    if df is None or df.empty:
        return events

    data = df.copy()

    data["open_time"] = pd.to_datetime(
        data["open_time"],
        utc=True,
    )

    now = pd.Timestamp.now(tz="UTC")
    current_minute = now.floor("min")

    # Only fully closed 1-minute candles.
    data = data[
        data["open_time"] < current_minute
    ]

    if signal.get("last_candle_time"):
        last_time = pd.Timestamp(
            parse_time(signal["last_candle_time"])
        )
        data = data[
            data["open_time"] > last_time
        ]
    else:
        # MARKET entries (Crypto) have no reference candle checkpoint.
        # Only evaluate candles that opened after the quote timestamp.
        # Known limitation: the candle in which the entry happened is
        # skipped, because its range may pre-date the entry.
        reference_time = (
            signal.get("entry_time")
            or signal.get("signal_time")
        )

        if not reference_time:
            return events

        entry_time = pd.Timestamp(
            parse_time(reference_time)
        )

        data = data[
            data["open_time"] > entry_time
        ]

    data = data.sort_values("open_time")

    late_after = timedelta(
        minutes=config.LATE_ALERT_MINUTES.get(
            str(signal.get("market", "")).upper(), 30
        )
    )

    for _, candle in data.iterrows():
        candle_events = update_signal(
            signal_id=signal["id"],
            high=float(candle["high"]),
            low=float(candle["low"]),
            candle_time=candle["open_time"].isoformat(),
            open_price=float(candle["open"]),
        )

        candle_close = candle["open_time"] + pd.Timedelta(minutes=1)

        for event in candle_events:
            # Original event time (never the notification time).
            if event["type"] == "EXPIRED":
                happened = pd.Timestamp(
                    parse_time(event["signal"]["exit_time"])
                )
                reference = happened
            else:
                happened = candle["open_time"]
                reference = candle_close

            event["event_time"] = happened.isoformat()
            event["candle_time"] = happened.strftime(
                "%Y-%m-%d %H:%M UTC"
            )

            if now - reference > late_after:
                event["late"] = True

        events.extend(candle_events)

        if any(
            event["type"] in (
                "STOP_LOSS",
                "TP3",
                "EXPIRED",
                "AMBIGUOUS",
            )
            for event in candle_events
        ):
            break

    return events


def last_closed_close(df):
    """Close of the newest fully closed 1m candle, or None."""
    if df is None or df.empty:
        return None

    data = df.copy()
    data["open_time"] = pd.to_datetime(data["open_time"], utc=True)

    current_minute = pd.Timestamp.now(tz="UTC").floor("min")
    data = data[data["open_time"] < current_minute]

    if data.empty:
        return None

    return float(data.sort_values("open_time").iloc[-1]["close"])


def stamp_event_time(event):
    """Attach the original event time (the stored exit time) and the
    delayed flag to an event produced by the clock rather than a candle."""
    signal = event["signal"]
    happened = parse_time(signal.get("exit_time"))
    now = datetime.now(timezone.utc)
    late_after = timedelta(
        minutes=config.LATE_ALERT_MINUTES.get(
            str(signal.get("market", "")).upper(), 30
        )
    )

    event["event_time"] = happened.isoformat()
    event["candle_time"] = happened.strftime("%Y-%m-%d %H:%M UTC")

    if now - happened > late_after:
        event["late"] = True


def monitor_signals_sync(market, fetch, is_due=None):
    """
    Shared monitor: fetch candles once per symbol, apply them to each
    open signal, then close any signal past its maximum holding time.

    `is_due` (optional) lets a caller skip signals that do not need a check
    on this tick (used only by the M15_ONLY Forex monitor to save requests;
    candles are always replayed from the stored last_candle_time, so a
    skipped tick loses no price data).
    """
    signals = get_open_signals(market)

    if is_due is not None:
        signals = [signal for signal in signals if is_due(signal)]

    if not signals:
        return []

    events = []

    market_data = {}

    for symbol in {signal["symbol"] for signal in signals}:
        try:
            market_data[symbol] = fetch(symbol)

        except Exception:
            logger.exception(
                "%s monitoring failed for %s", market, symbol
            )

    for signal in signals:
        df = market_data.get(signal["symbol"])

        try:
            signal_events = (
                process_signal_candles(signal, df)
                if df is not None
                else []
            )
            events.extend(signal_events)

            finished = any(
                event["type"] in TERMINAL_TYPES
                for event in signal_events
            )

            if not finished and signal.get("status") == "PENDING_ENTRY":
                # Expiry is decided by the stored deadline and the clock,
                # not by whether new data arrived (restart-safe).
                expiry_event = expire_overdue(signal["id"])

                if expiry_event:
                    stamp_event_time(expiry_event)
                    events.append(expiry_event)
                    finished = True

            if not finished and df is not None:
                timeout_event = timeout_stale_signal(
                    signal["id"],
                    mark_price=last_closed_close(df),
                )

                if timeout_event:
                    events.append(timeout_event)

        except Exception:
            logger.exception(
                "Could not update %s signal %s",
                market,
                signal["id"],
            )

    return events


TERMINAL_TYPES = ("STOP_LOSS", "TP3", "EXPIRED", "TIMEOUT", "AMBIGUOUS")


# M15_ONLY Forex: the monitor job ticks every 60 s, but only PENDING_ENTRY
# signals are checked on every tick. ACTIVE positions are checked every
# 300 s to save Twelve Data requests (1m candles are replayed from the
# stored last_candle_time, so no price is lost; only the SL/TP notification
# can be up to ~5 minutes later).
M15_FOREX_ACTIVE_CHECK_SECONDS = 300
M15_FOREX_TICK_TOLERANCE_SECONDS = 5
_forex_last_check = {}


def _monotonic():
    return time.monotonic()


def forex_signal_due(signal):
    if signal.get("status") != "ACTIVE":
        return True

    now = _monotonic()
    last = _forex_last_check.get(signal["id"])

    if last is not None and now - last < (
        M15_FOREX_ACTIVE_CHECK_SECONDS - M15_FOREX_TICK_TOLERANCE_SECONDS
    ):
        return False

    _forex_last_check[signal["id"]] = now

    return True


def forex_monitor_interval():
    if config.STRATEGY_MODE == "M15_ONLY":
        return M15_FOREX_MONITOR_INTERVAL

    return FOREX_MONITOR_INTERVAL


def forex_monitor_first():
    return 45 if config.STRATEGY_MODE == "M15_ONLY" else 450


def monitor_crypto_sync():
    return monitor_signals_sync(
        "CRYPTO",
        lambda symbol: get_market_data(
            symbol=symbol,
            interval="1m",
            limit=1000,
        ),
    )


def monitor_forex_sync():
    def fetch(symbol):
        return get_forex_data(
            symbol=symbol,
            interval="1min",
            outputsize=5000,
        )

    if config.STRATEGY_MODE == "M15_ONLY":
        return monitor_signals_sync("FOREX", fetch, is_due=forex_signal_due)

    return monitor_signals_sync("FOREX", fetch)


async def crypto_monitor_job(context):

    try:
        events = await asyncio.to_thread(monitor_crypto_sync)

        await broadcast_events(context.application, events)

    except Exception:
        logger.exception("Crypto monitor job failed")


async def forex_monitor_job(context):

    if not TWELVE_DATA_API_KEY:
        return

    try:
        events = await asyncio.to_thread(monitor_forex_sync)

        await broadcast_events(context.application, events)

    except Exception:
        logger.exception("Forex monitor job failed")


# =========================================================
# AUTOMATIC MARKET SCANNERS
# =========================================================

async def crypto_scan_job(context):

    try:
        signals = await asyncio.to_thread(crypto_scanner())

        await publish_new_signals(
            context.application,
            signals,
            "CRYPTO",
        )

    except Exception:
        logger.exception("Crypto scan job failed")


async def forex_scan_job(context):

    if not TWELVE_DATA_API_KEY:
        logger.warning(
            "Forex scan skipped: TWELVE_DATA_API_KEY missing."
        )
        return

    if not forex_session_open():
        logger.info(
            "Forex scan skipped: outside 07:00-20:00 "
            "Europe/Zurich, Monday-Friday."
        )
        return

    try:
        signals = await asyncio.to_thread(forex_scanner())

        await publish_new_signals(
            context.application,
            signals,
            "FOREX",
        )

    except Exception:
        logger.exception("Forex scan job failed")


# =========================================================
# PERFORMANCE FORMATTING
# =========================================================

def format_score_bands(stats):

    bands = stats.get("score_bands", {})

    if not bands:
        return "No score data available yet."

    lines = ["Quality Score performance:"]

    for label in (
        "0-59",
        "60-69",
        "70-79",
        "80-89",
        "90-100",
    ):
        band = bands.get(label, {})

        closed = band.get("closed", 0)
        wins = band.get("tp3", 0)

        losses = band.get(
            "stop_loss",
            band.get("sl", 0),
        )

        decided = wins + losses

        if decided == 0:
            rate = "no decided trades"
        elif band.get("meaningful"):
            low, high = band.get("win_rate_ci") or (0, 0)
            rate = (
                f"{band.get('win_rate', 0)}% "
                f"(95% CI {low}-{high}%)"
            )
        else:
            rate = (
                f"n={decided}, too few to judge "
                f"(min {config.MIN_SAMPLE_SIZE})"
            )

        lines.append(
            f"{label}: {closed} closed | "
            f"{wins} TP3 | {losses} SL | {rate}"
        )

    return "\n".join(lines)


def format_performance_section(name, stats):
    ci = stats.get("win_rate_ci")
    ci_text = f" (95% CI {ci[0]}-{ci[1]}%)" if ci else ""

    sample_text = (
        ""
        if stats.get("sample_ok")
        else f"\nSample too small (<{config.MIN_SAMPLE_SIZE} "
             "decided): not meaningful."
    )

    avg_r = stats.get("avg_r")
    avg_net = stats.get("avg_r_net_est")

    r_text = (
        f"Avg R (scale-out, before costs): {avg_r:+.2f}\n"
        if avg_r is not None
        else "Avg R: n/a\n"
    )

    if avg_net is not None:
        r_text += (
            f"Avg R after est. crypto fees: {avg_net:+.2f}\n"
        )

    return (
        f"{name}\n"
        f"Closed: {stats['closed']}\n"
        f"TP3 wins: {stats['tp3']}\n"
        f"Stop Loss: {stats['stop_loss']}"
        f" (of which after TP1/TP2: "
        f"{stats.get('stopped_after_target', 0)})\n"
        f"Timeout: {stats.get('timeout', 0)}\n"
        f"Expired: {stats['expired']}\n"
        f"Open: {stats['open']}\n"
        f"TP3 vs SL rate: {stats['win_rate']}%{ci_text}"
        f"{sample_text}\n"
        f"{r_text}"
    )


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

NOT_AUTHORIZED_TEXT = "This command is restricted to the administrator."


async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    chat_id = update.effective_chat.id
    await asyncio.to_thread(save_subscriber, chat_id)

    restricted = (
        "(/scan, /scanforex and /testforex: administrator only)\n"
        if admin_ids()
        else ""
    )

    await update.message.reply_text(
        "Welcome to MarketScope.\n\n"
        "Crypto and Forex market analysis.\n"
        "Technical signals with defined risk levels.\n\n"
        "Commands:\n"
        "/status - Bot status\n"
        "/scan - Scan Crypto now\n"
        "/scanforex - Scan Forex now\n"
        "/testforex - Test Forex data connection\n"
        "/performance - Signal tracking statistics\n"
        f"{restricted}\n"
        "Crypto uses simulated Binance bid/ask entries.\n"
        "Forex uses last closed 1m candle reference entries.\n"
        "Quality Score is not a verified probability of profit.\n\n"
        "PAPER ONLY. No automatic trading."
    )


async def users_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Admin only: aggregate user counts, no ids or personal data."""
    if not users_authorized(update):
        await update.message.reply_text(NOT_AUTHORIZED_TEXT)
        return

    stats = await asyncio.to_thread(db.get_user_stats)

    since = stats["tracking_since"]
    tracking = (
        f"Activity tracking since {since} (earlier activity is unknown)."
        if since
        else "Activity tracking has just started: no activity data yet."
    )

    await update.message.reply_text(
        "USER STATISTICS\n\n"
        f"Unique users who started the bot: {stats['total']}\n"
        f"New users, last 7 days: {stats['new_7d']}\n"
        f"Active users, last 30 days: {stats['active_30d']}\n"
        f"Subscribed to signal notifications: {stats['subscribed']}\n\n"
        "Counts are unique private chats; groups and channels are "
        "excluded. No personal data or IDs are shown.\n"
        f"{tracking}"
    )


EXPORT_COOLDOWN_SECONDS = 60

# Telegram upload limits for the export documents (seconds). Explicit so a
# stalled upload ends in a reported PARTIAL/failed export instead of hanging
# with the "busy" flag set. The outer limit is a hard stop on top of them.
EXPORT_UPLOAD_TIMEOUT_SECONDS = 120
EXPORT_UPLOAD_HARD_LIMIT_SECONDS = 150
EXPORT_USAGE = (
    "Usage:\n"
    "/export - CSV export of the signal history (zip)\n"
    "/export db - the same plus a SQLite copy for analysis. The copy "
    "excludes subscribers and user_activity and is NOT a restore backup."
)
SQLITE_COPY_CAPTION = (
    "SQLite copy (gzip) for analysis. NOT a restore backup: subscribers "
    "and user_activity are emptied in this copy only. Row counts of all "
    "tables were verified against the source."
)

_export_state = {"last": {}, "busy": False}
_export_clock = time.monotonic


def export_audit(event, outcome, level=logging.INFO, **fields):
    """
    One audit line per export stage (start / success / failure) with a UTC
    timestamp and the outcome. Only fixed, non-sensitive fields are ever
    passed: never Telegram ids, tokens, paths or exception messages.
    """
    extra = "".join(f" {k}={v}" for k, v in fields.items())
    logger.log(
        level,
        "EXPORT_AUDIT ts=%s event=%s outcome=%s%s",
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        event, outcome, extra,
    )


async def _safe_reply(message, text):
    """
    Send a text reply without ever raising. The export has already been
    audited by the time a status reply is sent, so a Telegram error while
    replying must not turn into an unhandled exception in the handler.
    Only the exception CLASS is logged (its message could hold anything).
    """
    try:
        await message.reply_text(text)
        return True
    except Exception as exc:
        logger.warning(
            "Export reply could not be sent (%s).", type(exc).__name__)
        return False


async def _send_export_document(message, handle, filename, caption):
    timeout = EXPORT_UPLOAD_TIMEOUT_SECONDS

    await asyncio.wait_for(
        message.reply_document(
            document=handle,
            filename=filename,
            caption=caption,
            read_timeout=timeout,
            write_timeout=timeout,
            connect_timeout=timeout,
            pool_timeout=timeout,
        ),
        timeout=EXPORT_UPLOAD_HARD_LIMIT_SECONDS,
    )


async def export_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """
    Admin only, private chat only. Read-only: nothing in the database is
    written, migrated or deleted, and /export is deliberately NOT wrapped
    in track_activity (which writes to the database).
    """
    # An edited message has no `update.message`; the effective message is
    # whichever one the update carries. With none at all there is nobody to
    # answer, so do nothing (and never touch the busy flag or the cooldown).
    message = (getattr(update, "effective_message", None)
               or getattr(update, "message", None))

    if message is None:
        return

    if not export_authorized(update):
        await _safe_reply(message, NOT_AUTHORIZED_TEXT)
        return

    arguments = [
        str(a).lower() for a in (getattr(context, "args", None) or [])
    ]

    if arguments not in ([], ["db"]):
        await _safe_reply(message, EXPORT_USAGE)
        return

    user_id = update.effective_user.id
    now = _export_clock()
    last = _export_state["last"].get(user_id)

    if _export_state["busy"]:
        await _safe_reply(
            message, "An export is already running. Try again in a moment.")
        return

    if last is not None and now - last < EXPORT_COOLDOWN_SECONDS:
        await _safe_reply(
            message,
            f"Please wait {int(EXPORT_COOLDOWN_SECONDS - (now - last)) + 1}"
            " seconds before the next export.")
        return

    _export_state["busy"] = True
    _export_state["last"][user_id] = now
    kind = "csv+sqlite" if arguments else "csv"
    export_audit("start", "started", kind=kind)

    # Documents that really reached Telegram, and the one being sent when
    # something fails. Used to report a PARTIAL delivery explicitly.
    delivered = []
    in_flight = None

    try:
        await _safe_reply(message, "Preparing the export...")

        def build(folder):
            result = {"zip": export_service.export_signals_zip(
                db.get_db_path(), folder)}

            if arguments:
                result["db"] = export_service.export_sqlite_copy(
                    db.get_db_path(), folder)

            return result

        # ignore_cleanup_errors exists from Python 3.10: a failure to delete
        # the temporary folder must never turn a delivered export into
        # "failed".
        cleanup = ({"ignore_cleanup_errors": True}
                   if sys.version_info >= (3, 10) else {})

        with tempfile.TemporaryDirectory(
                prefix="marketscope-export-", **cleanup) as folder:
            worker = asyncio.ensure_future(asyncio.to_thread(build, folder))

            try:
                result = await asyncio.shield(worker)
            except asyncio.CancelledError:
                # Let the worker thread finish before the temporary folder
                # is removed underneath it, then propagate the cancellation.
                await asyncio.gather(worker, return_exceptions=True)
                raise

            zipped = result["zip"]
            rows = zipped["rows"]

            # Everything is built and verified BEFORE the first upload.
            in_flight = ("csv_zip", "CSV zip", zipped["path"].name)

            with open(zipped["path"], "rb") as handle:
                await _send_export_document(
                    message, handle, zipped["path"].name,
                    "MarketScope signal history (CSV, read-only "
                    f"snapshot). signals: {rows['tracked_signals']}, "
                    f"events: {rows['signal_events']}. "
                    f"sha256 {zipped['sha256'][:16]}...",
                )

            delivered.append(in_flight)
            in_flight = None

            if "db" in result:
                copy = result["db"]
                in_flight = (
                    "sqlite_copy", "SQLite copy", copy["path"].name)

                with open(copy["path"], "rb") as handle:
                    await _send_export_document(
                        message, handle, copy["path"].name,
                        f"{SQLITE_COPY_CAPTION} "
                        f"sha256 {copy['sha256'][:16]}...",
                    )

                delivered.append(in_flight)
                in_flight = None

        export_audit(
            "success", "delivered", kind=kind,
            signals=rows["tracked_signals"],
            events=rows["signal_events"],
            counts_verified=("db" in result),
        )

    except asyncio.CancelledError:
        # Bot shutdown or task cancellation mid-export. Not an error of the
        # export itself, but it must be audited and never look like success.
        export_audit(
            "failure", "cancelled", level=logging.WARNING, kind=kind,
            delivered=",".join(d[0] for d in delivered) or "none",
            delivery_unconfirmed=in_flight[0] if in_flight else "none",
        )
        raise

    except Exception as exc:
        if delivered and in_flight:
            # Part of the export reached the admin: never "success", never
            # a plain "failed" either. Say exactly what was delivered and
            # which file is unconfirmed (an upload that raised, e.g. on a
            # timeout, may still have reached Telegram). File names are
            # timestamps only (no paths or ids).
            missing = in_flight[1:]
            export_audit(
                "failure", "partial", level=logging.ERROR, kind=kind,
                delivered=",".join(d[0] for d in delivered),
                delivery_unconfirmed=in_flight[0],
                error_type=type(exc).__name__,
            )
            await _safe_reply(
                message,
                "Export PARTIAL: the export did not complete.\n"
                + "".join(
                    f"Delivered: {d[1]} ({d[2]})\n" for d in delivered)
                + f"{missing[0]} ({missing[1]}) may not have been "
                "delivered: the upload failed or timed out, so check "
                "this chat before retrying.\n"
                + "If it is missing, use /export db again after the "
                "cooldown. See the server log."
            )

        elif isinstance(exc, export_service.ExportError):
            # ExportError messages are fixed, safe strings.
            export_audit("failure", "refused", level=logging.WARNING,
                         kind=kind, reason=f'"{exc}"')
            await _safe_reply(message, f"Export failed: {exc}")

        else:
            # Only the exception class: its message could hold anything.
            export_audit("failure", "error", level=logging.ERROR,
                         kind=kind, error_type=type(exc).__name__)
            await _safe_reply(message, "Export failed. See the server log.")

    finally:
        _export_state["busy"] = False


async def status_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    forex_status = (
        "Configured"
        if TWELVE_DATA_API_KEY
        else "API key missing"
    )

    admin_status = (
        "Scan commands: administrator only"
        if admin_ids()
        else "Scan commands: open to all subscribers "
             "(ADMIN_CHAT_IDS not set)"
    )

    await update.message.reply_text(
        "MARKETSCOPE STATUS\n\n"
        "Crypto: Enabled\n"
        "Crypto scan: Every 5 minutes\n"
        "Crypto monitoring: Every 1 minute\n\n"
        f"Forex API: {forex_status}\n"
        "Forex scan: Every 15 minutes, "
        "Monday-Friday, 07:00-20:00 Zurich time\n"
        "Forex monitoring: Every 15 minutes\n\n"
        "Crypto pairs: BTC, ETH, SOL\n"
        "Forex pairs: EUR/USD, GBP/USD, EUR/GBP, "
        "USD/CHF, EUR/CHF\n\n"
        "Crypto entry: Binance bid/ask paper reference\n"
        "Forex entry: Last closed 1m candle reference\n"
        "Gold: Not enabled\n"
        f"{admin_status}\n"
        "Automatic trading: Disabled\n"
        "Mode: PAPER ONLY"
    )


async def scan_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    if not is_authorized(update):
        await update.message.reply_text(NOT_AUTHORIZED_TEXT)
        return

    wait = manual_scan_wait("CRYPTO")

    if wait:
        await update.message.reply_text(
            f"Please wait {wait}s before scanning Crypto again."
        )
        return

    await update.message.reply_text(
        "Scanning Crypto markets..."
    )

    try:
        signals = await asyncio.to_thread(crypto_scanner())

        if not signals:
            await update.message.reply_text(
                "No valid Crypto signals found."
            )
            return

        await publish_new_signals(
            context.application,
            signals,
            "CRYPTO",
        )

    except Exception:
        logger.exception("Manual crypto scan failed")

        await update.message.reply_text(
            "Crypto scan failed. Check Railway logs."
        )


async def scan_forex_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    if not is_authorized(update):
        await update.message.reply_text(NOT_AUTHORIZED_TEXT)
        return

    if not TWELVE_DATA_API_KEY:
        await update.message.reply_text(
            "Twelve Data API key is missing."
        )
        return

    if not forex_session_open():
        await update.message.reply_text(
            "Forex scanning is available Monday-Friday, "
            "07:00-20:00 Europe/Zurich time."
        )
        return

    wait = manual_scan_wait("FOREX")

    if wait:
        await update.message.reply_text(
            f"Please wait {wait}s before scanning Forex again."
        )
        return

    await update.message.reply_text(
        "Scanning Forex markets..."
    )

    try:
        signals = await asyncio.to_thread(forex_scanner())

        if not signals:
            await update.message.reply_text(
                "No valid Forex signals found."
            )
            return

        await publish_new_signals(
            context.application,
            signals,
            "FOREX",
        )

    except Exception:
        logger.exception("Manual Forex scan failed")

        await update.message.reply_text(
            "Forex scan failed. Check Railway logs."
        )


async def test_forex_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    if not is_authorized(update):
        await update.message.reply_text(NOT_AUTHORIZED_TEXT)
        return

    if not TWELVE_DATA_API_KEY:
        await update.message.reply_text(
            "Twelve Data API key is missing."
        )
        return

    try:
        df = await asyncio.to_thread(
            get_forex_data,
            "EUR/USD",
            "1min",
            250,
        )

        if df.empty:
            await update.message.reply_text(
                "No Forex data received."
            )
            return

        latest = df.iloc[-1]

        await update.message.reply_text(
            "Forex API connection test\n\n"
            "Time-series data: Successful\n"
            "Pair: EUR/USD\n"
            f"Latest candle close: "
            f"{format_price(latest['close'])}\n"
            f"Candles received: {len(df)}\n\n"
            "Forex entry mode: PAPER_REFERENCE\n"
            "Bid/ask quote is not required."
        )

    except Exception:
        logger.exception("Forex connection test failed")

        await update.message.reply_text(
            "Forex API test failed. Check Railway logs."
        )


async def reply_html(update, text):
    """Reply with Telegram HTML; fall back to plain text if rejected."""
    try:
        await update.message.reply_text(text, parse_mode="HTML")

    except Exception as exc:
        if type(exc).__name__ != "BadRequest":
            raise

        await update.message.reply_text(strip_tags(text))


async def performance_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    try:
        total = await asyncio.to_thread(get_dashboard)
        crypto = await asyncio.to_thread(get_dashboard, "CRYPTO")
        forex = await asyncio.to_thread(get_dashboard, "FOREX")

        # One message per scope keeps each under Telegram's size limit.
        await reply_html(
            update,
            format_dashboard_message(
                "ALL MARKETS", total, include_definitions=True
            ),
        )
        await reply_html(
            update, format_dashboard_message("CRYPTO", crypto)
        )
        await reply_html(
            update, format_dashboard_message("FOREX", forex)
        )

    except Exception:
        logger.exception("Performance command failed")

        await update.message.reply_text(
            "Could not load performance statistics."
        )


# =========================================================
# ERROR HANDLER
# =========================================================

async def error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
):

    logger.error(
        "Telegram application error",
        exc_info=context.error,
    )


# =========================================================
# APPLICATION STARTUP
# =========================================================

def prepare_database():
    """
    Verified backup + additive migration. On any schema difference the
    migration is NOT applied and the bot refuses to start, so the real
    database is never altered on a guess.
    """
    try:
        db.ensure_ready()

    except db.MigrationError as exc:
        logger.critical(
            "DATABASE MIGRATION STOPPED. The database was not "
            "modified.\n%s",
            exc,
        )
        raise SystemExit(1) from None

    with db.connection() as conn:
        logger.info(
            "Database %s ready (schema v%s). Row counts: %s",
            DB_PATH,
            db.current_version(conn),
            db.table_counts(conn),
        )


def public_bot_id(token):
    """
    The numeric part of a Telegram bot token (the text before the colon).
    It is the bot's PUBLIC id (the same value Telegram's getMe returns), so
    it is safe to log and lets two deployments be told apart. The secret
    part after the colon is never read, kept or returned. Returns None when
    the token does not have the expected shape.
    """
    head = str(token or "").split(":", 1)[0].strip()

    if head.isdigit() and 5 <= len(head) <= 15:
        return head

    return None


def main():

    configure_logging(logging.INFO)

    if not TELEGRAM_TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing."
        )

    if not db.get_db_path().is_absolute():
        logger.warning(
            "DATABASE_PATH is not absolute (%s). On Railway it must "
            "point to the persistent volume, for example "
            "/app/data/signals.db, otherwise history is lost on "
            "redeploy.",
            db.get_db_path(),
        )

    if not admin_ids():
        logger.warning(
            "ADMIN_CHAT_IDS is not set: /scan, /scanforex and "
            "/testforex are open to every subscriber."
        )
    else:
        logger.info(
            "Administrator commands restricted to %s id(s).",
            len(admin_ids()),
        )

    prepare_database()

    application = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .build()
    )

    if application.job_queue is None:
        raise RuntimeError(
            "JobQueue is unavailable. "
            "Install python-telegram-bot[job-queue]."
        )

    application.add_handler(
        CommandHandler("start", track_activity(start_command))
    )

    application.add_handler(
        CommandHandler("status", track_activity(status_command))
    )

    application.add_handler(
        CommandHandler("scan", track_activity(scan_command))
    )

    application.add_handler(
        CommandHandler("scanforex", track_activity(scan_forex_command))
    )

    application.add_handler(
        CommandHandler("testforex", track_activity(test_forex_command))
    )

    application.add_handler(
        CommandHandler("performance", track_activity(performance_command))
    )

    application.add_handler(
        CommandHandler("users", track_activity(users_command))
    )

    if preview_v2.active():
        # Kill switch of V1-E1 PREVIEW. Not registered in V1 mode (Production).
        application.add_handler(
            CommandHandler("v1e1preview", v1e1preview_command)
        )

    # Not wrapped in track_activity: /export must not write to the database.
    application.add_handler(
        CommandHandler("export", export_command)
    )

    application.add_error_handler(error_handler)

    job_kwargs = {"max_instances": 1, "coalesce": True}

    m15 = config.STRATEGY_MODE == "M15_ONLY"

    application.job_queue.run_repeating(
        crypto_scan_job,
        interval=M15_SCAN_INTERVAL if m15 else CRYPTO_SCAN_INTERVAL,
        first=10,
        name="crypto_scan",
        job_kwargs=dict(job_kwargs),
    )

    application.job_queue.run_repeating(
        forex_scan_job,
        interval=M15_SCAN_INTERVAL if m15 else FOREX_SCAN_INTERVAL,
        first=20,
        name="forex_scan",
        job_kwargs=dict(job_kwargs),
    )

    application.job_queue.run_repeating(
        crypto_monitor_job,
        interval=CRYPTO_MONITOR_INTERVAL,
        first=30,
        name="crypto_monitor",
        job_kwargs=dict(job_kwargs),
    )

    application.job_queue.run_repeating(
        forex_monitor_job,
        interval=forex_monitor_interval(),
        first=forex_monitor_first(),
        name="forex_monitor",
        job_kwargs=dict(job_kwargs),
    )

    if m15:
        application.job_queue.run_repeating(
            m15_outbox_job,
            interval=M15_OUTBOX_INTERVAL,
            first=5,
            name="m15_outbox",
            job_kwargs=dict(job_kwargs),
        )

    logger.info("MarketScope starting (PAPER TRADING ONLY)...")
    logger.info("Strategy mode: %s", config.STRATEGY_MODE)
    logger.info("Publish mode: %s", config.PUBLISH_MODE)

    if m15 and config.MAX_COST_TO_RISK is not None:
        logger.warning(
            "MAX_COST_TO_RISK is set but is NOT applied to M15_ONLY "
            "signals (see docs/M15_DELIVERY_AND_BUDGET.md)."
        )

    logger.info("Database path: %s", DB_PATH)
    logger.info(
        "Startup diagnostics: telegram_bot_id=%s database_path=%s "
        "database_path_absolute=%s forex_api_key_configured=%s "
        "admin_ids_configured=%s admin_user_ids=%s admin_group_ids=%s "
        "shadow_enabled=%s (public bot id only; counts only for admin "
        "ids; no token, key or id value is ever logged)",
        public_bot_id(TELEGRAM_TOKEN) or "unavailable",
        db.get_db_path(),
        db.get_db_path().is_absolute(),
        bool(TWELVE_DATA_API_KEY),
        bool(admin_ids()),
        admin_id_counts()[0],
        admin_id_counts()[1],
        bool(config.SHADOW_ENABLED),
    )
    logger.info(
        "Forex monitor interval: %s seconds",
        forex_monitor_interval(),
    )

    application.run_polling()


if __name__ == "__main__":
    main()
