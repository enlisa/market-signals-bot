"""
Entry window rules for the 15M-ONLY strategy (pure functions, no I/O).

The entry is a FIXED price (the close of the confirmed 15m candle). It is
never refreshed after the notification.

  * deadline        = 15m candle close + M15_ENTRY_VALIDITY_MINUTES.
                      Publication delay never extends it.
  * reaction time   = deadline - publication. A signal is published only
                      when at least M15_MIN_REACTION_MINUTES remain.
  * approach check  = at publication the CURRENT price must still be on the
                      approach side of the entry (LONG: at or below it,
                      SHORT: at or above it). Otherwise the price already
                      passed the entry: cancelled, not published.
  * activation      = only 1m candles that START at least the minimum
                      reaction time after publication may fill the entry
                      (monitoring / execution use of 1m only). LONG fills
                      when price trades UP to the entry, SHORT DOWN to it
                      (same semantics as the existing LIMIT tracker).
  * stop before entry, or entry and stop in one candle without proof that
    the entry came first, cancel the signal (no position, no loss).
  * no fill by the deadline: EXPIRED.
"""

from datetime import timedelta

import pandas as pd

import config

PENDING = "PENDING"
ENTERED = "ENTERED"
CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"

REASON_PRICE_PASSED = "price_passed_entry"
REASON_NO_REACTION = "insufficient_reaction_time"
REASON_NO_PRICE = "no_current_price"
REASON_STOP_FIRST = "stop_level_reached_before_entry"
REASON_AMBIGUOUS = "entry_and_stop_in_one_candle"
REASON_NOT_REACHED = "entry_not_reached"

ONE_MINUTE = pd.Timedelta(minutes=1)


def _ts(value):
    stamp = pd.Timestamp(value)

    return stamp.tz_localize("UTC") if stamp.tzinfo is None \
        else stamp.tz_convert("UTC")


def deadline(candle_close, validity_minutes=None):
    minutes = (config.M15_ENTRY_VALIDITY_MINUTES
               if validity_minutes is None else validity_minutes)

    return _ts(candle_close) + pd.Timedelta(minutes=minutes)


def reaction_ok(now, deadline_at, min_reaction_minutes=None):
    """(ok, seconds_left). ok only with at least the minimum time left."""
    minimum = (config.M15_MIN_REACTION_MINUTES
               if min_reaction_minutes is None else min_reaction_minutes)
    left = (_ts(deadline_at) - _ts(now)).total_seconds()

    return left >= minimum * 60, left


def approach_ok(direction, entry, current_price):
    """(ok, reason). The current price must not have passed the entry."""
    if current_price is None or float(current_price) <= 0:
        return False, REASON_NO_PRICE

    price, entry = float(current_price), float(entry)

    if str(direction).upper() == "LONG":
        return (price <= entry), (None if price <= entry
                                  else REASON_PRICE_PASSED)

    return (price >= entry), (None if price >= entry
                              else REASON_PRICE_PASSED)


def activation_cutoff(published_at, min_reaction_minutes=None):
    """
    1m candles with open_time greater than this may fill the entry. The
    first usable candle therefore opens at or after publication + minimum
    reaction time.
    """
    minimum = (config.M15_MIN_REACTION_MINUTES
               if min_reaction_minutes is None else min_reaction_minutes)

    return (_ts(published_at) + timedelta(minutes=minimum)).floor("min")


def evaluate_entry(direction, entry, stop, candles, published_at,
                   deadline_at, now, min_reaction_minutes=None):
    """
    Replay CLOSED 1m candles (open_time, open, high, low, close) against a
    published signal. Returns (state, reason, time). Pure and
    deterministic; used for tests and consistent with the tracker.
    """
    long = str(direction).upper() == "LONG"
    entry, stop = float(entry), float(stop)
    cutoff = activation_cutoff(published_at, min_reaction_minutes)
    deadline_at, now = _ts(deadline_at), _ts(now)

    data = candles.copy()
    data["open_time"] = pd.to_datetime(data["open_time"], utc=True)
    data = data[
        (data["open_time"] > cutoff)
        & (data["open_time"] + ONE_MINUTE <= now)
    ].sort_values("open_time")

    for row in data.itertuples(index=False):
        if row.open_time + ONE_MINUTE > deadline_at:
            return EXPIRED, REASON_NOT_REACHED, deadline_at.isoformat()

        reached = row.high >= entry if long else row.low <= entry
        stop_hit = row.low <= stop if long else row.high >= stop

        if not reached:
            if stop_hit:
                return (CANCELLED, REASON_STOP_FIRST,
                        row.open_time.isoformat())

            continue

        if stop_hit:
            first = row.open >= entry if long else row.open <= entry

            if not first:
                return (CANCELLED, REASON_AMBIGUOUS,
                        row.open_time.isoformat())

        return ENTERED, None, row.open_time.isoformat()

    if now >= deadline_at:
        return EXPIRED, REASON_NOT_REACHED, deadline_at.isoformat()

    return PENDING, None, None
