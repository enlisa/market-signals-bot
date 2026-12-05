
import pandas as pd
import numpy as np


def calculate_indicators(df):
    """
    Calculate technical indicators for market analysis.
    Required columns: open, high, low, close, volume.
    """

    required = ["open", "high", "low", "close", "volume"]

    if not all(column in df.columns for column in required):
        raise ValueError("Missing required OHLCV columns")

    df = df.copy()

    for column in required:
        df[column] = pd.to_numeric(df[column], errors="coerce")

    df = df.dropna(subset=required)

    if len(df) < 200:
        raise ValueError("At least 200 candles are required")

    # Exponential moving averages
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()

    # Relative Strength Index
    delta = df["close"].diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14, adjust=False, min_periods=14
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14, adjust=False, min_periods=14
    ).mean()

    rs = avg_gain / avg_loss.replace(0, np.nan)
    df["rsi14"] = 100 - (100 / (1 + rs))

    # Average True Range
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
        alpha=1 / 14, adjust=False, min_periods=14
    ).mean()

    # Volume average
    df["volume_sma20"] = df["volume"].rolling(20).mean()

    # Basic trend classification
    df["trend"] = np.select(
        [
            (df["ema20"] > df["ema50"])
            & (df["ema50"] > df["ema200"]),
            (df["ema20"] < df["ema50"])
            & (df["ema50"] < df["ema200"]),
        ],
        ["BULLISH", "BEARISH"],
        default="NEUTRAL",
    )

    return df
