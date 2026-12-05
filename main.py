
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
from forex_data import get_forex_data


# ==============================
# CONFIGURATION
# ==============================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY")

CLAUDE_MODEL = os.getenv(
    "CLAUDE_MODEL",
    "claude-3-5-sonnet-20241022"
)

CRYPTO_SCAN_INTERVAL = 300       # 5 minutes
FOREX_SCAN_INTERVAL = 900        # 15 minutes (future integration)

FOREX_TEST_SYMBOL = "EUR/USD"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)


# ==============================
# CLAUDE CLIENT
# ==============================

claude = (
    Anthropic(api_key=ANTHROPIC_API_KEY)
    if ANTHROPIC_API_KEY
    else None
)


# ==============================
# START COMMAND
# ==============================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    chat_id = update.effective_chat.id

    chat_ids = context.application.bot_data.setdefault(
        "chat_ids", set()
    )

    chat_ids.add(chat_id)

    message = (
        "Private Market Signals is online.\n\n"
        "Automatic crypto scanning: ENABLED\n"
        "Crypto scan interval: 5 minutes\n"
        "Forex data connection: READY FOR TESTING\n"
        "Forex automatic signals: NOT ENABLED YET\n"
        "Automatic trading: DISABLED\n"
        "Trading mode: PAPER ONLY\n\n"
        "Commands:\n"
        "/scan - Manual crypto market scan\n"
        "/status - System status\n"
        "/testclaude - Test Claude AI\n"
        "/testforex - Test Twelve Data connection"
    )

    await update.message.reply_text(message)


# ==============================
# STATUS COMMAND
# ==============================

async def status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    message = (
        "PRIVATE MARKET SIGNALS\n\n"
        "System: ONLINE\n"
        "Crypto scanning: ENABLED\n"
        "Crypto interval: 5 minutes\n"
        "Forex API: CONFIGURED"
        if TWELVE_DATA_API_KEY
        else "Forex API: NOT CONFIGURED"
    )

    message += (
        "\nForex automatic signals: NOT ENABLED\n"
        "Forex planned interval: 15 minutes\n"
        "Gold XAU/USD: NOT ENABLED\n"
        "Automatic trading: DISABLED\n"
        "Trading mode: PAPER ONLY"
    )

    await update.message.reply_text(message)


# ==============================
# FORMAT CRYPTO SIGNAL
# ==============================

def format_signal(signal):

    return (
        f"MARKET SIGNAL\n\n"
        f"Symbol: {signal.get('symbol', 'N/A')}\n"
        f"Direction: {signal.get('direction', 'N/A')}\n\n"
        f"Entry: {signal.get('entry', 'N/A')}\n"
        f"Stop Loss: {signal.get('stop_loss', 'N/A')}\n\n"
        f"TP1: {signal.get('tp1', 'N/A')}\n"
        f"TP2: {signal.get('tp2', 'N/A')}\n"
        f"TP3: {signal.get('tp3', 'N/A')}\n\n"
        f"Risk/Reward: {signal.get('risk_reward', 'N/A')}\n"
        f"RSI: {signal.get('rsi', 'N/A')}\n"
        f"Status: PAPER ONLY\n"
        f"Automatic execution: DISABLED"
    )


# ==============================
# CRYPTO SCANNER
# ==============================

async def run_crypto_scan(application):

    try:
        signals = await asyncio.to_thread(scan_market)

        if not signals:
            logger.info("No valid crypto signals found.")
            return

        active = application.bot_data.setdefault(
            "active_signals", {}
        )

        current_signals = {}

        chat_ids = application.bot_data.get(
            "chat_ids", set()
        )

        for signal in signals:

            key = (
                signal.get("symbol"),
                signal.get("direction")
            )

            current_signals[key] = True

            if key in active:
                continue

            message = format_signal(signal)

            for chat_id in list(chat_ids):
                try:
                    await application.bot.send_message(
                        chat_id=chat_id,
                        text=message
                    )
                except Exception:
                    logger.exception(
                        "Could not send signal to chat %s",
                        chat_id
                    )

        application.bot_data["active_signals"] = (
            current_signals
        )

    except Exception:
        logger.exception("Crypto scanning error")


# ==============================
# AUTOMATIC CRYPTO SCANNER
# ==============================

async def automatic_scanner(application):

    logger.info("Automatic crypto scanner started.")

    while True:

        await run_crypto_scan(application)

        await asyncio.sleep(CRYPTO_SCAN_INTERVAL)


# ==============================
# MANUAL CRYPTO SCAN
# ==============================

async def scan_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    await update.message.reply_text(
        "Scanning BTC, ETH and SOL...\nPlease wait."
    )

    try:
        signals = await asyncio.to_thread(scan_market)

        if not signals:
            await update.message.reply_text(
                "No valid signals found.\n"
                "No trade is recommended."
            )
            return

        for signal in signals:
            await update.message.reply_text(
                format_signal(signal)
            )

    except Exception:
        logger.exception("Manual scan failed")

        await update.message.reply_text(
            "Market scan failed. Check system logs."
        )


# ==============================
# TEST FOREX API
# ==============================

async def test_forex(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    if not TWELVE_DATA_API_KEY:
        await update.message.reply_text(
            "Twelve Data API key is missing.\n"
            "Check TWELVE_DATA_API_KEY in Railway Variables."
        )
        return

    await update.message.reply_text(
        "Testing Twelve Data connection for EUR/USD...\n"
        "Please wait."
    )

    try:
        df = await asyncio.to_thread(
            get_forex_data,
            FOREX_TEST_SYMBOL,
            "1min",
            250
        )

        if df is None or df.empty:
            await update.message.reply_text(
                "No Forex data received."
            )
            return

        latest = df.iloc[-1]

        message = (
            "TWELVE DATA CONNECTION: SUCCESS\n\n"
            "Symbol: EUR/USD\n"
            f"Latest candle: {latest['open_time']}\n"
            f"Open: {latest['open']}\n"
            f"High: {latest['high']}\n"
            f"Low: {latest['low']}\n"
            f"Close: {latest['close']}\n\n"
            f"Candles received: {len(df)}\n"
            "Automatic Forex signals: NOT ENABLED YET\n"
            "Trading: PAPER ONLY"
        )

        await update.message.reply_text(message)

    except Exception as error:

        logger.exception("Forex API test failed")

        await update.message.reply_text(
            "FOREX API TEST FAILED\n\n"
            f"Error: {str(error)[:700]}"
        )


# ==============================
# TEST CLAUDE
# ==============================

async def test_claude(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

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

        answer = response.content[0].text

        await update.message.reply_text(answer)

    except Exception:
        logger.exception("Claude API test failed")

        await update.message.reply_text(
            "Claude API test failed. Check Railway logs."
        )


# ==============================
# POST INITIALIZATION
# ==============================

async def post_init(application):

    application.create_task(
        automatic_scanner(application)
    )

    logger.info("Application initialized.")


# ==============================
# MAIN
# ==============================

def main():

    if not TELEGRAM_TOKEN:
        raise ValueError(
            "TELEGRAM_BOT_TOKEN is missing."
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
        CommandHandler("scan", scan_command)
    )

    application.add_handler(
        CommandHandler("testclaude", test_claude)
    )

    application.add_handler(
        CommandHandler("testforex", test_forex)
    )

    logger.info("Private Market Signals starting...")

    application.run_polling()


if __name__ == "__main__":
    main()
