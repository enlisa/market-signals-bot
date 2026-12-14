"""
Telegram message for a 15M-ONLY signal (new file; LEGACY messages in
notifications.py are untouched).

Sections: MARKET ANALYSIS, TREND, MOMENTUM, VOLUME (Crypto only), CANDLE,
ENTRY REASON, TRADE SETUP, INVALIDATION, QUALITY SCORE. Every explanation
is built by `explain_15m` from fields the signal really carries; every
strategy number comes from the configuration (or from the signal itself),
never from a literal in this text. Crypto and Forex have their own layout
(Forex has no volume section).
"""

import pandas as pd

import config
import explain_15m as ex
from notifications import (
    DIRECTION_BADGE, RULE, bold, esc, format_price, _header, _levels,
)


def _utc(value):
    return pd.Timestamp(value).tz_convert("UTC").strftime(
        "%Y-%m-%d %H:%M:%S UTC")


def _section(title, lines):
    body = "\n".join(f"• {esc(line)}" for line in lines)

    return f"{bold(title)}\n{body}"


def _percent_of_entry(signal):
    try:
        entry = float(signal["entry"])
        stop = float(signal["stop_loss"])

        return abs(entry - stop) / entry * 100.0 if entry > 0 else None
    except (KeyError, TypeError, ValueError):
        return None


def _setup(signal, direction_name):
    atr_multiple = signal.get("atr_multiplier", config.ATR_MULTIPLIER)
    tp_multiples = tuple(signal.get("tp_multiples", config.TP_MULTIPLES))
    rr = signal.get("risk_reward", tp_multiples[-1])
    tp_text = " / ".join(f"{m:g}R" for m in tp_multiples)
    distance = _percent_of_entry(signal)
    stop_text = ("" if distance is None
                 else f"Stop distance {distance:.2f}% of entry · ")

    return (
        f"{bold('🎯 TRADE SETUP')}\n"
        f"{_levels(signal)}\n"
        f"{esc(stop_text)}SL = {float(atr_multiple):g} × ATR(15m)\n"
        f"⚖️ Risk/Reward to TP3: 1:{float(rr):g} · "
        f"TP1/TP2/TP3 = {tp_text}\n\n"
        f"🕒 Created: {_utc(signal['time'])}\n"
        f"⌛ Valid until: <b>{_utc(signal['valid_until'])}</b>"
    )


def _invalidation(signal, direction_name):
    minimum = config.M15_MIN_REACTION_MINUTES
    deadline = _utc(signal["valid_until"])
    lines = ex.invalidation_lines(signal, deadline)
    body = "\n".join(f"• {esc(line)}" for line in lines)

    return (
        f"{bold('⛔ INVALIDATION')}\n"
        "📍 Position: PENDING — not active yet\n"
        f"{body}\n"
        f"⏱ The bot sends this only while at least {minimum:g} min remain "
        "before the deadline (checked when sending). Telegram delivery "
        "delay is not included, so your time may be shorter; no reaction "
        "time is guaranteed."
    )


def _score(signal, breakdown):
    score = signal.get("quality_score")
    score_text = "N/A" if score is None else f"{score}/100"
    notes = ex.score_note_lines(signal, breakdown)
    note_text = "".join(f"{esc(line)}\n" for line in notes)

    return (
        f"{bold('🏅 QUALITY SCORE')}\n"
        f"<b>{esc(score_text)}</b> · minimum {config.M15_MIN_SCORE:g}\n"
        f"{note_text}"
        "Quality Score is a heuristic count of agreeing conditions, "
        "not a probability of profit. Experimental parameters, not "
        "optimised."
    )


def format_m15_signal(signal, market):
    market = str(market).upper()
    direction_name = str(signal["direction"]).upper()
    direction = DIRECTION_BADGE.get(direction_name, direction_name)
    breakdown = ex.breakdown_of(signal)
    forex = market == "FOREX"

    head = (
        f"{_header(market)}\n"
        f"{RULE}\n"
        f"{bold('🔵 15M SIGNAL · ' + str(signal['symbol']))}\n"
        f"<b>{direction}</b> · {bold('⏳ PENDING ENTRY (fixed price)')}\n"
        "Timeframe: 15M (confirmed closed 15m candle)\n"
        f"Strategy: {esc(signal.get('strategy', ''))} (experimental)\n"
        f"{RULE}"
    )

    sections = [
        _section("🔎 MARKET ANALYSIS",
                 ex.analysis_lines(signal, breakdown)),
        _section("📈 TREND (15M)", ex.trend_lines(signal, breakdown)),
        _section("⚡ MOMENTUM", ex.momentum_lines(signal, breakdown)),
    ]

    if not forex:
        sections.append(
            _section("📊 VOLUME", ex.volume_lines(signal, breakdown)))

    sections += [
        _section("🕯 CANDLE CONFIRMATION",
                 ex.candle_lines(signal, breakdown)),
        _section("✅ ENTRY REASON",
                 ex.entry_reason_lines(signal, breakdown)),
        _setup(signal, direction_name),
        _invalidation(signal, direction_name),
        _score(signal, breakdown),
        "📝 Status: PAPER ONLY — no automatic trading",
    ]

    return head + "\n\n" + "\n\n".join(sections)


class M15Message(str):
    """
    The text message (also the fallback) that remembers the signal it was
    built from, so the Telegram adapter can send the Premium Signal Card
    instead. It behaves as an ordinary string everywhere else.
    """

    signal = None
    market = None


def format_m15_delivery(signal, market):
    message = M15Message(format_m15_signal(signal, market))
    message.signal = dict(signal)
    message.market = str(market).upper()

    return message
