
import os
import asyncio
import logging
import sqlite3

import pandas as pd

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
FOREX_MONITOR_INTERVAL = 1800

CRYPTO_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

FOREX_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "EUR/GBP",
    "USD/CHF",
    "EUR/CHF",
]

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger("MarketScope")


# =========================================================
# DATABASE: PERSISTENT TELEGRAM SUBSCRIBERS
# =========================================================

def initialize_subscribers():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(DB_PATH, timeout=30) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL
            )
        """)


def save_subscriber(chat_id):
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        db.execute("""
            INSERT OR IGNORE INTO subscribers (
                chat_id, created_at
            )
            VALUES (?, datetime('now'))
        """, (chat_id,))


def get_subscribers():
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        rows = db.execute("""
            SELECT chat_id FROM subscribers
        """).fetchall()

    return [row[0] for row in rows]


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

    lines = [score_text, "Score breakdown:"]

    if isinstance(breakdown, dict):
        for name, value in breakdown.items():
            if isinstance(value, (int, float)):
                lines.append(f"• {name}: {value}")
            else:
                lines.append(f"• {name}: {value}")

    elif isinstance(breakdown, list):
        for item in breakdown:
            lines.append(f"• {item}")

    else:
        lines.append(str(breakdown))

    return "\n".join(lines)


def format_signal(signal, market):
    validity = 15

    score_info = format_score_info(signal)

    return (
        f"📊 MARKETSCOPE | {market}\n\n"
        f"Symbol: {signal['symbol']}\n"
        f"Direction: {signal['direction']}\n\n"
        f"Entry: {format_price(signal['entry'])}\n"
        f"Stop Loss: {format_price(signal['stop_loss'])}\n\n"
        f"TP1: {format_price(signal['tp1'])}\n"
        f"TP2: {format_price(signal['tp2'])}\n"
        f"TP3: {format_price(signal['tp3'])}\n\n"
        f"Risk/Reward: {signal.get('risk_reward', 2.0)}R\n"
        f"RSI: {signal.get('rsi', 'N/A')}\n\n"
        f"{score_info}\n\n"
        f"Entry validity: {validity} minutes\n"
        f"Status: PAPER ONLY\n\n"
        f"Quality Score is a technical filter, not a "
        f"verified probability of profit.\n"
        f"No automatic trading."
    )


def format_event(event):
    signal = event["signal"]
    event_type = event["type"]

    messages = {
        "ENTRY_REACHED": "🟡 ENTRY REACHED",
        "TP1": "🔵 TAKE PROFIT 1 REACHED",
        "TP2": "🔵 TAKE PROFIT 2 REACHED",
        "TP3": "🟢 WIN — TAKE PROFIT 3 REACHED",
        "STOP_LOSS": "🔴 LOSS — STOP LOSS REACHED",
        "EXPIRED": "🟠 EXPIRED — ENTRY NOT REACHED",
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

    return (
        f"📊 MARKETSCOPE | {signal['market']}\n\n"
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
# SIGNAL REGISTRATION
# =========================================================

async def publish_new_signals(application, signals, market):

    if not signals:
        logger.info("No new %s signals.", market)
        return

    for signal in signals:

        try:
            open_signals = get_open_signals(market)

            # Avoid multiple simultaneous signals
            # for the same symbol.
            already_open = any(
                item["symbol"] == signal["symbol"]
                for item in open_signals
            )

            if already_open:
                logger.info(
                    "%s already has an open %s signal.",
                    signal["symbol"],
                    market,
                )
                continue

            signal_id = register_signal(
                signal,
                market=market,
            )

            message = format_signal(signal, market)

            await broadcast(application, message)

            logger.info(
                "New %s signal registered: %s %s | ID: %s | Score: %s",
                market,
                signal["symbol"],
                signal["direction"],
                signal_id,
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

    # Only fully closed 1-minute candles.
    current_minute = pd.Timestamp.now(
        tz="UTC"
    ).floor("min")

    data = data[
        data["open_time"] < current_minute
    ]

    signal_time = pd.Timestamp(
        parse_time(signal["signal_time"])
    )

    if signal.get("last_candle_time"):
        last_time = pd.Timestamp(
            parse_time(signal["last_candle_time"])
        )
    else:
        last_time = signal_time

    data = data[
        (data["open_time"] > signal_time)
        & (data["open_time"] > last_time)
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

        # Stop processing after final status.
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
                "Could not update forex signal %s",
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

    for label in ("0-59", "60-69", "70-79", "80-89", "90-100"):
        band = bands.get(label, {})

        closed = band.get("closed", 0)
        wins = band.get("tp3", 0)
        losses = band.get("stop_loss", 0)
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
        "Real-time Crypto and Forex market analysis.\n"
        "Technical signals with defined risk levels.\n\n"
        "Commands:\n"
        "/status - Bot status\n"
        "/scan - Scan Crypto now\n"
        "/scanforex - Scan Forex now\n"
        "/testforex - Test Forex data connection\n"
        "/performance - Signal tracking statistics\n\n"
        "Signals include a technical Quality Score.\n"
        "The score is not a verified probability of profit.\n\n"
        "Signals are PAPER ONLY.\n"
        "No automatic trading."
    )


async def status_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    forex_status = (
        "Connected"
        if TWELVE_DATA_API_KEY
        else "API key missing"
    )

    await update.message.reply_text(
        "MARKETSCOPE STATUS\n\n"
        "Crypto: Enabled\n"
        "Crypto scan: Every 5 minutes\n"
        "Crypto monitoring: Every 1 minute\n\n"
        f"Forex API: {forex_status}\n"
        "Forex scan: Every 15 minutes\n"
        "Forex monitoring: Every 30 minutes\n\n"
        "Crypto pairs: BTC, ETH, SOL\n"
        "Forex pairs: EUR/USD, GBP/USD, EUR/GBP, "
        "USD/CHF, EUR/CHF\n\n"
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
        signals = await asyncio.to_thread(
            scan_market
        )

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
        logger.exception("Manual forex scan failed")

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
            "Forex API connection successful.\n\n"
            "Pair: EUR/USD\n"
            f"Latest close: {format_price(latest['close'])}\n"
            f"Candles received: {len(df)}"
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
                f"🟢 TP3 wins: {stats['tp3']}\n"
                f"🔴 Stop Loss: {stats['stop_loss']}\n"
                f"🟠 Expired: {stats['expired']}\n"
                f"🔵 Open: {stats['open']}\n"
                f"Win rate: {stats['win_rate']}%\n"
            )

        message = (
            "📊 MARKETSCOPE PERFORMANCE\n\n"
            + section("ALL MARKETS", total)
            + "\n"
            + section("CRYPTO", crypto)
            + "\n"
            + section("FOREX", forex)
            + "\n"
            + format_score_bands(total)
            + "\n\n"
            "Win rate counts only closed TP3 and "
            "Stop Loss results. Expired signals are excluded.\n"
            "TP1 and TP2 are milestones, not separate wins.\n"
            "Score bands are descriptive statistics, not "
            "proof of future profitability.\n"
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

    # Telegram commands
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

    # Automatic Crypto scanning
    application.job_queue.run_repeating(
        crypto_scan_job,
        interval=CRYPTO_SCAN_INTERVAL,
        first=10,
        name="crypto_scan",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )

    # Automatic Forex scanning
    application.job_queue.run_repeating(
        forex_scan_job,
        interval=FOREX_SCAN_INTERVAL,
        first=20,
        name="forex_scan",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )

    # Crypto candle monitoring
    application.job_queue.run_repeating(
        crypto_monitor_job,
        interval=CRYPTO_MONITOR_INTERVAL,
        first=30,
        name="crypto_monitor",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )

    # Forex monitoring is deliberately offset from
    # the 15-minute Forex scanner to reduce API bursts.
    application.job_queue.run_repeating(
        forex_monitor_job,
        interval=FOREX_MONITOR_INTERVAL,
        first=450,
        name="forex_monitor",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )

    logger.info("MarketScope starting...")
    logger.info("Database path: %s", DB_PATH)

    application.run_polling()


if __name__ == "__main__":
    main()
