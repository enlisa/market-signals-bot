"""
Market structure engine (SHADOW MODE: it never changes a public decision).

Confirmed pivots only. A pivot high at index i needs `strength` candles on
each side; it is therefore only KNOWN once candle i + strength has closed
(`confirmed_index`). Nothing after the last row passed in is ever read, and
appending later candles can never move, add or remove an earlier pivot
(no repainting).

Definitions
  HH / HL / LH / LL  compare a confirmed pivot with the previous confirmed
                     pivot of the same kind.
  UPTREND            last high is HH and last low is HL
  DOWNTREND          last high is LH and last low is LL
  MIXED / NONE       anything else / fewer than two pivots of a kind
  BOS                a candle CLOSE beyond the last confirmed swing in the
                     direction of the existing structure (continuation)
  CHOCH              a candle CLOSE beyond the last confirmed swing against
                     the existing structure (change of character)
"""

import config

UPTREND = "UPTREND"
DOWNTREND = "DOWNTREND"
MIXED = "MIXED"
NONE = "NONE"


def find_pivots(frame, strength=None):
    """
    Confirmed swing highs and lows, oldest first.

    Each pivot: {"kind": "HIGH"|"LOW", "index", "price", "confirmed_index",
    "time"}. A tie with a neighbour is not a pivot (strict extreme), which
    keeps the rule deterministic.
    """
    strength = strength or config.STRUCTURE_PIVOT_STRENGTH

    if frame is None or len(frame) < 2 * strength + 1:
        return []

    highs = [float(v) for v in frame["high"]]
    lows = [float(v) for v in frame["low"]]
    times = (
        list(frame["open_time"]) if "open_time" in frame.columns
        else [None] * len(frame)
    )
    count = len(frame)
    pivots = []

    for i in range(strength, count - strength):
        window_h = highs[i - strength:i] + highs[i + 1:i + strength + 1]
        window_l = lows[i - strength:i] + lows[i + 1:i + strength + 1]

        if highs[i] > max(window_h):
            pivots.append({
                "kind": "HIGH", "index": i, "price": highs[i],
                "confirmed_index": i + strength, "time": times[i],
            })

        if lows[i] < min(window_l):
            pivots.append({
                "kind": "LOW", "index": i, "price": lows[i],
                "confirmed_index": i + strength, "time": times[i],
            })

    return pivots


def label_pivots(pivots):
    """Add HH/LH (highs) and HL/LL (lows) labels versus the prior pivot."""
    previous = {"HIGH": None, "LOW": None}
    labelled = []

    for pivot in pivots:
        kind = pivot["kind"]
        before = previous[kind]

        if before is None:
            label = None
        elif kind == "HIGH":
            label = "HH" if pivot["price"] > before["price"] else "LH"
        else:
            label = "HL" if pivot["price"] > before["price"] else "LL"

        labelled.append({**pivot, "label": label})
        previous[kind] = pivot

    return labelled


def _last(pivots, kind):
    for pivot in reversed(pivots):
        if pivot["kind"] == kind:
            return pivot

    return None


def structure_state(labelled):
    last_high = _last(labelled, "HIGH")
    last_low = _last(labelled, "LOW")

    if (
        last_high is None or last_low is None
        or last_high["label"] is None or last_low["label"] is None
    ):
        return NONE

    if last_high["label"] == "HH" and last_low["label"] == "HL":
        return UPTREND

    if last_high["label"] == "LH" and last_low["label"] == "LL":
        return DOWNTREND

    return MIXED


def _first_close_beyond(frame, start, level, above):
    closes = frame["close"]

    for i in range(start, len(frame)):
        value = float(closes.iloc[i])

        if (above and value > level) or (not above and value < level):
            return i

    return None


def analyze_structure(frame, strength=None):
    """
    Structure at the LAST row of `frame`.

    Returns state, last confirmed swing prices, and the most recent
    BOS / CHOCH event (or None). An event is the FIRST close beyond the
    last confirmed swing after that swing was confirmed.
    """
    strength = strength or config.STRUCTURE_PIVOT_STRENGTH
    labelled = label_pivots(find_pivots(frame, strength))
    state = structure_state(labelled)
    last_high = _last(labelled, "HIGH")
    last_low = _last(labelled, "LOW")
    events = []

    if last_high is not None:
        i = _first_close_beyond(
            frame, last_high["confirmed_index"] + 1,
            last_high["price"], above=True,
        )

        if i is not None:
            kind = "CHOCH" if state == DOWNTREND else (
                "BOS" if state == UPTREND else None
            )

            if kind:
                events.append({
                    "type": kind, "direction": "UP", "index": i,
                    "level": last_high["price"],
                })

    if last_low is not None:
        i = _first_close_beyond(
            frame, last_low["confirmed_index"] + 1,
            last_low["price"], above=False,
        )

        if i is not None:
            kind = "CHOCH" if state == UPTREND else (
                "BOS" if state == DOWNTREND else None
            )

            if kind:
                events.append({
                    "type": kind, "direction": "DOWN", "index": i,
                    "level": last_low["price"],
                })

    events.sort(key=lambda e: e["index"])
    last_event = None

    if events:
        event = events[-1]
        last_event = {
            "type": event["type"],
            "direction": event["direction"],
            "level": event["level"],
            "bars_ago": len(frame) - 1 - event["index"],
        }

    return {
        "state": state,
        "last_swing_high": last_high["price"] if last_high else None,
        "last_swing_low": last_low["price"] if last_low else None,
        "last_high_label": last_high["label"] if last_high else None,
        "last_low_label": last_low["label"] if last_low else None,
        "pivot_count": len(labelled),
        "last_event": last_event,
    }
