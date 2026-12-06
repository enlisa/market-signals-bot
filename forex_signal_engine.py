
import logging
from datetime import datetime, timezone

import pandas as pd

from forex_data import (
    FOREX_SYMBOLS,
    get_forex_data,
    resample_forex_data,
)

from indicators import calculate_indicators


logger = logging.getLogger(__name__)

MIN_RISK_REWARD = 2.0
ATR_MULTIPLIER = 1.5


def prepare_timeframes(df):
    """
    Prepare closed 1m, 5m and 15m candles.
    """

    now = pd.Timestamp.now(tz="UTC")

    data = df.copy()
    data = data.sort_values("open_time")

    # Remove unfinished 1-minute candle
    current_minute = now.floor("min")

    data = data[
        data["open_time"] < current_minute
    ].copy()

    # Build higher timeframes locally
    data_5m = resample_forex_data(
        data,
        "5min",
    )

    data_15m = resample_forex_data(
        data,
        "15min",
    )

    # Remove unfinished 5-minute candles
    current_5m = now.floor("5min")

    data_5m = data_5m[
        data_5m["open_time"] < current_5m
    ].copy()

    # Remove unfinished 15-minute candles
    current_15m = now.floor("15min")

    data_15m = data_15m[
        data_15m["open_time"] < current_15m
    ].copy()

    return data, data_5m, data_15m


def analyze_dataframe(df):
    """
    Calculate indicators using the shared indicators.py module.
    """

    if df is None or len(df) < 200:
        raise ValueError(
            "Insufficient candles for indicator calculation"
        )

    result = calculate_indicators(
        df.copy()
    )

    return result


def analyze_forex_symbol(symbol):
    """
    Analyze one Forex pair using 1m, 5m and 15m candles.
    """

    # One Twelve Data request per symbol
    raw_data = get_forex_data(
        symbol=symbol,
        interval="1min",
        outputsize=5000,
    )

    if raw_data.empty:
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
            "%s: insufficient historical candles "
            "(1m=%s, 5m=%s, 15m=%s)",
            symbol,
            len(data_1m),
            len(data_5m),
            len(data_15m),
        )
        return None

    # Calculate indicators
    df_1m = analyze_dataframe(data_1m)
    df_5m = analyze_dataframe(data_5m)
    df_15m = analyze_dataframe(data_15m)

    latest_1m = df_1m.iloc[-1]
    latest_5m = df_5m.iloc[-1]
    latest_15m = df_15m.iloc[-1]

    # Use the actual column names from indicators.py
    trend_5m = latest_5m["trend"]
    trend_15m = latest_15m["trend"]

    price = float(latest_1m["close"])
    ema20 = float(latest_1m["ema20"])
    rsi = float(latest_1m["rsi14"])
    atr = float(latest_1m["atr14"])

    if (
        pd.isna(price)
        or pd.isna(ema20)
        or pd.isna(rsi)
        or pd.isna(atr)
        or price <= 0
        or atr <= 0
    ):
        return None

    direction = None

    # LONG conditions
    if (
        trend_15m == "BULLISH"
        and trend_5m == "BULLISH"
        and price > ema20
        and 50 <= rsi <= 70
    ):
        direction = "LONG"

    # SHORT conditions
    elif (
        trend_15m == "BEARISH"
        and trend_5m == "BEARISH"
        and price < ema20
        and 30 <= rsi <= 50
    ):
        direction = "SHORT"

    if direction is None:
        return None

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
        "trend_5m": trend_5m,
        "trend_15m": trend_15m,
        "time": datetime.now(
            timezone.utc
        ).isoformat(),
        "status": "PAPER_ONLY",
    }


def scan_forex_market():
    """
    Scan all configured Forex pairs.
    """

    signals = []

    for symbol in FOREX_SYMBOLS:

        try:
            signal = analyze_forex_symbol(
                symbol
            )

            if signal:
                signals.append(signal)

        except Exception:
            logger.exception(
                "Forex analysis failed for %s",
                symbol,
            )

    return signals
