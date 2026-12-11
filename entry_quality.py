"""
Entry quality engine (SHADOW MODE: it never changes a public decision).

Measures how good the entry location is on the last CLOSED 1m candle:

  extension_atr          distance from EMA20 in ATR units, positive when
                         price is on the trade side of the EMA20
  momentum_confirmed     RSI moved in the trade direction over 3 candles
  candle_confirmed       last candle closed in the trade direction and in
                         the outer half of its own range
  run_length             consecutive closes in the trade direction
  too_late               extension above the limit OR a long one-way run

Columns used: open, high, low, close, ema20, atr14, rsi14
"""

import math

import config

GOOD = "GOOD"
ACCEPTABLE = "ACCEPTABLE"
LATE = "LATE"
UNKNOWN = "UNKNOWN"


def _sign(direction):
    d = str(direction).upper()

    if d == "LONG":
        return 1

    if d == "SHORT":
        return -1

    raise ValueError(f"Unknown direction: {direction}")


def extension_atr(price, ema20, atr, direction):
    """Signed distance from EMA20 in ATR units (trade side positive)."""
    if atr is None or atr <= 0:
        return None

    return _sign(direction) * (float(price) - float(ema20)) / float(atr)


def run_length(closes, direction):
    """Consecutive closes in the trade direction, ending at the last."""
    sign = _sign(direction)
    values = [float(v) for v in closes]
    count = 0

    for later, earlier in zip(
        reversed(values[1:]), reversed(values[:-1])
    ):
        if sign * (later - earlier) > 0:
            count += 1
        else:
            break

    return count


def assess_entry(
    frame,
    direction,
    max_extension=None,
    late_run=None,
):
    """Entry quality at the LAST row of `frame` (closed candles only)."""
    max_extension = (
        config.ENTRY_MAX_EXTENSION_ATR
        if max_extension is None else max_extension
    )
    late_run = late_run or config.ENTRY_LATE_RUN_CANDLES
    sign = _sign(direction)

    unknown = {
        "verdict": UNKNOWN,
        "extension_atr": None,
        "momentum_confirmed": None,
        "candle_confirmed": None,
        "run_length": None,
        "too_late": None,
        "reasons": ["insufficient_or_invalid_data"],
    }

    if frame is None or len(frame) < 5:
        return unknown

    last = frame.iloc[-1]

    try:
        values = {
            k: float(last[k])
            for k in ("open", "high", "low", "close", "ema20", "atr14")
        }
        rsi_now = float(last["rsi14"])
        rsi_before = float(frame["rsi14"].iloc[-4])
    except (KeyError, TypeError, ValueError):
        return unknown

    if (
        any(math.isnan(v) for v in values.values())
        or math.isnan(rsi_now) or math.isnan(rsi_before)
        or values["atr14"] <= 0
    ):
        return unknown

    extension = extension_atr(
        values["close"], values["ema20"], values["atr14"], direction
    )
    momentum = sign * (rsi_now - rsi_before) > 0

    candle_range = values["high"] - values["low"]
    body = values["close"] - values["open"]

    if candle_range > 0:
        position = (values["close"] - values["low"]) / candle_range
        outer_half = position >= 0.5 if sign == 1 else position <= 0.5
    else:
        outer_half = False

    candle = sign * body > 0 and outer_half
    run = run_length(frame["close"].tail(30), direction)
    reasons = []

    if extension > max_extension:
        reasons.append("extended_from_ema20")

    if run >= late_run:
        reasons.append("long_one_way_run")

    too_late = bool(reasons)

    if too_late:
        verdict = LATE
    elif momentum and candle and extension <= 1.0:
        verdict = GOOD
    else:
        verdict = ACCEPTABLE

    if not momentum:
        reasons.append("no_momentum_confirmation")

    if not candle:
        reasons.append("no_candle_confirmation")

    return {
        "verdict": verdict,
        "extension_atr": round(extension, 4),
        "momentum_confirmed": bool(momentum),
        "candle_confirmed": bool(candle),
        "run_length": run,
        "too_late": too_late,
        "reasons": reasons,
    }
