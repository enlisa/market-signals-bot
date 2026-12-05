import os
import logging
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Market Signals Bot is online.\n"
        "System: Crypto + Forex\n"
        "Mode: Analysis only\n"
        "Automatic trading: Disabled\n\n"
        "Use /status to check the system."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Bot status: ONLINE\n"
        "Signal engine: Under development\n"
        "Automatic trading: DISABLED"
    )


def main():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("status", status))

    logging.info("Market Signals Bot starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
