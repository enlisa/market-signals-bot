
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


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
CLAUDE_MODEL = os.getenv(
    "CLAUDE_MODEL",
    "claude-3-5-sonnet-20241022"
)

claude = (
    Anthropic(api_key=ANTHROPIC_API_KEY)
    if ANTHROPIC_API_KEY
    else None
)

SCAN_INTERVAL = 300  # 5 minutes


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    context.application.bot_data.setdefault("chat_ids", set()).add(chat_id)

    await update.message.reply_text(
        "Private Market Signals is online.\n"
        "Automatic market scanning: ENABLED\n"
        "Scan interval: 5 minutes\n"
        "Automatic trading: DISABLED\n\n"
        "Commands:\n"
        "/scan - Manual market scan\n"
        "/status - System status\n"
        "/testclaude - Test Claude AI"
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "System status: ONLINE\n"
        "Claude AI: " + ("CONNECTED" if claude else "NOT CONFIGURED") + "\n"
        "Automatic scanning: ENABLED\n"
        "Scan interval: 5 minutes\n"
        "Automatic trading: DISABLED\n"
        "Mode: PAPER ONLY"
    )


def format_signal(signal):
    return (
        "PRIVATE MARKET SIGNAL\n\n"
        f"Pair: {signal['symbol']}\n"
        f"Direction: {signal['direction']}\n"
        f"Entry: {signal['entry']}\n"
        f"Stop Loss: {signal['stop_loss']}\n\n"
        f"Take Profit 1: {signal['tp1']}\n"
        f"Take Profit 2: {signal['tp2']}\n"
        f"Take Profit 3: {signal['tp3']}\n\n"
        f"Risk/Reward: {signal['risk_reward']}\n"
        f"RSI: {signal['rsi']}\n"
        f"ATR: {signal['atr']}\n"
        f"Time: {signal['time']}\n\n"
        "Status: PAPER ONLY\n"
        "Automatic trading: DISABLED"
    )


async def run_scan(application):
    try:
        signals = await asyncio.to_thread(scan_market)

        if not signals:
            logger.info("No valid signals found.")
            return

        chat_ids = application.bot_data.get("chat_ids", set())

        if not chat_ids:
            logger.info("No registered Telegram chats.")
            return

        active = application.bot_data.setdefault(
            "active_signals", {}
        )

        current_signals = {}

        for signal in signals:
            symbol = signal["symbol"]
            direction = signal["direction"]
            key = f"{symbol}_{direction}"

            current_signals[key] = signal

            # Avoid sending the same direction repeatedly.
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

            active[key] = True

        # Allow a signal to be sent again if it disappears
        # and later becomes valid again.
        application.bot_data["active_signals"] = current_signals

    except Exception:
        logger.exception("Automatic market scan failed.")


async def automatic_scanner(application):
    await asyncio.sleep(20)

    while True:
        if application.bot_data.get("chat_ids"):
            logger.info("Starting automatic market scan.")
            await run_scan(application)

        await asyncio.sleep(SCAN_INTERVAL)


async def scan_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    context.application.bot_data.setdefault(
        "chat_ids", set()
    ).add(update.effective_chat.id)

    await update.message.reply_text(
        "Scanning BTC, ETH and SOL...\nPlease wait."
    )

    await run_scan(context.application)

    await update.message.reply_text(
        "Manual scan completed."
    )


async def test_claude(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not claude:
        await update.message.reply_text(
            "Claude API key is not configured."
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
        logger.exception("Claude API test failed.")
        await update.message.reply_text(
            "Claude test failed. Check Railway logs."
        )


async def post_init(application):
    application.create_task(
        automatic_scanner(application)
    )


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError(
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

    logger.info("Private Market Signals bot started.")
    application.run_polling()


if __name__ == "__main__":
    main()
