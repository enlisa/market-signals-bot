"""
Selective-signal helpers for the existing 1m/5m/15m strategies.

Pure functions only: no database, no network. Each rule exists to remove a
specific kind of low-quality or duplicate signal and is explained in
docs/SELECTIVE_SIGNALS.md. Thresholds live in config.py and are
PROVISIONAL design values, not values fitted to results.
"""

import config


# =========================================================
# ENTRY GATE ADDITIONS
# =========================================================

def extension_atr(price, ema20, atr):
    """Distance of price from EMA20 in ATR units (>= 0)."""
    if atr is None or atr <= 0:
        return None

    return abs(float(price) - float(ema20)) / float(atr)


def trend_separation_atr(ema_fast, ema_slow, atr):
    """|EMA20 - EMA50| in ATR units: how far the trend has opened up."""
    if atr is None or atr <= 0:
        return None

    return abs(float(ema_fast) - float(ema_slow)) / float(atr)


def selective_gate(
    *,
    price,
    ema20_1m,
    atr_1m,
    ema20_15m,
    ema50_15m,
    atr_15m,
    volume_ratio=None,
    market="CRYPTO",
):
    """
    Extra entry conditions applied on top of the existing gate.

    Returns (ok, reason). reason is a short machine-readable code that
    is logged, never shown to subscribers.
    """
    extension = extension_atr(price, ema20_1m, atr_1m)

    if extension is None:
        return False, "invalid_atr"

    if extension > config.MAX_EXTENSION_ATR:
        return False, "extended_entry"

    separation = trend_separation_atr(ema20_15m, ema50_15m, atr_15m)

    if separation is None:
        return False, "invalid_atr_15m"

    if separation < config.MIN_TREND_SEPARATION_ATR:
        return False, "weak_trend_separation"

    if market == "CRYPTO":
        if (
            volume_ratio is None
            or volume_ratio < config.MIN_VOLUME_RATIO_CRYPTO
        ):
            return False, "low_volume"

    return True, ""


# =========================================================
# PER-SCAN CORRELATION FILTER
# =========================================================

def currency_exposure(symbol, direction):
    """
    Net currency exposure of a Forex signal, e.g. LONG EUR/USD ->
    {"EUR": +1, "USD": -1}. Returns {} for symbols that are not pairs.
    """
    if "/" not in str(symbol):
        return {}

    base, quote = str(symbol).upper().split("/", 1)
    sign = 1 if str(direction).upper() == "LONG" else -1

    return {base: sign, quote: -sign}


def _exposures_overlap(first, second):
    return any(
        currency in second and second[currency] == sign
        for currency, sign in first.items()
    )


def select_uncorrelated(signals, market):
    """
    Keep the best-scoring signal from each group of signals that express
    the same bet within one scan.

    * FOREX: signals that share the same signed currency exposure
      (LONG EUR/USD and LONG EUR/CHF are both "long EUR").
    * CRYPTO: BTC, ETH and SOL move together, so one signal per direction.

    Ties keep the earlier signal in the input order. Returns the kept
    signals in their original order; dropped ones are returned second as
    (signal, reason) pairs so the caller can log them.
    """
    if not config.SELECTIVE_FILTERS:
        return list(signals), []

    ranked = sorted(
        enumerate(signals),
        key=lambda item: (
            -float(item[1].get("quality_score") or 0),
            item[0],
        ),
    )

    kept, dropped = [], []

    for index, signal in ranked:
        conflict = None

        for other in (k for _, k in kept):
            if str(market).upper() == "FOREX":
                if _exposures_overlap(
                    currency_exposure(
                        signal["symbol"], signal["direction"]
                    ),
                    currency_exposure(
                        other["symbol"], other["direction"]
                    ),
                ):
                    conflict = other
                    break
            elif signal["direction"] == other["direction"]:
                conflict = other
                break

        if conflict is None:
            kept.append((index, signal))
        else:
            dropped.append((
                signal,
                f"correlated_with_{conflict['symbol']}",
            ))

    kept.sort(key=lambda item: item[0])

    return [signal for _, signal in kept], dropped
