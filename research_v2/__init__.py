"""
MarketScope Strategy V2: isolated historical research.

PAPER TRADING / OFFLINE ANALYSIS ONLY. The ONE exception is
research_v2.telegram_v2 (standard library only), which the bot's
preview_v2 module imports for its publication gate. Nothing else in this
package is imported by the bot, opens the live database, talks to Railway, Binance or Telegram, or
changes any V1 parameter. It reads an exported zip/CSV and (optionally) a
folder of candle CSVs, and writes reports into a NEW folder.
"""

__all__ = ["rmodel", "loader", "metrics", "stats", "costs", "experiments",
           "regime", "entry_models", "prereg", "report"]
