"""
Telegram message for a 15M-ONLY signal (new file; LEGACY messages in
notifications.py are untouched).

The message states the timeframe, the FIXED entry price, SL, TP1-TP3, the
creation time and the validity deadline, and that the position exists only
after the entry is reached.
"""

import pandas as pd

from notifications import (
    DIRECTION_BADGE, RULE, bold, esc, format_price, format_score_info,
    _header, _levels,
)


def _utc(value):
    return pd.Timestamp(value).tz_convert("UTC").strftime(
        "%Y-%m-%d %H:%M:%S UTC")


def format_m15_signal(signal, market):
    market = str(market).upper()
    direction_name = str(signal["direction"]).upper()
    direction = DIRECTION_BADGE.get(direction_name, direction_name)
    verb = "up to" if direction_name == "LONG" else "down to"
    minimum = signal.get("min_reaction_minutes", 2)

    return (
        f"{_header(market)}\n"
        f"{RULE}\n"
        f"{bold('⏳ 🔵 15M SIGNAL — PENDING ENTRY (fixed price)')}\n"
        f"{RULE}\n\n"
        f"Symbol: <b>{esc(signal['symbol'])}</b>\n"
        f"Timeframe: <b>15M</b> (confirmed closed 15m candle)\n"
        f"Direction: <b>{direction}</b>\n"
        f"Strategy: {esc(signal.get('strategy', ''))} (experimental)\n\n"
        f"{_levels(signal)}\n\n"
        f"🕒 Created: {_utc(signal['time'])}\n"
        f"⌛ Valid until: <b>{_utc(signal['valid_until'])}</b>\n\n"
        "📍 Position: PENDING — not active yet\n"
        f"The entry is a FIXED price. It opens only if price trades "
        f"{verb} the entry before the deadline; otherwise the signal "
        "expires (no position, no loss). The entry is not refreshed. "
        "TP/SL events follow only an ENTRY ACTIVATED message. "
        f"At least {minimum} min of reaction time were left at "
        "publication.\n\n"
        f"⚖️ Risk/Reward to TP3: 1:4 · SL = 1.5 × ATR(15m)\n"
        f"RSI (15m): {esc(signal.get('rsi', 'N/A'))}\n\n"
        f"{esc(format_score_info(signal))}\n"
        "Quality Score is a heuristic count of agreeing conditions, "
        "not a probability of profit. Experimental parameters, not "
        "optimised.\n\n"
        "📝 Status: PAPER ONLY — no automatic trading"
    )
