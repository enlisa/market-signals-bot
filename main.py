
import os
import asyncio
import logging
import sqlite3

from datetime import datetime, timezone, timedelta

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
    "claude-3-5-sonnet-20241022"
)

CRYPTO_SCAN_INTERVAL = 300       # 5 minutes
FOREX_SCAN_INTERVAL = 900        # 15 minutes
CRYPTO_MONITOR_INTERVAL = 60     # 1 minute

FOREX_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "EUR/GBP",
    "USD/CHF",
    "EUR/CHF",
]

CRYPTO_SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

claude = (
    Anthropic(api_key=ANTHROPIC_API_KEY)
    if ANTHROPIC_API_KEY
    else None
)


# =========================================================
# PERSISTENT TELEGRAM SUBSCRIBERS
# =========================================================

def initialize_subscribers():
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL
            )
        """)
        connection.commit()


def save_subscriber(chat_id):
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO subscribers (chat_id, created_at)
            VALUES (?, ?)
            """,
            (
                chat_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        connection.commit()


def get_subscribers():
    with sqlite3.connect(DB_PATH) as connection:
        rows = connection.execute(
            "SELECT chat_id FROM subscribers"
        ).fetchall()

    return [row[0] for row in rows]


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    save_subscriber(chat_id)

    await update.message.reply_text(
        "MarketScope is active.\n\n"
        "Real-time market analysis and technical signals.\n"
        "Mode: PAPER ONLY\n"
        "Automatic trading: DISABLED\n\n"
        "Commands:\n"
        "/status - System status\n"
        "/scan - Scan crypto markets\n"
        "/scanforex - Scan Forex markets\n"
        "/testforex - Test Forex API\n"
        "/testclaude - Test Claude API\n"
        "/performance - Signal performance"
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "MARKETSCOPE STATUS\n\n"
        "Crypto: ENABLED\n"
        "Crypto scan interval: 5 minutes\n"
        "Crypto monitoring: 1 minute\n\n"
        "Forex: ENABLED\n"
        "Forex scan interval: 15 minutes\n"
        "Forex pairs: 5\n"
        "Gold: NOT ENABLED\n\n"
        "Signal tracking: ENABLED\n"
        "Automatic trading: DISABLED\n"
        "Mode: PAPER ONLY"
    )


# =========================================================
# SIGNAL FORMATTING
# =========================================================

def format_crypto_signal(signal):
    direction = signal["direction"]

    return (
        "MARKETSCOPE CRYPTO SIGNAL\n\n"
        f"Symbol: {signal['symbol']}\n"
        f"Direction: {direction}\n\n"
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
        f"Risk/Reward: {signal['risk_reward']}\n\n"
        f"15m trend: {signal.get('trend_15m', 'N/A')}\n"
        f"5m trend: {signal.get('trend_5m', 'N/A')}\n\n"
        "Entry validity: 15 minutes\n"
        "Status: PAPER ONLY"
    )


# =========================================================
# SIGNAL REGISTRATION AND NOTIFICATIONS
# =========================================================

def has_open_signal(symbol):
    try:
        open_signals = get_open_signals()

        return any(
            item.get("symbol") == symbol
            for item in open_signals
        )

    except Exception:
        logger.exception("Could not check existing signals")
        return False


def register_new_signals(signals, market):
    registered = []

    for signal in signals:
        symbol = signal["symbol"]

        if has_open_signal(symbol):
            logger.info(
                "Skipping %s: an open signal already exists",
                symbol,
            )
            continue

        try:
            register_signal(signal, market)
            registered.append(signal)

        except Exception:
            logger.exception(
                "Could not register signal for %s",
                symbol,
            )

    return registered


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
                "Could not send Telegram message to %s",
                chat_id,
            )


# =========================================================
# CRYPTO SCANNING
# =========================================================

async def run_crypto_scan(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Starting crypto scan")

    try:
        signals = await asyncio.to_thread(scan_market)

        if not signals:
            logger.info("No new crypto signals")
            return

        new_signals = register_new_signals(
            signals,
            "CRYPTO",
        )

        for signal in new_signals:
            await broadcast_message(
                context.application,
                format_crypto_signal(signal),
            )

    except Exception:
        logger.exception("Crypto scan failed")


# =========================================================
# FOREX SCANNING
# =========================================================

async def run_forex_scan(context: ContextTypes.DEFAULT_TYPE):
    if not TWELVE_DATA_API_KEY:
        logger.warning("Twelve Data API key is missing")
        return

    logger.info("Starting Forex scan")

    try:
        signals = await asyncio.to_thread(scan_forex_market)

        if not signals:
            logger.info("No new Forex signals")
            return

        new_signals = register_new_signals(
            signals,
            "FOREX",
        )

        for signal in new_signals:
            await broadcast_message(
                context.application,
                format_forex_signal(signal),
            )

    except Exception:
        logger.exception("Forex scan failed")


# =========================================================
# CRYPTO SIGNAL MONITORING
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

    df = df[df["open_time"] < current_minute].copy()

    return df


def process_signal_candle(signal, candle):
    candle_time = candle["open_time"]

    return update_signal(
        signal["id"],
        candle_time,
        float(candle["high"]),
        float(candle["low"]),
    )


async def run_crypto_monitor(context: ContextTypes.DEFAULT_TYPE):
    try:
        open_signals = get_open_signals()

        if not open_signals:
            return

        symbols = list({
            signal["symbol"]
            for signal in open_signals
            if signal.get("market") == "CRYPTO"
        })

        for symbol in symbols:
            candles = await asyncio.to_thread(
                get_closed_crypto_candles,
                symbol,
            )

            if candles.empty:
                continue

            symbol_signals = [
                signal for signal in open_signals
                if signal.get("symbol") == symbol
                and signal.get("market") == "CRYPTO"
            ]

            for signal in symbol_signals:
                last_time = signal.get("last_candle_time")

                if last_time:
                    last_time = datetime.fromisoformat(
                        last_time
                    )

                    if last_time.tzinfo is None:
                        last_time = last_time.replace(
                            tzinfo=timezone.utc
                        )

                    pending = candles[
                        candles["open_time"] > last_time
                    ]
                else:
                    pending = candles[
                        candles["open_time"]
                        > datetime.fromisoformat(
                            signal["signal_time"]
                        )
                    ]

                for _, candle in pending.iterrows():
                    event = await asyncio.to_thread(
                        process_signal_candle,
                        signal,
                        candle,
                    )

                    if event:
                        await broadcast_message(
                            context.application,
                            (
                                "MARKETSCOPE SIGNAL UPDATE\n\n"
                                f"Symbol: {symbol}\n"
                                f"Event: {event}\n"
                                "Mode: PAPER ONLY"
                            ),
                        )

    except Exception:
        logger.exception("Crypto monitoring failed")


# =========================================================
# MANUAL COMMANDS
# =========================================================

async def manual_crypto_scan(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "Starting crypto scan..."
    )

    try:
        signals = await asyncio.to_thread(scan_market)

        if not signals:
            await update.message.reply_text(
                "No crypto signals found."
            )
            return

        new_signals = register_new_signals(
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
        logger.exception("Manual crypto scan failed")
        await update.message.reply_text(
            f"Crypto scan error: {error}"
        )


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

        new_signals = register_new_signals(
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

        last_price = float(df.iloc[-1]["close"])

        await update.message.reply_text(
            "Forex API connection successful.\n\n"
            f"EUR/USD latest price: {last_price}"
        )

    except Exception as error:
        logger.exception("Forex API test failed")
        await update.message.reply_text(
            f"Forex API error: {error}"
        )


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
                        "content": "Reply with: MarketScope Claude test successful."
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
# PERFORMANCE COMMAND
# =========================================================

async def performance(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    try:
        stats = await asyncio.to_thread(
            get_performance
        )

        if not stats:
            await update.message.reply_text(
                "No performance data available yet."
            )
            return

        message = (
            "MARKETSCOPE PERFORMANCE\n\n"
            f"Total signals: {stats.get('total', 0)}\n"
            f"TP3 wins: {stats.get('wins', 0)}\n"
            f"Stop losses: {stats.get('losses', 0)}\n"
            f"Expired: {stats.get('expired', 0)}\n"
            f"Win rate: {stats.get('win_rate', 0)}%\n\n"
            "Note: A win is counted only when TP3 is reached.\n"
            "Results are simulated tracking, not verified live execution."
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
    initialize_subscribers()

    logger.info("MarketScope initialized")

    application.job_queue.run_repeating(
        run_crypto_scan,
        interval=CRYPTO_SCAN_INTERVAL,
        first=10,
        name="crypto_scan",
    )

    application.job_queue.run_repeating(
        run_forex_scan,
        interval=FOREX_SCAN_INTERVAL,
        first=30,
        name="forex_scan",
    )

    application.job_queue.run_repeating(
        run_crypto_monitor,
        interval=CRYPTO_MONITOR_INTERVAL,
        first=60,
        name="crypto_monitor",
    )

    logger.info("Scheduled jobs registered")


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

    logger.info("Starting MarketScope bot")

    application.run_polling()


if __name__ == "__main__":
    main()
