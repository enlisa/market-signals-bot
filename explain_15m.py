"""
Plain-language explanation of a 15M-ONLY signal (pure functions, no I/O).

Every statement is derived from fields that the signal really carries
(`trend_15m`, `rsi`, `atr_percent`, `volume_ratio`, `score_breakdown`,
`candle_open`, `candle_close`, `quality_score`) and from `config`. Nothing
here recomputes an indicator, reads market data or touches the strategy.

Rules that keep the text honest:
  * A factor that scored is described by what the scoring rule checks
    (documented in `strategy_15m.score_15m`).
  * A factor with zero points is reported neutrally as "no points". It is
    never described as a negative move or as a counter-signal.
  * RSI is shown as a number and a zone from `config` only; it is never
    labelled bullish or bearish from its value.
  * A value that is missing from the signal is "not available"; it is never
    estimated.
  * No support/resistance or market-structure claims: the strategy does not
    compute them.
"""

import json

import pandas as pd

import config

# Score factors in display order and the neutral names used in the text.
FACTOR_NAMES = {
    "trend": "EMA alignment",
    "ema_position": "EMA20 position",
    "ema_slope": "EMA20 slope",
    "rsi": "RSI band",
    "rsi_momentum": "RSI momentum",
    "volume": "Volume",
    "atr_quality": "ATR quality",
    "candle": "Candle",
    "extension": "Extension from EMA20",
}

_EPS = 1e-9


def _num(value):
    """float or None (booleans and non-finite values are not numbers)."""
    if isinstance(value, bool) or value is None:
        return None

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None

    return number if number == number and abs(number) != float("inf") \
        else None


def breakdown_of(signal):
    """score_breakdown as a dict (it may arrive as JSON text or be absent)."""
    raw = signal.get("score_breakdown")

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return {}

    return raw if isinstance(raw, dict) else {}


def points(breakdown, key):
    return _num(breakdown.get(key))


def weight(key):
    return _num(config.M15_SCORE_WEIGHTS.get(key))


def factor_line(breakdown, key, detail=None, label=None):
    """
    "<name> · +x of w — <what the rule checks>" when it scored,
    "<name> · no points (0 of w)" when it did not, and
    "<name> · not available" when the signal does not carry it.
    """
    label = label or FACTOR_NAMES.get(key, key)
    got = points(breakdown, key)
    full = weight(key)
    of = f" of {full:g}" if full is not None else ""

    if got is None:
        return f"{label} · not available"

    if got > _EPS:
        text = f"{label} · +{got:g}{of}"

        return f"{text} — {detail}" if detail else text

    return f"{label} · no points (0{of})"


def scored_factors(breakdown):
    """(names that scored, names without points), in display order."""
    scored, zero = [], []

    for key, name in FACTOR_NAMES.items():
        got = points(breakdown, key)

        if got is None:
            continue

        (scored if got > _EPS else zero).append(name)

    return scored, zero


def gate_for(direction):
    return (config.M15_RSI_LONG if str(direction).upper() == "LONG"
            else config.M15_RSI_SHORT)


def trend_text(signal):
    value = str(signal.get("trend_15m") or "").upper()

    if value == "BULLISH":
        return "EMA20 > EMA50 > EMA200"

    if value == "BEARISH":
        return "EMA20 < EMA50 < EMA200"

    return None


def _hm(value):
    try:
        return pd.Timestamp(value).tz_convert("UTC").strftime("%H:%M")
    except (TypeError, ValueError):
        return None


def candle_window(signal):
    start = _hm(signal.get("candle_open"))
    end = _hm(signal.get("candle_close"))

    return f"{start}–{end} UTC" if start and end else None


# ------------------------------------------------------------------
# Sections (lists of plain-text lines; the caller escapes and formats)
# ------------------------------------------------------------------

def analysis_lines(signal, breakdown=None):
    """Short summary; the technical trend explanation lives in TREND."""
    breakdown = breakdown if breakdown is not None else breakdown_of(signal)
    trend = str(signal.get("trend_15m") or "").upper()
    rsi = _num(signal.get("rsi"))
    parts = []

    if trend:
        parts.append(f"15M trend: {trend}")

    if rsi is not None:
        parts.append(f"RSI {rsi:.2f}")

    return [" · ".join(parts) if parts else
            "Market data summary not available"] \
        + atr_lines(signal, breakdown)


def trend_lines(signal, breakdown):
    shape = trend_text(signal)
    lines = []

    if shape and (points(breakdown, "trend") or 0) > _EPS:
        lines.append(factor_line(breakdown, "trend", f"{shape} on 15M"))
    else:
        lines.append(factor_line(breakdown, "trend"))

    lines.append(factor_line(
        breakdown, "ema_position", "close on the trade side of EMA20"))
    lines.append(factor_line(
        breakdown, "ema_slope",
        f"in the trade direction over "
        f"{int(config.M15_EMA_SLOPE_LOOKBACK)} candles"))

    got = points(breakdown, "extension")
    full = weight("extension")
    near = None

    if got is not None and got > _EPS and full is not None:
        near = (config.M15_EXTENSION_FULL if got >= full - _EPS
                else config.M15_EXTENSION_PARTIAL)

    lines.append(factor_line(
        breakdown, "extension",
        None if near is None else f"within {near:g} ATR of the EMA20"))

    return lines


def momentum_lines(signal, breakdown):
    rsi = _num(signal.get("rsi"))
    direction = str(signal.get("direction", "")).upper()
    lo, hi = gate_for(direction)
    lines = []

    if rsi is None:
        lines.append("RSI: not available")
    elif lo < rsi < hi:
        lines.append(f"RSI: {rsi:.2f} — inside the {direction} entry "
                     f"zone ({lo:g}–{hi:g})")
    else:
        lines.append(f"RSI: {rsi:.2f}")

    lines.append(factor_line(breakdown, "rsi", "inside the scoring band"))
    lines.append(factor_line(
        breakdown, "rsi_momentum", "change in the trade direction"))

    return lines


def volume_lines(signal, breakdown):
    """Crypto only. The caller never asks for this section for Forex."""
    ratio = _num(signal.get("volume_ratio"))
    got = points(breakdown, "volume")
    full = weight("volume")
    of = f" of {full:g}" if full is not None else ""

    if ratio is None and got is None:
        return ["Volume · not available"]

    head = ("Volume · not available" if ratio is None
            else f"Volume {ratio:.2f}× its SMA20")

    if got is None:
        return [head]

    if got > _EPS:
        return [f"{head} · +{got:g}{of}"]

    return [f"{head} · no points (0{of})"]


def atr_lines(signal, breakdown):
    pct = _num(signal.get("atr_percent"))
    head = ("ATR quality" if pct is None
            else f"ATR {pct:.2f}% of price")
    got = points(breakdown, "atr_quality")
    full = weight("atr_quality")
    of = f" of {full:g}" if full is not None else ""

    if got is None:
        return [f"{head} · not available"]

    if got > _EPS:
        return [f"{head} · +{got:g}{of}"]

    return [f"{head} · no points (0{of})"]


def candle_lines(signal, breakdown):
    window = candle_window(signal)
    lines = []

    if window:
        lines.append(f"Closed 15M candle: {window}")

    lines.append(factor_line(
        breakdown, "candle", "closed in the trade direction"))

    return lines


def entry_reason_lines(signal, breakdown):
    direction = str(signal.get("direction", "")).upper()
    lo, hi = gate_for(direction)
    rsi = _num(signal.get("rsi"))
    checks = []

    if trend_text(signal) and (points(breakdown, "trend") or 0) > _EPS:
        checks.append("15M trend aligned with the trade direction")

    if (points(breakdown, "ema_position") or 0) > _EPS:
        checks.append("close on the trade side of the EMA20")

    if rsi is not None and lo < rsi < hi:
        checks.append(f"RSI inside the {direction} entry zone "
                      f"({lo:g}–{hi:g})")

    lines = []

    if checks:
        lines.append("Direction rules met on the closed 15M candle: "
                     + "; ".join(checks) + ".")
    else:
        lines.append("Direction rules met on the closed 15M candle.")

    score = _num(signal.get("quality_score"))
    threshold = config.M15_MIN_SCORE

    if score is not None:
        relation = "≥" if score >= threshold - _EPS else "<"
        lines.append(f"Quality Score {score:g} {relation} "
                     f"{threshold:g} minimum.")

    scored, zero = scored_factors(breakdown)

    if scored:
        lines.append("Scored: " + ", ".join(scored) + ".")

    if zero:
        lines.append("Factors without points: " + ", ".join(zero) + ".")

    return lines


def invalidation_lines(signal, deadline_text=None):
    direction = str(signal.get("direction", "")).upper()
    verb = "up to" if direction == "LONG" else "down to"
    when = f"at {deadline_text}" if deadline_text else "at the deadline"

    return [
        f"Expires {when} if price has not traded {verb} the entry "
        "(no position, no loss).",
        "Cancelled with no position if the stop level is reached before "
        "the entry.",
        "The entry is a FIXED price and is not refreshed.",
        "TP/SL events follow only an ENTRY ACTIVATED message.",
    ]


def score_note_lines(signal, breakdown):
    """Score context; Forex is normalised because it has no volume."""
    lines = []
    max_points = _num(breakdown.get("max_points"))

    if max_points is not None and abs(max_points - 100.0) > _EPS:
        lines.append(f"Score is normalised to 100 from {max_points:g} "
                     "available points.")

    return lines
