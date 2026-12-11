"""
Market regime engine (SHADOW MODE: it never changes a public decision).

Classifies a frame of CLOSED candles into one of:

    TRENDING, RANGING, HIGH_VOLATILITY, UNCLEAR

Only rows up to the last row passed in are read, so the result at candle
`t` can never depend on candles after `t`. Callers must pass closed
candles (market_data.py already removes the unfinished one).

Inputs (columns): close, ema20, ema50, atr14
Thresholds live in config.py and are research defaults, not calibrated.
"""

import math

import config

TRENDING = "TRENDING"
RANGING = "RANGING"
HIGH_VOLATILITY = "HIGH_VOLATILITY"
UNCLEAR = "UNCLEAR"

REGIMES = (TRENDING, RANGING, HIGH_VOLATILITY, UNCLEAR)

_REQUIRED = ("close", "ema20", "ema50", "atr14")


def _unclear(reason):
    return {
        "regime": UNCLEAR,
        "reason": reason,
        "efficiency": None,
        "atr_ratio": None,
        "ema_gap_atr": None,
    }


def efficiency_ratio(closes):
    """Kaufman efficiency: net move / path length, in 0..1."""
    values = [float(v) for v in closes]

    if len(values) < 2:
        return None

    path = sum(abs(b - a) for a, b in zip(values, values[1:]))

    if path <= 0:
        return 0.0

    return abs(values[-1] - values[0]) / path


def classify_regime(
    frame,
    lookback=None,
    atr_baseline=None,
    high_vol_ratio=None,
    trend_efficiency=None,
    range_efficiency=None,
    min_gap_atr=None,
):
    """Classify the regime at the LAST row of `frame`."""
    lookback = lookback or config.REGIME_LOOKBACK
    atr_baseline = atr_baseline or config.REGIME_ATR_BASELINE
    high_vol_ratio = high_vol_ratio or config.REGIME_HIGH_VOL_ATR_RATIO
    trend_efficiency = (
        config.REGIME_TREND_EFFICIENCY
        if trend_efficiency is None else trend_efficiency
    )
    range_efficiency = (
        config.REGIME_RANGE_EFFICIENCY
        if range_efficiency is None else range_efficiency
    )
    min_gap_atr = (
        config.REGIME_MIN_EMA_GAP_ATR
        if min_gap_atr is None else min_gap_atr
    )

    if frame is None or len(frame) == 0:
        return _unclear("no_data")

    if any(column not in frame.columns for column in _REQUIRED):
        return _unclear("missing_columns")

    # Need a baseline window strictly before the current window.
    if len(frame) < lookback + 10:
        return _unclear("insufficient_data")

    last = frame.iloc[-1]

    try:
        atr = float(last["atr14"])
        ema20 = float(last["ema20"])
        ema50 = float(last["ema50"])
    except (TypeError, ValueError):
        return _unclear("invalid_values")

    if any(math.isnan(v) for v in (atr, ema20, ema50)) or atr <= 0:
        return _unclear("invalid_values")

    history = frame["atr14"].iloc[:-1].tail(atr_baseline).dropna()

    if len(history) < 10:
        return _unclear("insufficient_atr_history")

    baseline = float(history.median())

    if baseline <= 0:
        return _unclear("invalid_atr_baseline")

    atr_ratio = atr / baseline
    closes = frame["close"].tail(lookback + 1)
    efficiency = efficiency_ratio(closes)
    gap = abs(ema20 - ema50) / atr

    detail = {
        "efficiency": round(efficiency, 4),
        "atr_ratio": round(atr_ratio, 4),
        "ema_gap_atr": round(gap, 4),
    }

    if atr_ratio >= high_vol_ratio:
        regime, reason = HIGH_VOLATILITY, "atr_ratio_high"
    elif efficiency >= trend_efficiency and gap >= min_gap_atr:
        regime, reason = TRENDING, "directional_move_with_ema_gap"
    elif efficiency <= range_efficiency:
        regime, reason = RANGING, "low_efficiency"
    else:
        regime, reason = UNCLEAR, "between_thresholds"

    return {"regime": regime, "reason": reason, **detail}
