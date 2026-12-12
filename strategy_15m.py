"""
MarketScope experimental 15M-ONLY strategy (analysis only, no I/O).

Everything here works on CLOSED 15-minute candles. Nothing in this module
reads, builds or accepts 1m, 5m, 1h or 4h candles.

Rules
  * Closed candles only: a 15m candle is used only when
    open_time + 15 min <= now. An unfinished candle can never change a
    decision (look-ahead guard).
  * Indicators (EMA20/50/200, RSI14, ATR14, volume ratio, trend) are the
    existing `indicators.calculate_indicators`, applied to 15m candles.
  * Direction gate (hard): LONG = BULLISH 15m trend, close above the 15m
    EMA20, RSI inside `config.M15_RSI_LONG`; SHORT mirrored.
  * Entry = close of the confirmed 15m candle (a fixed price).
  * SL = ATR(15m) x config.ATR_MULTIPLIER; TP1/TP2/TP3 = config.TP_MULTIPLES
    (2R / 3R / 4R in the initial experiment). Cost assumptions are not
    touched here.
  * Quality score: a NEW 0-100 formula (see `score_15m`), weights in
    `config.M15_SCORE_WEIGHTS`, threshold `config.M15_MIN_SCORE`. Forex has
    no volume, so the volume weight is removed and the rest is rescaled to
    100 (reported in the breakdown).
  * The direction gate (BULLISH/BEARISH trend, close on the trade side of
    the EMA20, RSI inside the gate) already gives every candidate the
    `trend` (25) and `ema_position` (10) points: 35 points are guaranteed
    before the threshold is applied (Crypto 35 of 100; Forex 35 of 90).

LEGACY strategy files are not imported or modified by this module.
"""

import math

import pandas as pd

import config
import indicators

TIMEFRAME = "15m"
CANDLE = pd.Timedelta(minutes=config.M15_TIMEFRAME_MINUTES)

REQUIRED = ("close", "ema20", "ema50", "ema200", "rsi14", "rsi_momentum",
            "atr14", "trend")


class InsufficientData(ValueError):
    """Not enough closed 15m candles (expected, never a signal)."""


def _finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def closed_candles(frame, now=None):
    """Sorted, de-duplicated candles that were fully closed at `now`."""
    if frame is None or len(frame) == 0:
        return pd.DataFrame(columns=[
            "open_time", "open", "high", "low", "close", "volume"])

    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")

    if now.tzinfo is None:
        now = now.tz_localize("UTC")

    data = frame.copy()
    data["open_time"] = pd.to_datetime(data["open_time"], utc=True)
    data = data.sort_values("open_time").drop_duplicates(
        subset=["open_time"], keep="last")
    data = data[data["open_time"] + CANDLE <= now]

    return data.reset_index(drop=True)


def prepare(frame, now=None, min_candles=None):
    """Closed candles with indicators. Raises InsufficientData."""
    minimum = int(min_candles or config.M15_MIN_CANDLES)
    data = closed_candles(frame, now)

    if len(data) < minimum:
        raise InsufficientData(
            f"{len(data)} closed 15m candles, {minimum} required")

    result = indicators.calculate_indicators(data.copy())

    if result is None or result.empty:
        raise InsufficientData("indicator calculation failed")

    return result.reset_index(drop=True)


def decide_direction(last):
    """LONG / SHORT / None from the 15m candle only."""
    trend = last["trend"]
    close = float(last["close"])
    ema20 = float(last["ema20"])
    rsi = float(last["rsi14"])
    lo, hi = config.M15_RSI_LONG

    if trend == "BULLISH" and close > ema20 and lo < rsi < hi:
        return "LONG"

    lo, hi = config.M15_RSI_SHORT

    if trend == "BEARISH" and close < ema20 and lo < rsi < hi:
        return "SHORT"

    return None


def _atr_points(atr_percent, weight):
    low, high = config.M15_ATR_FULL

    if low <= atr_percent <= high:
        return float(weight)

    for lo, hi in config.M15_ATR_PARTIAL:
        if lo <= atr_percent < hi or (hi == high and atr_percent == hi):
            return weight * 2.0 / 3.0

    for lo, hi in config.M15_ATR_MINIMAL:
        if lo <= atr_percent < hi:
            return weight / 3.0

    return 0.0


def score_15m(direction, df, market="CRYPTO"):
    """
    Quality score from the 15m frame only. Returns
    {score, breakdown, max_points, normalised, volume_ratio, atr_percent}.

      trend        EMA20/50/200 trend equals the trade direction
      ema_position close on the trade side of the EMA20
      ema_slope    EMA20 now vs `M15_EMA_SLOPE_LOOKBACK` candles ago
      rsi          RSI inside the healthy band (LONG 50-68, SHORT 32-50)
      rsi_momentum RSI change in the trade direction
      volume       volume / SMA20: >=1.5 full, >=1.2 0.8, >=1.0 0.6,
                   >=0.8 0.3 of the weight (Crypto only)
      atr_quality  ATR14 as % of price, bands in config
      candle       signal candle closed in the trade direction
      extension    |close - EMA20| / ATR <= 1.0 full, <= 1.5 half
    """
    weights = dict(config.M15_SCORE_WEIGHTS)
    last = df.iloc[-1]
    lookback = int(config.M15_EMA_SLOPE_LOOKBACK)

    if len(df) <= lookback:
        raise InsufficientData("not enough candles for the EMA slope")

    for column in REQUIRED:
        if column == "trend":
            continue

        if not _finite(last[column]):
            raise ValueError(f"Invalid 15m indicator: {column}")

    long = direction == "LONG"
    sign = 1.0 if long else -1.0
    close = float(last["close"])
    open_ = float(last["open"])
    ema20 = float(last["ema20"])
    atr = float(last["atr14"])
    rsi = float(last["rsi14"])

    if close <= 0 or atr <= 0:
        raise ValueError("Invalid price or ATR")

    use_volume = str(market).upper() == "CRYPTO"
    points = {}

    expected = "BULLISH" if long else "BEARISH"
    points["trend"] = weights["trend"] if last["trend"] == expected else 0

    points["ema_position"] = (
        weights["ema_position"] if sign * (close - ema20) > 0 else 0)

    earlier = float(df["ema20"].iloc[-1 - lookback])
    points["ema_slope"] = (
        weights["ema_slope"] if sign * (ema20 - earlier) > 0 else 0)

    band = (50.0, 68.0) if long else (32.0, 50.0)
    points["rsi"] = weights["rsi"] if band[0] < rsi < band[1] else 0

    momentum = float(last["rsi_momentum"])
    points["rsi_momentum"] = (
        weights["rsi_momentum"] if sign * momentum > 0 else 0)

    volume_ratio = None

    if use_volume:
        volume_ratio = float(last["volume_ratio"]) \
            if _finite(last.get("volume_ratio")) else 0.0
        share = (1.0 if volume_ratio >= 1.5 else 0.8 if volume_ratio >= 1.2
                 else 0.6 if volume_ratio >= 1.0
                 else 0.3 if volume_ratio >= 0.8 else 0.0)
        points["volume"] = weights["volume"] * share

    atr_percent = atr / close * 100.0
    points["atr_quality"] = _atr_points(atr_percent, weights["atr_quality"])

    points["candle"] = (
        weights["candle"] if sign * (close - open_) > 0 else 0)

    extension = sign * (close - ema20) / atr
    ext = (weights["extension"] if 0 <= extension <= config.M15_EXTENSION_FULL
           else weights["extension"] / 2.0
           if 0 <= extension <= config.M15_EXTENSION_PARTIAL else 0)
    points["extension"] = ext

    enabled = [k for k in weights if use_volume or k != "volume"]
    max_points = float(sum(weights[k] for k in enabled))
    raw = float(sum(points.get(k, 0) for k in enabled))
    score = raw / max_points * 100.0 if max_points else 0.0

    return {
        "score": round(score, 2),
        "score_breakdown": {k: round(float(points.get(k, 0)), 2)
                            for k in enabled},
        "max_points": max_points,
        "normalised": max_points != 100.0,
        "volume_ratio": None if volume_ratio is None
        else round(volume_ratio, 3),
        "atr_percent": round(atr_percent, 5),
    }


def build_levels(direction, entry, atr):
    """SL = ATR(15m) x ATR_MULTIPLIER; TPs at config.TP_MULTIPLES x risk."""
    risk = float(atr) * config.ATR_MULTIPLIER
    sign = 1 if direction == "LONG" else -1
    tp1, tp2, tp3 = (entry + sign * risk * m for m in config.TP_MULTIPLES)

    return {
        "risk_distance": risk,
        "stop_loss": entry - sign * risk,
        "tp1": tp1, "tp2": tp2, "tp3": tp3,
    }


def signal_key(market, symbol, direction, candle_open):
    """One signal per market, symbol, direction and 15m candle."""
    stamp = pd.Timestamp(candle_open).isoformat()

    return "|".join([config.M15_STRATEGY_ID, str(market).upper(),
                     str(symbol).upper(), str(direction).upper(), stamp])


def analyze_15m(frame, symbol, market="CRYPTO", now=None):
    """
    Pure decision for one symbol. Returns (signal_or_None, reason, detail).
    Reasons: INSUFFICIENT_DATA, indicators_not_ready, no_direction,
    score_below_threshold, qualified.
    """
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")

    if now.tzinfo is None:
        now = now.tz_localize("UTC")

    try:
        df = prepare(frame, now)
    except InsufficientData as exc:
        return None, "INSUFFICIENT_DATA", {"detail": str(exc)}

    last = df.iloc[-1]

    if not all(_finite(last[c]) for c in REQUIRED if c != "trend") \
            or last["trend"] not in ("BULLISH", "BEARISH", "NEUTRAL"):
        return None, "indicators_not_ready", {}

    direction = decide_direction(last)
    candle_open = pd.Timestamp(last["open_time"])
    candle_close = candle_open + CANDLE
    detail = {"candle_open": candle_open.isoformat(),
              "candle_close": candle_close.isoformat()}

    if direction is None:
        return None, "no_direction", detail

    try:
        quality = score_15m(direction, df, market)
    except (ValueError, InsufficientData) as exc:
        return None, "indicators_not_ready", {**detail, "error": str(exc)}

    detail["score"] = quality["score"]

    if quality["score"] < config.M15_MIN_SCORE:
        return None, "score_below_threshold", {
            **detail, "direction": direction}

    entry = round(float(last["close"]), 8)
    atr = float(last["atr14"])
    levels = build_levels(direction, entry, atr)

    if min(entry, levels["stop_loss"], levels["tp1"], levels["tp2"],
           levels["tp3"]) <= 0:
        return None, "invalid_levels", detail

    valid_until = candle_close + pd.Timedelta(
        minutes=config.M15_ENTRY_VALIDITY_MINUTES)

    signal = {
        "strategy": config.M15_STRATEGY_ID,
        "timeframe": TIMEFRAME,
        "market": str(market).upper(),
        "symbol": symbol,
        "direction": direction,
        "entry": entry,
        "stop_loss": round(levels["stop_loss"], 8),
        "tp1": round(levels["tp1"], 8),
        "tp2": round(levels["tp2"], 8),
        "tp3": round(levels["tp3"], 8),
        "risk_distance": round(levels["risk_distance"], 8),
        "risk_reward": config.TP_MULTIPLES[-1],
        "rsi": round(float(last["rsi14"]), 2),
        "atr": round(atr, 8),
        "quality_score": quality["score"],
        "score_breakdown": {
            **quality["score_breakdown"],
            "strategy": config.M15_STRATEGY_ID,
            "timeframe": TIMEFRAME,
            "max_points": quality["max_points"],
        },
        "volume_ratio": quality["volume_ratio"],
        "atr_percent": quality["atr_percent"],
        "trend_15m": str(last["trend"]),
        "candle_open": candle_open.isoformat(),
        "candle_close": candle_close.isoformat(),
        "valid_until": valid_until.isoformat(),
        "signal_candle_time": candle_open.isoformat(),
        "signal_key": signal_key(market, symbol, direction, candle_open),
        "status": "PAPER_ONLY",
    }

    return signal, "qualified", detail
