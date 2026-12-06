
import os
import asyncio
import logging
import sqlite3

from datetime import datetime, timezone

from anthropic import Anthropic
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from signal_engine import scan_market
from forex_signal_engine import scan_forex_market

from signal_tracker import (
    DB_PATH,
    initialize_tracker,
    register_signal,
    get_open_signals,
    update_signal,
    get_performance,
)

from market_data import get_market_data
from forex_data import get_forex_data


# =========================================================
# CONFIGURATION
# =========================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY")

CLAUDE_MODEL = os.getenv(
    "CLAUDE_MODEL",
    "claude-3-5-sonnet-20241022",
)

CRYPTO_SCAN_INTERVAL = 300
CRYPTO_MONITOR_INTERVAL = 60

FOREX_SCAN_INTERVAL = 1800
FOREX_MONITOR_INTERVAL = 900

CRYPTO_SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
]

FOREX_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "EUR/GBP",
    "USD/CHF",
    "EUR/CHF",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger("MarketScope")

claude = (
    Anthropic(api_key=ANTHROPIC_API_KEY)
    if ANTHROPIC_API_KEY
    else None
)


# =========================================================
# DATABASE: TELEGRAM SUBSCRIBERS
# =========================================================

def initialize_subscribers():
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL
            )
        """)
        db.commit()


def save_subscriber(chat_id):
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        db.execute("""
            INSERT OR IGNORE INTO subscribers (
                chat_id,
                created_at
            )
            VALUES (?, ?)
        """, (
            chat_id,
            datetime.now(timezone.utc).isoformat(),
        ))
        db.commit()


def get_subscribers():
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        rows = db.execute("""
            SELECT chat_id
            FROM subscribers
        """).fetchall()

    return [row[0] for row in rows]


# =========================================================
# TELEGRAM NOTIFICATIONS
# =========================================================

async def broadcast_message(application, message):
    chat_ids = get_subscribers()

    for chat_id in chat_ids:
        try:
            await application.bot.send_message(
                chat_id=chat_id,
                text=message,
            )

        except Exception:
            logger.exception(
                "Telegram delivery failed for chat %s",
                chat_id,
            )


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update.effective_chat.id

    save_subscriber(chat_id)

    await update.message.reply_text(
        "MARKETSCOPE\n\n"
        "Market analysis and technical signals.\n\n"
        "System: ACTIVE\n"
        "Trading mode: PAPER ONLY\n"
        "Automatic trading: DISABLED\n\n"
        "COMMANDS\n"
        "/status - System status\n"
        "/scan - Scan Crypto\n"
        "/scanforex - Scan Forex\n"
        "/testforex - Test Forex API\n"
        "/testclaude - Test Claude API\n"
        "/performance - Signal statistics"
    )


async def status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "MARKETSCOPE STATUS\n\n"
        "CRYPTO\n"
        "Pairs: BTC, ETH, SOL\n"
        "Scanning: Every 5 minutes\n"
        "Monitoring: Every 1 minute\n\n"
        "FOREX\n"
        "Pairs: 5\n"
        "Scanning: Every 30 minutes\n"
        "Monitoring: Every 15 minutes\n\n"
        "Signal tracking: ENABLED\n"
        "Database: SQLite\n"
        "Automatic trading: DISABLED\n"
        "Mode: PAPER ONLY"
    )


# =========================================================
# SIGNAL FORMATTING
# =========================================================

def format_crypto_signal(signal):
    return (
        "MARKETSCOPE CRYPTO SIGNAL\n\n"
        f"Symbol: {signal['symbol']}\n"
        f"Direction: {signal['direction']}\n\n"
        f"Entry: {signal['entry']}\n"
        f"Stop Loss: {signal['stop_loss']}\n\n"
        f"TP1: {signal['tp1']}\n"
        f"TP2: {signal['tp2']}\n"
        f"TP3: {signal['tp3']}\n\n"
        f"RSI: {signal['rsi']}\n"
        f"Risk/Reward: {signal['risk_reward']}\n\n"
        "Entry validity: 15 minutes\n"
        "Status: PAPER ONLY"
    )


def format_forex_signal(signal):
    return (
        "MARKETSCOPE FOREX SIGNAL\n\n"
        f"Pair: {signal['symbol']}\n"
        f"Direction: {signal['direction']}\n\n"
        f"Entry: {signal['entry']}\n"
        f"Stop Loss: {signal['stop_loss']}\n\n"
        f"TP1: {signal['tp1']}\n"
        f"TP2: {signal['tp2']}\n"
        f"TP3: {signal['tp3']}\n\n"
        f"RSI: {signal['rsi']}\n"
        f"Risk/Reward: {signal['risk_reward']}\n"
        f"15m trend: {signal.get('trend_15m', 'N/A')}\n"
        f"5m trend: {signal.get('trend_5m', 'N/A')}\n\n"
        "Entry validity: 15 minutes\n"
        "Status: PAPER ONLY"
    )


# =========================================================
# SIGNAL REGISTRATION
# =========================================================

def has_open_signal(symbol, market):
    open_signals = get_open_signals(market)

    return any(
        item["symbol"] == symbol
        for item in open_signals
    )


def register_new_signals(signals, market):
    registered = []

    for signal in signals:
        symbol = signal["symbol"]

        try:
            if has_open_signal(symbol, market):
                logger.info(
                    "Skipping %s: an open %s signal already exists",
                    symbol,
                    market,
                )
                continue

            signal_id = register_signal(
                signal,
                market,
            )

            if signal_id:
                registered.append(signal)

                logger.info(
                    "Registered %s signal for %s: ID %s",
                    market,
                    symbol,
                    signal_id,
                )

        except Exception:
            logger.exception(
                "Signal registration failed for %s",
                symbol,
            )

    return registered


# =========================================================
# CRYPTO SCANNER
# =========================================================

async def run_crypto_scan(
    context: ContextTypes.DEFAULT_TYPE,
):
    logger.info("Starting scheduled Crypto scan")

    try:
        signals = await asyncio.to_thread(
            scan_market
        )

        if not signals:
            logger.info("No Crypto signals found")
            return

        new_signals = await asyncio.to_thread(
            register_new_signals,
            signals,
            "CRYPTO",
        )

        for signal in new_signals:
            await broadcast_message(
                context.application,
                format_crypto_signal(signal),
            )

    except Exception:
        logger.exception("Scheduled Crypto scan failed")


# =========================================================
# FOREX SCANNER
# =========================================================

async def run_forex_scan(
    context: ContextTypes.DEFAULT_TYPE,
):
    if not TWELVE_DATA_API_KEY:
        logger.warning("Twelve Data API key is missing")
        return

    logger.info("Starting scheduled Forex scan")

    try:
        signals = await asyncio.to_thread(
            scan_forex_market
        )

        if not signals:
            logger.info("No Forex signals found")
            return

        new_signals = await asyncio.to_thread(
            register_new_signals,
            signals,
            "FOREX",
        )

        for signal in new_signals:
            await broadcast_message(
                context.application,
                format_forex_signal(signal),
            )

    except Exception:
        logger.exception("Scheduled Forex scan failed")


# =========================================================
# CANDLE PROCESSING
# =========================================================

def process_candle_for_signal(signal, candle):
    return update_signal(
        signal["id"],
        float(candle["high"]),
        float(candle["low"]),
        candle["open_time"],
    )


def notify_signal_events(application, symbol, events):
    return broadcast_signal_events(
        application,
        symbol,
        events,
    )


async def broadcast_signal_events(
    application,
    symbol,
    events,
):
    for event in events:
        event_type = event["type"]

        messages = {
            "ENTRY_REACHED": "ENTRY REACHED",
            "TP1": "TAKE PROFIT 1 REACHED",
            "TP2": "TAKE PROFIT 2 REACHED",
            "TP3": "TAKE PROFIT 3 REACHED - SIGNAL CLOSED",
            "STOP_LOSS": "STOP LOSS REACHED - SIGNAL CLOSED",
            "EXPIRED": "ENTRY NOT REACHED - SIGNAL EXPIRED",
        }

        description = messages.get(
            event_type,
            event_type,
        )

        await broadcast_message(
            application,
            (
                "MARKETSCOPE SIGNAL UPDATE\n\n"
                f"Symbol: {symbol}\n"
                f"Event: {description}\n\n"
                "Mode: PAPER ONLY"
            ),
        )


# =========================================================
# CRYPTO MONITOR
# =========================================================

def get_closed_crypto_candles(symbol):
    df = get_market_data(
        symbol=symbol,
        interval="1m",
        limit=1000,
    )

    if df.empty:
        return df

    current_minute = datetime.now(
        timezone.utc
    ).replace(second=0, microsecond=0)

    df = df[
        df["open_time"] < current_minute
    ].copy()

    return df.sort_values("open_time")


async def run_crypto_monitor(
    context: ContextTypes.DEFAULT_TYPE,
):
    try:
        open_signals = await asyncio.to_thread(
            get_open_signals,
            "CRYPTO",
        )

        if not open_signals:
            return

        symbols = {
            signal["symbol"]
            for signal in open_signals
        }

        for symbol in symbols:
            candles = await asyncio.to_thread(
                get_closed_crypto_candles,
                symbol,
            )

            if candles.empty:
                continue

            symbol_signals = [
                signal for signal in open_signals
                if signal["symbol"] == symbol
            ]

            for signal in symbol_signals:
                last_time = signal.get(
                    "last_candle_time"
                )

                if last_time:
                    last_time = datetime.fromisoformat(
                        last_time.replace("Z", "+00:00")
                    )

                    if last_time.tzinfo is None:
                        last_time = last_time.replace(
                            tzinfo=timezone.utc
                        )

                    pending_candles = candles[
                        candles["open_time"] > last_time
                    ]

                else:
                    signal_time = datetime.fromisoformat(
                        signal["signal_time"].replace(
                            "Z",
                            "+00:00",
                        )
                    )

                    if signal_time.tzinfo is None:
                        signal_time = signal_time.replace(
                            tzinfo=timezone.utc
                        )

                    pending_candles = candles[
                        candles["open_time"] > signal_time
                    ]

                for _, candle in pending_candles.iterrows():
                    events = await asyncio.to_thread(
                        process_candle_for_signal,
                        signal,
                        candle,
                    )

                    if events:
                        await broadcast_signal_events(
                            context.application,
                            symbol,
                            events,
                        )

                    if any(
                        event["type"] in (
                            "STOP_LOSS",
                            "TP3",
                            "EXPIRED",
                        )
                        for event in events
                    ):
                        break

    except Exception:
        logger.exception("Crypto monitoring failed")


# =========================================================
# FOREX MONITOR
# =========================================================

def get_closed_forex_candles(symbol):
    df = get_forex_data(
        symbol=symbol,
        interval="1min",
        outputsize=5000,
    )

    if df.empty:
        return df

    current_minute = datetime.now(
        timezone.utc
    ).replace(second=0, microsecond=0)

    df = df[
        df["open_time"] < current_minute
    ].copy()

    return df.sort_values("open_time")


async def run_forex_monitor(
    context: ContextTypes.DEFAULT_TYPE,
):
    if not TWELVE_DATA_API_KEY:
        return

    try:
        open_signals = await asyncio.to_thread(
            get_open_signals,
            "FOREX",
        )

        if not open_signals:
            return

        symbols = {
            signal["symbol"]
            for signal in open_signals
        }

        for symbol in symbols:
            candles = await asyncio.to_thread(
                get_closed_forex_candles,
                symbol,
            )

            if candles.empty:
                continue

            symbol_signals = [
                signal for signal in open_signals
                if signal["symbol"] == symbol
            ]

            for signal in symbol_signals:
                last_time = signal.get(
                    "last_candle_time"
                )

                if last_time:
                    last_time = datetime.fromisoformat(
                        last_time.replace("Z", "+00:00")
                    )

                    if last_time.tzinfo is None:
                        last_time = last_time.replace(
                            tzinfo=timezone.utc
                        )

                    pending_candles = candles[
                        candles["open_time"] > last_time
                    ]

                else:
                    signal_time = datetime.fromisoformat(
                        signal["signal_time"].replace(
                            "Z",
                            "+00:00",
                        )
                    )

                    if signal_time.tzinfo is None:
                        signal_time = signal_time.replace(
                            tzinfo=timezone.utc
                        )

                    pending_candles = candles[
                        candles["open_time"] > signal_time
                    ]

                for _, candle in pending_candles.iterrows():
                    events = await asyncio.to_thread(
                        process_candle_for_signal,
                        signal,
                        candle,
                    )

                    if events:
                        await broadcast_signal_events(
                            context.application,
                            symbol,
                            events,
                        )

                    if any(
                        event["type"] in (
                            "STOP_LOSS",
                            "TP3",
                            "EXPIRED",
                        )
                        for event in events
                    ):
                        break

    except Exception:
        logger.exception("Forex monitoring failed")


# =========================================================
# MANUAL CRYPTO SCAN
# =========================================================

async def manual_crypto_scan(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "Starting Crypto scan..."
    )

    try:
        signals = await asyncio.to_thread(
            scan_market
        )

        if not signals:
            await update.message.reply_text(
                "No Crypto signals found."
            )
            return

        new_signals = await asyncio.to_thread(
            register_new_signals,
            signals,
            "CRYPTO",
        )

        if not new_signals:
            await update.message.reply_text(
                "No new signals. Existing open signals were skipped."
            )
            return

        for signal in new_signals:
            await update.message.reply_text(
                format_crypto_signal(signal)
            )

    except Exception as error:
        logger.exception("Manual Crypto scan failed")

        await update.message.reply_text(
            f"Crypto scan error: {error}"
        )


# =========================================================
# MANUAL FOREX SCAN
# =========================================================

async def manual_forex_scan(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not TWELVE_DATA_API_KEY:
        await update.message.reply_text(
            "Twelve Data API key is missing."
        )
        return

    await update.message.reply_text(
        "Starting Forex scan..."
    )

    try:
        signals = await asyncio.to_thread(
            scan_forex_market
        )

        if not signals:
            await update.message.reply_text(
                "No Forex signals found."
            )
            return

        new_signals = await asyncio.to_thread(
            register_new_signals,
            signals,
            "FOREX",
        )

        if not new_signals:
            await update.message.reply_text(
                "No new signals. Existing open signals were skipped."
            )
            return

        for signal in new_signals:
            await update.message.reply_text(
                format_forex_signal(signal)
            )

    except Exception as error:
        logger.exception("Manual Forex scan failed")

        await update.message.reply_text(
            f"Forex scan error: {error}"
        )


# =========================================================
# FOREX API TEST
# =========================================================

async def test_forex(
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
                "Forex API returned no data."
            )
            return

        price = float(df.iloc[-1]["close"])

        await update.message.reply_text(
            "Forex API connection successful.\n\n"
            f"EUR/USD latest price: {price}"
        )

    except Exception as error:
        logger.exception("Forex API test failed")

        await update.message.reply_text(
            f"Forex API error: {error}"
        )


# =========================================================
# CLAUDE API TEST
# =========================================================

async def test_claude(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not claude:
        await update.message.reply_text(
            "Anthropic API key is missing."
        )
        return

    try:
        response = await asyncio.to_thread(
            lambda: claude.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=100,
                messages=[
                    {
                        "role": "user",
                        "content": (
                            "Reply with: "
                            "MarketScope Claude test successful."
                        ),
                    }
                ],
            )
        )

        await update.message.reply_text(
            response.content[0].text
        )

    except Exception as error:
        logger.exception("Claude API test failed")

        await update.message.reply_text(
            f"Claude API error: {error}"
        )


# =========================================================
# PERFORMANCE
# =========================================================

async def performance(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    try:
        stats = await asyncio.to_thread(
            get_performance
        )

        message = (
            "MARKETSCOPE PERFORMANCE\n\n"
            f"Closed signals: {stats['closed']}\n"
            f"TP3 wins: {stats['tp3']}\n"
            f"Stop losses: {stats['stop_loss']}\n"
            f"Expired before entry: {stats['expired']}\n"
            f"Open signals: {stats['open']}\n"
            f"Win rate: {stats['win_rate']}%\n\n"
            "A win is counted only when TP3 is reached.\n"
            "Results are simulated, not verified live execution."
        )

        await update.message.reply_text(message)

    except Exception as error:
        logger.exception("Performance request failed")

        await update.message.reply_text(
            f"Performance error: {error}"
        )


# =========================================================
# STARTUP
# =========================================================

async def post_init(application: Application):
    initialize_tracker()
    initialize_subscribers()

    if application.job_queue is None:
        raise RuntimeError(
            "JobQueue is unavailable. "
            "Install python-telegram-bot[job-queue]."
        )

    application.job_queue.run_repeating(
        run_crypto_scan,
        interval=CRYPTO_SCAN_INTERVAL,
        first=10,
        name="crypto_scan",
    )

    application.job_queue.run_repeating(
        run_crypto_monitor,
        interval=CRYPTO_MONITOR_INTERVAL,
        first=60,
        name="crypto_monitor",
    )

    application.job_queue.run_repeating(
        run_forex_scan,
        interval=FOREX_SCAN_INTERVAL,
        first=30,
        name="forex_scan",
    )

    application.job_queue.run_repeating(
        run_forex_monitor,
        interval=FOREX_MONITOR_INTERVAL,
        first=120,
        name="forex_monitor",
    )

    logger.info("MarketScope scheduled jobs initialized")


# =========================================================
# MAIN
# =========================================================

def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing"
        )

    application = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start)
    )

    application.add_handler(
        CommandHandler("status", status)
    )

    application.add_handler(
        CommandHandler("scan", manual_crypto_scan)
    )

    application.add_handler(
        CommandHandler("scanforex", manual_forex_scan)
    )

    application.add_handler(
        CommandHandler("testforex", test_forex)
    )

    application.add_handler(
        CommandHandler("testclaude", test_claude)
    )

    application.add_handler(
        CommandHandler("performance", performance)
    )

    logger.info("Starting MarketScope")

    application.run_polling()


if __name__ == "__main__":
    main()
