
import os
import asyncio
import logging

from anthropic import Anthropic
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from signal_engine import scan_market
from forex_signal_engine import scan_forex_market


# ==================================
# CONFIGURATION
# ==================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY")

CLAUDE_MODEL = os.getenv(
    "CLAUDE_MODEL",
    "claude-3-5-sonnet-20241022"
)

CRYPTO_SCAN_INTERVAL = 300
FOREX_SCAN_INTERVAL = 900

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


# ==================================
# START
# ==================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    chat_id = update.effective_chat.id

    chat_ids = context.application.bot_data.setdefault(
        "chat_ids", set()
    )
    chat_ids.add(chat_id)

    await update.message.reply_text(
        "PRIVATE MARKET SIGNALS IS ONLINE\n\n"
        "Crypto scanning: ENABLED (5 minutes)\n"
        "Forex scanning: ENABLED (15 minutes)\n"
        "Forex instruments: 5 pairs\n"
        "Gold: NOT ENABLED\n"
        "Automatic trading: DISABLED\n"
        "Mode: PAPER ONLY\n\n"
        "Commands:\n"
        "/scan - Manual crypto scan\n"
        "/scanforex - Manual Forex scan\n"
        "/status - System status\n"
        "/testclaude - Test Claude AI\n"
        "/testforex - Test Twelve Data connection"
    )


# ==================================
# STATUS
# ==================================

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):

    forex_status = (
        "CONNECTED"
        if TWELVE_DATA_API_KEY
        else "MISSING API KEY"
    )

    await update.message.reply_text(
        "PRIVATE MARKET SIGNALS\n\n"
        "System: ONLINE\n"
        "Crypto: ENABLED - 5 minutes\n"
        f"Forex API: {forex_status}\n"
        "Forex scanning: 15 minutes\n"
        "Forex pairs: EUR/USD, GBP/USD, EUR/GBP, USD/CHF, EUR/CHF\n"
        "Gold XAU/USD: NOT ENABLED\n"
        "Automatic trading: DISABLED\n"
        "Trading mode: PAPER ONLY"
    )


# ==================================
# CRYPTO SIGNAL FORMAT
# ==================================

def format_crypto_signal(signal):

    return (
        "CRYPTO MARKET SIGNAL\n\n"
        f"Symbol: {signal.get('symbol', 'N/A')}\n"
        f"Direction: {signal.get('direction', 'N/A')}\n\n"
        f"Entry: {signal.get('entry', 'N/A')}\n"
        f"Stop Loss: {signal.get('stop_loss', 'N/A')}\n"
        f"TP1: {signal.get('tp1', 'N/A')}\n"
        f"TP2: {signal.get('tp2', 'N/A')}\n"
        f"TP3: {signal.get('tp3', 'N/A')}\n\n"
        f"Risk/Reward: {signal.get('risk_reward', 'N/A')}\n"
        f"RSI: {signal.get('rsi', 'N/A')}\n"
        "Status: PAPER ONLY"
    )


# ==================================
# FOREX SIGNAL FORMAT
# ==================================

def format_forex_signal(signal):

    return (
        "FOREX MARKET SIGNAL\n\n"
        f"Pair: {signal.get('symbol', 'N/A')}\n"
        f"Direction: {signal.get('direction', 'N/A')}\n\n"
        f"Entry: {signal.get('entry', 'N/A')}\n"
        f"Stop Loss: {signal.get('stop_loss', 'N/A')}\n"
        f"TP1: {signal.get('tp1', 'N/A')}\n"
        f"TP2: {signal.get('tp2', 'N/A')}\n"
        f"TP3: {signal.get('tp3', 'N/A')}\n\n"
        f"Risk/Reward: {signal.get('risk_reward', 'N/A')}\n"
        f"RSI: {signal.get('rsi', 'N/A')}\n"
        f"Trend 5m: {signal.get('trend_5m', 'N/A')}\n"
        f"Trend 15m: {signal.get('trend_15m', 'N/A')}\n"
        f"Time: {signal.get('time', 'N/A')}\n\n"
        "Status: PAPER ONLY\n"
        "Automatic trading: DISABLED"
    )


# ==================================
# SEND NEW SIGNALS
# ==================================

async def send_new_signals(
    application,
    signals,
    signal_type
):

    if signal_type == "crypto":
        formatter = format_crypto_signal
        state_key = "active_crypto_signals"
    else:
        formatter = format_forex_signal
        state_key = "active_forex_signals"

    active = application.bot_data.setdefault(
        state_key, set()
    )

    current = set()

    chat_ids = application.bot_data.get(
        "chat_ids", set()
    )

    for signal in signals:

        key = (
            signal.get("symbol"),
            signal.get("direction")
        )

        current.add(key)

        if key in active:
            continue

        message = formatter(signal)

        for chat_id in list(chat_ids):
            try:
                await application.bot.send_message(
                    chat_id=chat_id,
                    text=message
                )
            except Exception:
                logger.exception(
                    "Failed to send %s signal",
                    signal_type
                )

    application.bot_data[state_key] = current


# ==================================
# CRYPTO SCAN
# ==================================

async def run_crypto_scan(application):

    try:
        signals = await asyncio.to_thread(scan_market)

        if signals:
            await send_new_signals(
                application,
                signals,
                "crypto"
            )
        else:
            logger.info("No crypto signals found.")

    except Exception:
        logger.exception("Crypto scan failed")


# ==================================
# FOREX SCAN
# ==================================

async def run_forex_scan(application):

    if not TWELVE_DATA_API_KEY:
        logger.error("Twelve Data API key is missing.")
        return

    if not application.bot_data.get("chat_ids"):
        logger.info("No registered Telegram chats. Forex scan skipped.")
        return

    try:
        signals = await asyncio.to_thread(
            scan_forex_market
        )

        if signals:
            await send_new_signals(
                application,
                signals,
                "forex"
            )
        else:
            logger.info("No valid Forex signals found.")

    except Exception:
        logger.exception("Forex scan failed")


# ==================================
# AUTOMATIC CRYPTO SCANNER
# ==================================

async def automatic_crypto_scanner(application):

    logger.info("Crypto automatic scanner started.")

    while True:
        await run_crypto_scan(application)
        await asyncio.sleep(CRYPTO_SCAN_INTERVAL)


# ==================================
# AUTOMATIC FOREX SCANNER
# ==================================

async def automatic_forex_scanner(application):

    logger.info("Forex automatic scanner started.")

    # Wait before the first automatic Forex scan
    await asyncio.sleep(FOREX_SCAN_INTERVAL)

    while True:
        await run_forex_scan(application)
        await asyncio.sleep(FOREX_SCAN_INTERVAL)


# ==================================
# MANUAL CRYPTO SCAN
# ==================================

async def scan_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "Scanning BTC, ETH and SOL...\nPlease wait."
    )

    try:
        signals = await asyncio.to_thread(scan_market)

        if not signals:
            await update.message.reply_text(
                "No valid crypto signals found.\n"
                "No trade is recommended."
            )
            return

        for signal in signals:
            await update.message.reply_text(
                format_crypto_signal(signal)
            )

    except Exception:
        logger.exception("Manual crypto scan failed")

        await update.message.reply_text(
            "Crypto scan failed. Check Railway logs."
        )


# ==================================
# MANUAL FOREX SCAN
# ==================================

async def scan_forex_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    if not TWELVE_DATA_API_KEY:
        await update.message.reply_text(
            "Twelve Data API key is missing."
        )
        return

    await update.message.reply_text(
        "Scanning five Forex pairs...\n"
        "This uses up to five API credits. Please wait."
    )

    try:
        signals = await asyncio.to_thread(
            scan_forex_market
        )

        if not signals:
            await update.message.reply_text(
                "No valid Forex signals found.\n"
                "No trade is recommended."
            )
            return

        for signal in signals:
            await update.message.reply_text(
                format_forex_signal(signal)
            )

    except Exception:
        logger.exception("Manual Forex scan failed")

        await update.message.reply_text(
            "Forex scan failed. Check Railway logs."
        )


# ==================================
# TEST FOREX API
# ==================================

async def test_forex(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not TWELVE_DATA_API_KEY:
        await update.message.reply_text(
            "Twelve Data API key is missing."
        )
        return

    await update.message.reply_text(
        "Testing Twelve Data connection..."
    )

    try:
        from forex_data import get_forex_data

        df = await asyncio.to_thread(
            get_forex_data,
            "EUR/USD",
            "1min",
            250
        )

        latest = df.iloc[-1]

        await update.message.reply_text(
            "TWELVE DATA CONNECTION: SUCCESS\n\n"
            "Symbol: EUR/USD\n"
            f"Close: {latest['close']}\n"
            f"Candles received: {len(df)}"
        )

    except Exception:
        logger.exception("Twelve Data test failed")

        await update.message.reply_text(
            "Forex API test failed. Check Railway logs."
        )


# ==================================
# TEST CLAUDE
# ==================================

async def test_claude(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not claude:
        await update.message.reply_text(
            "Anthropic API key is missing."
        )
        return

    await update.message.reply_text(
        "Testing Claude API connection..."
    )

    try:
        response = await asyncio.to_thread(
            lambda: claude.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=100,
                messages=[
                    {
                        "role": "user",
                        "content": "Reply briefly: API connection working."
                    }
                ]
            )
        )

        await update.message.reply_text(
            response.content[0].text
        )

    except Exception:
        logger.exception("Claude test failed")

        await update.message.reply_text(
            "Claude API test failed. Check Railway logs."
        )


# ==================================
# INITIALIZATION
# ==================================

async def post_init(application):

    application.create_task(
        automatic_crypto_scanner(application)
    )

    application.create_task(
        automatic_forex_scanner(application)
    )

    logger.info("All scanners initialized.")


# ==================================
# MAIN
# ==================================

def main():

    if not TELEGRAM_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN is missing.")

    application = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("scan", scan_command))
    application.add_handler(CommandHandler("scanforex", scan_forex_command))
    application.add_handler(CommandHandler("testforex", test_forex))
    application.add_handler(CommandHandler("testclaude", test_claude))

    logger.info("Private Market Signals starting...")

    application.run_polling()


if __name__ == "__main__":
    main()
