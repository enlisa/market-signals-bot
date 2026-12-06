
import logging
from datetime import datetime, timezone

import pandas as pd

from forex_data import (
    FOREX_SYMBOLS,
    get_forex_data,
    resample_forex_data,
)

from indicators import calculate_indicators


logger = logging.getLogger("MarketScope.Forex")

MIN_SCORE = 80
MIN_RISK_REWARD = 2.0
ATR_MULTIPLIER = 1.5


# =========================================================
# PREPARE CLOSED TIMEFRAMES
# =========================================================

def prepare_timeframes(df):
    """
    Prepare closed 1m, 5m and 15m candles.
    """

    if df is None or df.empty:
        raise ValueError("No Forex data received")

    now = pd.Timestamp.now(tz="UTC")

    data = df.copy()

    data["open_time"] = pd.to_datetime(
        data["open_time"],
        utc=True,
    )

    data = data.sort_values("open_time")

    # Remove unfinished 1-minute candle.
    current_minute = now.floor("min")

    data = data[
        data["open_time"] < current_minute
    ].copy()

    # Build higher timeframes locally.
    data_5m = resample_forex_data(
        data,
        "5min",
    )

    data_15m = resample_forex_data(
        data,
        "15min",
    )

    # Remove unfinished 5-minute candles.
    current_5m = now.floor("5min")

    data_5m = data_5m[
        data_5m["open_time"] < current_5m
    ].copy()

    # Remove unfinished 15-minute candles.
    current_15m = now.floor("15min")

    data_15m = data_15m[
        data_15m["open_time"] < current_15m
    ].copy()

    return data, data_5m, data_15m


# =========================================================
# INDICATOR CALCULATION
# =========================================================

def analyze_dataframe(df):

    if df is None or len(df) < 200:
        raise ValueError(
            "Insufficient candles for indicator calculation"
        )

    return calculate_indicators(
        df.copy()
    )


# =========================================================
# FOREX QUALITY SCORE
# =========================================================

def calculate_forex_score(
    direction,
    data_1m,
    data_5m,
    data_15m,
):
    """
    Forex score:
        Trend structure:          25
        Timeframe confirmation:   20
        RSI and momentum:         15
        Volatility quality:       20
        Entry confirmation:       20

    Total: 100

    Forex volume is not scored because the available
    feed may not provide centralized market volume.
    """

    latest_1m = data_1m.iloc[-1]
    previous_1m = data_1m.iloc[-2]

    latest_5m = data_5m.iloc[-1]
    latest_15m = data_15m.iloc[-1]

    score = 0
    breakdown = {}

    expected_trend = (
        "BULLISH"
        if direction == "LONG"
        else "BEARISH"
    )

    # -----------------------------------------------------
    # 1. TREND STRUCTURE: 25 POINTS
    # -----------------------------------------------------

    trend_score = 0

    if latest_15m["trend"] == expected_trend:
        trend_score += 15

    if latest_5m["trend"] == expected_trend:
        trend_score += 10

    breakdown["trend"] = trend_score
    score += trend_score

    # -----------------------------------------------------
    # 2. TIMEFRAME CONFIRMATION: 20 POINTS
    # -----------------------------------------------------

    confirmation_score = 0

    if direction == "LONG":

        if latest_15m["close"] > latest_15m["ema20"]:
            confirmation_score += 10

        if latest_5m["close"] > latest_5m["ema20"]:
            confirmation_score += 10

    else:

        if latest_15m["close"] < latest_15m["ema20"]:
            confirmation_score += 10

        if latest_5m["close"] < latest_5m["ema20"]:
            confirmation_score += 10

    breakdown["timeframe_confirmation"] = confirmation_score
    score += confirmation_score

    # -----------------------------------------------------
    # 3. RSI AND MOMENTUM: 15 POINTS
    # -----------------------------------------------------

    rsi = float(latest_1m["rsi14"])
    rsi_momentum = float(latest_1m["rsi_momentum"])

    momentum_score = 0

    if direction == "LONG":

        if 50 < rsi < 68:
            momentum_score += 8

        if rsi_momentum > 0:
            momentum_score += 7

    else:

        if 32 < rsi < 50:
            momentum_score += 8

        if rsi_momentum < 0:
            momentum_score += 7

    breakdown["rsi_momentum"] = momentum_score
    score += momentum_score

    # -----------------------------------------------------
    # 4. VOLATILITY QUALITY: 20 POINTS
    # -----------------------------------------------------

    atr = float(latest_1m["atr14"])
    price = float(latest_1m["close"])

    atr_median = float(
        data_1m["atr14"].tail(50).median()
    )

    if atr <= 0 or atr_median <= 0 or price <= 0:
        raise ValueError(
            "Invalid Forex volatility data"
        )

    # Compare current ATR with its recent median.
    atr_ratio = atr / atr_median

    volatility_score = 0

    if 0.7 <= atr_ratio <= 1.8:
        volatility_score = 20

    elif 0.5 <= atr_ratio < 0.7:
        volatility_score = 15

    elif 1.8 < atr_ratio <= 2.2:
        volatility_score = 15

    elif 0.3 <= atr_ratio < 0.5:
        volatility_score = 8

    elif 2.2 < atr_ratio <= 3.0:
        volatility_score = 8

    breakdown["volatility"] = volatility_score
    score += volatility_score

    # -----------------------------------------------------
    # 5. ENTRY CONFIRMATION: 20 POINTS
    # -----------------------------------------------------

    entry_score = 0

    ema20 = float(latest_1m["ema20"])
    previous_ema20 = float(previous_1m["ema20"])

    if direction == "LONG":

        if price > ema20:
            entry_score += 10

        if ema20 > previous_ema20:
            entry_score += 10

    else:

        if price < ema20:
            entry_score += 10

        if ema20 < previous_ema20:
            entry_score += 10

    breakdown["entry_confirmation"] = entry_score
    score += entry_score

    return {
        "score": int(score),
        "score_breakdown": breakdown,
        "atr_ratio": round(atr_ratio, 3),
    }


# =========================================================
# ANALYZE ONE FOREX PAIR
# =========================================================

def analyze_forex_symbol(symbol):

    try:

        # One Twelve Data request per pair.
        raw_data = get_forex_data(
            symbol=symbol,
            interval="1min",
            outputsize=5000,
        )

        if raw_data is None or raw_data.empty:
            logger.warning(
                "%s: no market data received",
                symbol,
            )
            return None

        data_1m, data_5m, data_15m = prepare_timeframes(
            raw_data
        )

        if (
            len(data_1m) < 200
            or len(data_5m) < 200
            or len(data_15m) < 200
        ):
            logger.info(
                "%s: insufficient candles "
                "(1m=%s, 5m=%s, 15m=%s)",
                symbol,
                len(data_1m),
                len(data_5m),
                len(data_15m),
            )
            return None

        # Calculate indicators.
        df_1m = analyze_dataframe(data_1m)
        df_5m = analyze_dataframe(data_5m)
        df_15m = analyze_dataframe(data_15m)

        latest_1m = df_1m.iloc[-1]
        latest_5m = df_5m.iloc[-1]
        latest_15m = df_15m.iloc[-1]

        trend_5m = latest_5m["trend"]
        trend_15m = latest_15m["trend"]

        price = float(latest_1m["close"])
        ema20 = float(latest_1m["ema20"])
        rsi = float(latest_1m["rsi14"])
        atr = float(latest_1m["atr14"])

        values = [price, ema20, rsi, atr]

        if not all(
            pd.notna(value)
            for value in values
        ):
            return None

        if price <= 0 or atr <= 0:
            return None

        direction = None

        # LONG conditions.
        if (
            trend_15m == "BULLISH"
            and trend_5m == "BULLISH"
            and price > ema20
            and 50 < rsi < 70
        ):
            direction = "LONG"

        # SHORT conditions.
        elif (
            trend_15m == "BEARISH"
            and trend_5m == "BEARISH"
            and price < ema20
            and 30 < rsi < 50
        ):
            direction = "SHORT"

        if direction is None:
            return None

        # Calculate quality score.
        quality = calculate_forex_score(
            direction,
            df_1m,
            df_5m,
            df_15m,
        )

        score = quality["score"]

        logger.info(
            "%s %s quality score: %s/100",
            symbol,
            direction,
            score,
        )

        # Reject signals below the threshold.
        if score < MIN_SCORE:
            logger.info(
                "%s rejected: score %s below %s",
                symbol,
                score,
                MIN_SCORE,
            )
            return None

        # -------------------------------------------------
        # STOP LOSS AND TAKE PROFIT
        # -------------------------------------------------

        risk = atr * ATR_MULTIPLIER

        if direction == "LONG":

            entry = price
            stop_loss = entry - risk

            tp1 = entry + (risk * 2)
            tp2 = entry + (risk * 3)
            tp3 = entry + (risk * 4)

        else:

            entry = price
            stop_loss = entry + risk

            tp1 = entry - (risk * 2)
            tp2 = entry - (risk * 3)
            tp3 = entry - (risk * 4)

        if min(
            entry,
            stop_loss,
            tp1,
            tp2,
            tp3,
        ) <= 0:
            return None

        return {
            "symbol": symbol,
            "direction": direction,
            "entry": round(entry, 6),
            "stop_loss": round(stop_loss, 6),
            "tp1": round(tp1, 6),
            "tp2": round(tp2, 6),
            "tp3": round(tp3, 6),
            "risk_reward": MIN_RISK_REWARD,
            "rsi": round(rsi, 2),
            "atr": round(atr, 6),
            "quality_score": score,
            "score_breakdown": quality["score_breakdown"],
            "atr_ratio": quality["atr_ratio"],
            "trend_5m": trend_5m,
            "trend_15m": trend_15m,
            "time": datetime.now(
                timezone.utc
            ).isoformat(),
            "status": "PAPER_ONLY",
        }

    except Exception:
        logger.exception(
            "Forex analysis failed for %s",
            symbol,
        )
        return None


# =========================================================
# FOREX SCANNER
# =========================================================

def scan_forex_market():

    signals = []

    for symbol in FOREX_SYMBOLS:

        signal = analyze_forex_symbol(symbol)

        if signal:
            signals.append(signal)

    return signals


if __name__ == "__main__":

    logging.basicConfig(
        level=logging.INFO,
    )

    results = scan_forex_market()

    if not results:
        print(
            "No Forex signals passed the quality filter."
        )

    for signal in results:
        print(signal)
