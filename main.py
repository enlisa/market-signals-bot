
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

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")

claude = Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Private Market Signals is online.\n"
        "AI connection: available for testing\n"
        "Trading: DISABLED\n\n"
        "Commands:\n"
        "/status - Check system status\n"
        "/testclaude - Test Claude AI"
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ai_status = "CONFIGURED" if claude else "NOT CONFIGURED"

    await update.message.reply_text(
        "System status: ONLINE\n"
        f"Claude AI: {ai_status}\n"
        "Signal engine: Under development\n"
        "Automatic trading: DISABLED"
    )


async def test_claude(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not claude:
        await update.message.reply_text(
            "Claude API key is missing. Check Railway Variables."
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
                    "content": (
                        "Reply in English with one short sentence confirming "
                        "that the Claude API connection is working. "
                        "Do not provide financial advice."
                    ),
                }
            ],
        )

        answer = "\n".join(
            block.text for block in response.content
            if block.type == "text"
        )

        await update.message.reply_text(
            "Claude AI response:\n\n" + answer
        )

    except Exception:
        logger.exception("Claude API test failed")
        await update.message.reply_text(
            "Claude test failed. Check Railway logs and API configuration."
        )


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

    application = Application.builder().token(TELEGRAM_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("testclaude", test_claude))

    logger.info("Private Market Signals bot starting...")
    application.run_polling()


if __name__ == "__main__":
    main()
