
import pandas as pd
import numpy as np


def calculate_indicators(df):
    """
    Calculate technical indicators for MarketScope.

    Required columns:
        open, high, low, close, volume

    Added indicators:
        ema20, ema50, ema200
        rsi14
        atr14
        volume_sma20
        volume_ratio
        rsi_momentum
        trend
    """

    required = [
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]

    if not all(column in df.columns for column in required):
        raise ValueError("Missing required OHLCV columns")

    df = df.copy()

    # Convert OHLCV columns to numeric values.
    for column in required:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce",
        )

    df = df.dropna(subset=required)

    if len(df) < 200:
        raise ValueError(
            "At least 200 candles are required"
        )

    # =====================================================
    # EXPONENTIAL MOVING AVERAGES
    # =====================================================

    df["ema20"] = df["close"].ewm(
        span=20,
        adjust=False,
    ).mean()

    df["ema50"] = df["close"].ewm(
        span=50,
        adjust=False,
    ).mean()

    df["ema200"] = df["close"].ewm(
        span=200,
        adjust=False,
    ).mean()

    # =====================================================
    # RELATIVE STRENGTH INDEX
    # =====================================================

    delta = df["close"].diff()

    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14,
        adjust=False,
        min_periods=14,
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        adjust=False,
        min_periods=14,
    ).mean()

    rs = avg_gain / avg_loss.replace(0, np.nan)

    df["rsi14"] = 100 - (
        100 / (1 + rs)
    )

    # Handle cases where price only rises or only falls.
    df.loc[
        (avg_loss == 0) & (avg_gain > 0),
        "rsi14",
    ] = 100

    df.loc[
        (avg_gain == 0) & (avg_loss > 0),
        "rsi14",
    ] = 0

    df.loc[
        (avg_gain == 0) & (avg_loss == 0),
        "rsi14",
    ] = 50

    # RSI momentum: change compared with previous candle.
    df["rsi_momentum"] = df["rsi14"].diff()

    # =====================================================
    # AVERAGE TRUE RANGE
    # =====================================================

    previous_close = df["close"].shift(1)

    true_range = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - previous_close).abs(),
            (df["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    df["atr14"] = true_range.ewm(
        alpha=1 / 14,
        adjust=False,
        min_periods=14,
    ).mean()

    # =====================================================
    # VOLUME ANALYSIS
    # =====================================================

    df["volume_sma20"] = df["volume"].rolling(
        window=20,
        min_periods=20,
    ).mean()

    df["volume_ratio"] = (
        df["volume"]
        / df["volume_sma20"].replace(0, np.nan)
    )

    # =====================================================
    # TREND CLASSIFICATION
    # =====================================================

    bullish = (
        (df["ema20"] > df["ema50"])
        & (df["ema50"] > df["ema200"])
    )

    bearish = (
        (df["ema20"] < df["ema50"])
        & (df["ema50"] < df["ema200"])
    )

    df["trend"] = np.select(
        [
            bullish,
            bearish,
        ],
        [
            "BULLISH",
            "BEARISH",
        ],
        default="NEUTRAL",
    )

    # =====================================================
    # DATA VALIDATION
    # =====================================================

    df.replace(
        [np.inf, -np.inf],
        np.nan,
        inplace=True,
    )

    return df
