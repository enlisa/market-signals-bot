
import os
import logging
import asyncio

from anthropic import Anthropic
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from signal_engine import scan_market


# LOGGING
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)


# ENVIRONMENT VARIABLES
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-5")

claude = (
    Anthropic(api_key=ANTHROPIC_API_KEY)
    if ANTHROPIC_API_KEY
    else None
)

scan_lock = asyncio.Lock()


# START COMMAND
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "PRIVATE MARKET SIGNALS\n\n"
        "System: Online\n"
        "AI: Claude\n"
        "Markets: BTC, ETH, SOL\n"
        "Trading: Disabled\n\n"
        "Commands:\n"
        "/status - System status\n"
        "/testclaude - Test Claude AI\n"
        "/scan - Scan the crypto market"
    )


# STATUS COMMAND
async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ai_status = "CONNECTED" if claude else "NOT CONFIGURED"

    await update.message.reply_text(
        "SYSTEM STATUS\n\n"
        "Telegram: Online\n"
        f"Claude AI: {ai_status}\n"
        "Signal engine: Connected\n"
        "Markets: BTC, ETH, SOL\n"
        "Trading: DISABLED\n"
        "Mode: PAPER ONLY"
    )


# CLAUDE TEST COMMAND
async def test_claude(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not claude:
        await update.message.reply_text(
            "Claude API key is missing. Check Railway variables."
        )
        return

    await update.message.reply_text("Testing Claude AI...")

    try:
        response = await asyncio.to_thread(
            claude.messages.create,
            model=CLAUDE_MODEL,
            max_tokens=120,
            messages=[
                {
                    "role": "user",
                    "content": "Reply briefly: Claude API connection is working."
                }
            ],
        )

        answer = "\n".join(
            block.text
            for block in response.content
            if block.type == "text"
        )

        await update.message.reply_text(
            "Claude AI response:\n\n" + answer
        )

    except Exception:
        logger.exception("Claude API test failed")
        await update.message.reply_text(
            "Claude test failed. Check Railway logs."
        )


# MARKET SCAN COMMAND
async def scan(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if scan_lock.locked():
        await update.message.reply_text(
            "A market scan is already running. Please wait."
        )
        return

    await update.message.reply_text(
        "Scanning BTC, ETH and SOL...\n"
        "Please wait."
    )

    async with scan_lock:
        try:
            signals = await asyncio.to_thread(scan_market)

            if not signals:
                await update.message.reply_text(
                    "No valid signals found.\n"
                    "No trade is recommended."
                )
                return

            for signal in signals:
                message = (
                    "PRIVATE MARKET SIGNAL\n\n"
                    f"Symbol: {signal['symbol']}\n"
                    f"Direction: {signal['direction']}\n"
                    f"Entry: {signal['entry']}\n"
                    f"Stop Loss: {signal['stop_loss']}\n"
                    f"TP1: {signal['tp1']}\n"
                    f"TP2: {signal['tp2']}\n"
                    f"TP3: {signal['tp3']}\n"
                    f"Risk/Reward: {signal['risk_reward']}\n"
                    f"RSI: {signal['rsi']}\n"
                    f"ATR: {signal['atr']}\n"
                    f"Time: {signal['time']}\n"
                    f"Status: {signal['status']}\n\n"
                    "Analysis only.\n"
                    "Manual execution only.\n"
                    "Automatic trading: DISABLED"
                )

                await update.message.reply_text(message)

        except Exception:
            logger.exception("Market scan failed")

            await update.message.reply_text(
                "Market scan failed.\n"
                "Check Railway deployment logs."
            )


# MAIN APPLICATION
def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing.")

    application = Application.builder().token(
        TELEGRAM_TOKEN
    ).build()

    application.add_handler(
        CommandHandler("start", start)
    )

    application.add_handler(
        CommandHandler("status", status)
    )

    application.add_handler(
        CommandHandler("testclaude", test_claude)
    )

    application.add_handler(
        CommandHandler("scan", scan)
    )

    logger.info("Private Market Signals bot starting...")

    application.run_polling()


if __name__ == "__main__":
    main()
