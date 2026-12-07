import os
import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from signal_engine import scan_market
from forex_signal_engine import scan_forex_market

from market_data import get_market_data
from forex_data import get_forex_data

from signal_tracker import (
    DB_PATH,
    parse_time,
    make_signal_key,
    register_signal,
    get_open_signals,
    update_signal,
    get_performance,
)


# =========================================================
# CONFIGURATION
# =========================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY")

CRYPTO_SCAN_INTERVAL = 300
FOREX_SCAN_INTERVAL = 900

CRYPTO_MONITOR_INTERVAL = 60
FOREX_MONITOR_INTERVAL = 900

CRYPTO_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

FOREX_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "EUR/GBP",
    "USD/CHF",
    "EUR/CHF",
]

LOCAL_TIMEZONE = ZoneInfo("Europe/Zurich")

FOREX_SESSION_START = 7
FOREX_SESSION_END = 20

BINANCE_BOOK_TICKER_URL = (
    "https://api.binance.com/api/v3/ticker/bookTicker"
)

REQUEST_TIMEOUT = 10

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger("MarketScope")


# =========================================================
# DATABASE: TELEGRAM SUBSCRIBERS
# =========================================================

def initialize_subscribers():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(str(DB_PATH), timeout=30) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL
            )
        """)


def save_subscriber(chat_id):
    with sqlite3.connect(str(DB_PATH), timeout=30) as db:
        db.execute("""
            INSERT OR IGNORE INTO subscribers (
                chat_id, created_at
            )
            VALUES (?, datetime('now'))
        """, (chat_id,))


def get_subscribers():
    with sqlite3.connect(str(DB_PATH), timeout=30) as db:
        rows = db.execute("""
            SELECT chat_id FROM subscribers
        """).fetchall()

    return [row[0] for row in rows]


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
    Crypto paper entry:
    LONG uses ask.
    SHORT uses bid.
    """

    response = requests.get(
        BINANCE_BOOK_TICKER_URL,
        params={"symbol": symbol},
        timeout=REQUEST_TIMEOUT,
    )

    response.raise_for_status()
    data = response.json()

    bid = float(data["bidPrice"])
    ask = float(data["askPrice"])

    if bid <= 0 or ask <= 0 or ask < bid:
        raise ValueError("Invalid Binance bid/ask quote")

    return {
        "bid": bid,
        "ask": ask,
        "spread": ask - bid,
        "time": datetime.now(timezone.utc),
    }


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

    if direction == "LONG":
        stop_loss = execution_price - risk_distance
        tp1 = execution_price + 2 * risk_distance
        tp2 = execution_price + 3 * risk_distance
        tp3 = execution_price + 4 * risk_distance
    else:
        stop_loss = execution_price + risk_distance
        tp1 = execution_price - 2 * risk_distance
        tp2 = execution_price - 3 * risk_distance
        tp3 = execution_price - 4 * risk_distance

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
    prepared["risk_reward"] = 4.0
    prepared["entry_time"] = quote["time"].isoformat()

    return prepared, quote, execution_price


# =========================================================
# FOREX PAPER REFERENCE ENTRY
# =========================================================

def prepare_forex_reference_entry(signal):
    """
    Forex paper entry:
    Uses the signal's last closed 1m candle close as reference.

    No bid/ask quote is requested.
    Spread and slippage are not included.
    """

    direction = str(signal["direction"]).upper()

    if direction not in ("LONG", "SHORT"):
        raise ValueError("Invalid Forex direction")

    reference_entry = float(signal["entry"])
    reference_stop = float(signal["stop_loss"])

    risk_distance = abs(reference_entry - reference_stop)

    if reference_entry <= 0 or risk_distance <= 0:
        raise ValueError("Invalid Forex reference price or risk")

    if direction == "LONG":
        stop_loss = reference_entry - risk_distance
        tp1 = reference_entry + 2 * risk_distance
        tp2 = reference_entry + 3 * risk_distance
        tp3 = reference_entry + 4 * risk_distance
    else:
        stop_loss = reference_entry + risk_distance
        tp1 = reference_entry - 2 * risk_distance
        tp2 = reference_entry - 3 * risk_distance
        tp3 = reference_entry - 4 * risk_distance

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
    prepared["risk_reward"] = 4.0

    # The entry is the close of the last fully closed 1m candle.
    # Use its actual candle timestamps, not the later scan time.
    entry_candle_open_time = signal.get(
        "entry_candle_open_time"
    )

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

def format_price(value):
    value = float(value)

    if value >= 1000:
        return f"{value:,.2f}"

    if value >= 1:
        return f"{value:.5f}"

    return f"{value:.8f}"


def format_score_info(signal):
    score = signal.get("quality_score")

    if score is None:
        score_text = "Quality Score: N/A"
    else:
        score_text = f"Quality Score: {score}/100"

    breakdown = signal.get("score_breakdown")

    if not breakdown:
        return score_text

    if isinstance(breakdown, str):
        try:
            breakdown = json.loads(breakdown)
        except (ValueError, TypeError):
            return score_text + "\nScore breakdown: unavailable"

    lines = [score_text, "Score breakdown:"]

    if isinstance(breakdown, dict):
        for name, value in breakdown.items():
            lines.append(f"• {name}: {value}")

    elif isinstance(breakdown, list):
        for item in breakdown:
            lines.append(f"• {item}")

    return "\n".join(lines)


def format_signal(signal, market):
    score_info = format_score_info(signal)

    if market == "CRYPTO":
        entry_type = "CRYPTO PAPER MARKET ENTRY"
        entry_note = (
            "Entry uses Binance bid/ask as a simulated reference.\n"
            "No automatic trading."
        )
        spread = signal.get("spread")

        spread_text = (
            f"Spread at entry: {format_price(spread)}\n"
            if spread is not None
            else ""
        )

    else:
        entry_type = "FOREX PAPER REFERENCE ENTRY"
        entry_note = (
            "Entry uses the last closed 1m candle close.\n"
            "Spread and slippage are not included.\n"
            "No automatic trading."
        )
        spread_text = (
            "Spread: Not included in paper reference\n"
        )

    return (
        f"MARKETSCOPE | {market}\n\n"
        f"Symbol: {signal['symbol']}\n"
        f"Direction: {signal['direction']}\n"
        f"Entry type: {entry_type}\n\n"
        f"Entry: {format_price(signal['entry'])}\n"
        f"Stop Loss: {format_price(signal['stop_loss'])}\n\n"
        f"TP1: {format_price(signal['tp1'])}\n"
        f"TP2: {format_price(signal['tp2'])}\n"
        f"TP3: {format_price(signal['tp3'])}\n\n"
        f"{spread_text}"
        f"Risk/Reward to TP3: 1:4\n"
        f"RSI: {signal.get('rsi', 'N/A')}\n\n"
        f"{score_info}\n\n"
        f"Status: PAPER ONLY\n"
        f"{entry_note}"
    )


def format_event(event):
    signal = event["signal"]
    event_type = event["type"]

    messages = {
        "ENTRY_REACHED": "ENTRY REACHED",
        "TP1": "TAKE PROFIT 1 REACHED",
        "TP2": "TAKE PROFIT 2 REACHED",
        "TP3": "WIN — TAKE PROFIT 3 REACHED",
        "STOP_LOSS": "LOSS — STOP LOSS REACHED",
        "EXPIRED": "EXPIRED — ENTRY NOT REACHED",
    }

    title = messages.get(event_type, event_type)

    price_map = {
        "ENTRY_REACHED": signal["entry"],
        "TP1": signal["tp1"],
        "TP2": signal["tp2"],
        "TP3": signal["tp3"],
        "STOP_LOSS": signal["stop_loss"],
    }

    price_text = ""

    if event_type in price_map:
        price_text = (
            f"\nPrice: {format_price(price_map[event_type])}"
        )

    score_info = format_score_info(signal)

    entry_mode = signal.get("entry_mode", "LEGACY")

    if entry_mode == "PAPER_REFERENCE":
        mode_note = (
            "\nForex reference-price simulation. "
            "Spread/slippage excluded."
        )
    elif entry_mode == "MARKET":
        mode_note = "\nCrypto simulated bid/ask entry."
    else:
        mode_note = "\nLegacy paper signal."

    return (
        f"MARKETSCOPE | {signal['market']}\n\n"
        f"{title}\n\n"
        f"Symbol: {signal['symbol']}\n"
        f"Direction: {signal['direction']}"
        f"{price_text}\n\n"
        f"Entry: {format_price(signal['entry'])}\n"
        f"Stop Loss: {format_price(signal['stop_loss'])}\n"
        f"TP1: {format_price(signal['tp1'])}\n"
        f"TP2: {format_price(signal['tp2'])}\n"
        f"TP3: {format_price(signal['tp3'])}\n\n"
        f"{score_info}\n\n"
        f"Paper tracking only. No automatic trading."
        f"{mode_note}"
    )


# =========================================================
# TELEGRAM BROADCAST
# =========================================================

async def broadcast(application, message):
    chat_ids = get_subscribers()

    for chat_id in chat_ids:
        try:
            await application.bot.send_message(
                chat_id=chat_id,
                text=message,
            )

        except Exception:
            logger.exception(
                "Could not send Telegram message to %s",
                chat_id,
            )


# =========================================================
# DUPLICATE PROTECTION
# =========================================================

def signal_already_registered(signal, market):
    key = make_signal_key(signal, market)

    with sqlite3.connect(str(DB_PATH), timeout=30) as db:
        row = db.execute("""
            SELECT id
            FROM tracked_signals
            WHERE signal_key = ?
        """, (key,)).fetchone()

    return row is not None


# =========================================================
# SIGNAL REGISTRATION
# =========================================================

async def publish_new_signals(application, signals, market):

    if not signals:
        logger.info("No new %s signals.", market)
        return

    for signal in signals:
        try:
            symbol = str(signal["symbol"]).upper()

            if signal_already_registered(signal, market):
                logger.info(
                    "Duplicate %s signal ignored: %s",
                    market,
                    symbol,
                )
                continue

            open_signals = get_open_signals(market)

            already_open = any(
                item["symbol"].upper() == symbol
                for item in open_signals
            )

            if already_open:
                logger.info(
                    "%s already has an open %s signal.",
                    symbol,
                    market,
                )
                continue

            if market == "CRYPTO":
                prepared, quote, execution_price = (
                    prepare_crypto_market_entry(signal)
                )

                signal_id = register_signal(
                    signal,
                    market="CRYPTO",
                    execution_price=execution_price,
                    bid=quote["bid"],
                    ask=quote["ask"],
                    spread=quote["spread"],
                    entry_time=quote["time"],
                    entry_mode="MARKET",
                )

                log_entry_price = execution_price

            elif market == "FOREX":
                prepared, reference_price, entry_time = (
                    prepare_forex_reference_entry(signal)
                )

                signal_id = register_signal(
                    prepared,
                    market="FOREX",
                    execution_price=reference_price,
                    entry_time=entry_time,
                    entry_mode="PAPER_REFERENCE",
                )

                log_entry_price = reference_price

            else:
                raise ValueError(
                    f"Unsupported market: {market}"
                )

            message = format_signal(prepared, market)

            await broadcast(application, message)

            logger.info(
                "New %s paper entry: %s %s | ID: %s | "
                "Entry: %s | Score: %s",
                market,
                symbol,
                signal["direction"],
                signal_id,
                log_entry_price,
                signal.get("quality_score", "N/A"),
            )

        except Exception:
            logger.exception(
                "Could not register signal: %s",
                signal.get("symbol"),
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

    current_minute = pd.Timestamp.now(
        tz="UTC"
    ).floor("min")

    # Only fully closed 1-minute candles.
    data = data[
        data["open_time"] < current_minute
    ]

    # PAPER_REFERENCE stores the entry candle's OPEN timestamp
    # as last_candle_time. In that mode, use this checkpoint alone:
    # the first candle after the reference candle may open exactly
    # at entry_time and must not be skipped.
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

    for _, candle in data.iterrows():
        candle_events = update_signal(
            signal_id=signal["id"],
            high=float(candle["high"]),
            low=float(candle["low"]),
            candle_time=candle["open_time"].isoformat(),
        )

        events.extend(candle_events)

        if any(
            event["type"] in (
                "STOP_LOSS",
                "TP3",
                "EXPIRED",
            )
            for event in candle_events
        ):
            break

    return events


# =========================================================
# CRYPTO MONITOR
# =========================================================

def monitor_crypto_sync():

    signals = get_open_signals("CRYPTO")

    if not signals:
        return []

    events = []

    symbols = list({
        signal["symbol"]
        for signal in signals
    })

    market_data = {}

    for symbol in symbols:
        try:
            market_data[symbol] = get_market_data(
                symbol=symbol,
                interval="1m",
                limit=1000,
            )

        except Exception:
            logger.exception(
                "Crypto monitoring failed for %s",
                symbol,
            )

    for signal in signals:
        df = market_data.get(signal["symbol"])

        if df is None:
            continue

        try:
            events.extend(
                process_signal_candles(signal, df)
            )

        except Exception:
            logger.exception(
                "Could not update crypto signal %s",
                signal["id"],
            )

    return events


async def crypto_monitor_job(context):

    try:
        events = await asyncio.to_thread(
            monitor_crypto_sync
        )

        for event in events:
            await broadcast(
                context.application,
                format_event(event),
            )

    except Exception:
        logger.exception("Crypto monitor job failed")


# =========================================================
# FOREX MONITOR
# =========================================================

def monitor_forex_sync():

    signals = get_open_signals("FOREX")

    if not signals:
        return []

    events = []

    symbols = list({
        signal["symbol"]
        for signal in signals
    })

    market_data = {}

    for symbol in symbols:
        try:
            market_data[symbol] = get_forex_data(
                symbol=symbol,
                interval="1min",
                outputsize=5000,
            )

        except Exception:
            logger.exception(
                "Forex monitoring failed for %s",
                symbol,
            )

    for signal in signals:
        df = market_data.get(signal["symbol"])

        if df is None:
            continue

        try:
            events.extend(
                process_signal_candles(signal, df)
            )

        except Exception:
            logger.exception(
                "Could not update Forex signal %s",
                signal["id"],
            )

    return events


async def forex_monitor_job(context):

    if not TWELVE_DATA_API_KEY:
        return

    try:
        events = await asyncio.to_thread(
            monitor_forex_sync
        )

        for event in events:
            await broadcast(
                context.application,
                format_event(event),
            )

    except Exception:
        logger.exception("Forex monitor job failed")


# =========================================================
# AUTOMATIC MARKET SCANNERS
# =========================================================

async def crypto_scan_job(context):

    try:
        signals = await asyncio.to_thread(
            scan_market
        )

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
        signals = await asyncio.to_thread(
            scan_forex_market
        )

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

        win_rate = band.get("win_rate", 0)

        lines.append(
            f"{label}: {closed} closed | "
            f"{wins} TP3 | {losses} SL | "
            f"{win_rate}% win rate"
        )

    return "\n".join(lines)


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    chat_id = update.effective_chat.id
    save_subscriber(chat_id)

    await update.message.reply_text(
        "Welcome to MarketScope.\n\n"
        "Crypto and Forex market analysis.\n"
        "Technical signals with defined risk levels.\n\n"
        "Commands:\n"
        "/status - Bot status\n"
        "/scan - Scan Crypto now\n"
        "/scanforex - Scan Forex now\n"
        "/testforex - Test Forex data connection\n"
        "/performance - Signal tracking statistics\n\n"
        "Crypto uses simulated Binance bid/ask entries.\n"
        "Forex uses last closed 1m candle reference entries.\n"
        "Quality Score is not a verified probability of profit.\n\n"
        "PAPER ONLY. No automatic trading."
    )


async def status_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    forex_status = (
        "Configured"
        if TWELVE_DATA_API_KEY
        else "API key missing"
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
        "Automatic trading: Disabled\n"
        "Mode: PAPER ONLY"
    )


async def scan_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    await update.message.reply_text(
        "Scanning Crypto markets..."
    )

    try:
        signals = await asyncio.to_thread(scan_market)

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

    await update.message.reply_text(
        "Scanning Forex markets..."
    )

    try:
        signals = await asyncio.to_thread(
            scan_forex_market
        )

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


async def performance_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    try:
        total = get_performance()
        crypto = get_performance("CRYPTO")
        forex = get_performance("FOREX")

        def section(name, stats):
            return (
                f"{name}\n"
                f"Closed: {stats['closed']}\n"
                f"TP3 wins: {stats['tp3']}\n"
                f"Stop Loss: {stats['stop_loss']}\n"
                f"Expired: {stats['expired']}\n"
                f"Open: {stats['open']}\n"
                f"Win rate: {stats['win_rate']}%\n"
            )

        message = (
            "MARKETSCOPE PERFORMANCE\n\n"
            + section("ALL MARKETS", total)
            + "\n"
            + section("CRYPTO", crypto)
            + "\n"
            + section("FOREX", forex)
            + "\n"
            + format_score_bands(total)
            + "\n\n"
            "Win rate counts closed TP3 and Stop Loss results.\n"
            "Expired signals are excluded.\n"
            "TP1 and TP2 are milestones, not separate wins.\n"
            "Score bands are descriptive statistics, not "
            "proof of future profitability.\n"
            "Forex paper reference entries exclude spread/slippage.\n"
            "Paper tracking only."
        )

        await update.message.reply_text(message)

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

def main():

    if not TELEGRAM_TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing."
        )

    initialize_subscribers()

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
        CommandHandler("start", start_command)
    )

    application.add_handler(
        CommandHandler("status", status_command)
    )

    application.add_handler(
        CommandHandler("scan", scan_command)
    )

    application.add_handler(
        CommandHandler("scanforex", scan_forex_command)
    )

    application.add_handler(
        CommandHandler("testforex", test_forex_command)
    )

    application.add_handler(
        CommandHandler("performance", performance_command)
    )

    application.add_error_handler(error_handler)

    application.job_queue.run_repeating(
        crypto_scan_job,
        interval=CRYPTO_SCAN_INTERVAL,
        first=10,
        name="crypto_scan",
        job_kwargs={
            "max_instances": 1,
            "coalesce": True,
        },
    )

    application.job_queue.run_repeating(
        forex_scan_job,
        interval=FOREX_SCAN_INTERVAL,
        first=20,
        name="forex_scan",
        job_kwargs={
            "max_instances": 1,
            "coalesce": True,
        },
    )

    application.job_queue.run_repeating(
        crypto_monitor_job,
        interval=CRYPTO_MONITOR_INTERVAL,
        first=30,
        name="crypto_monitor",
        job_kwargs={
            "max_instances": 1,
            "coalesce": True,
        },
    )

    application.job_queue.run_repeating(
        forex_monitor_job,
        interval=FOREX_MONITOR_INTERVAL,
        first=450,
        name="forex_monitor",
        job_kwargs={
            "max_instances": 1,
            "coalesce": True,
        },
    )

    logger.info("MarketScope starting...")
    logger.info("Database path: %s", DB_PATH)
    logger.info("Forex monitor interval: %s seconds", FOREX_MONITOR_INTERVAL)

    application.run_polling()


if __name__ == "__main__":
    main()
