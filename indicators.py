
import pandas as pd
import numpy as np


# =========================================================
# CONFIGURATION
# =========================================================

MIN_CANDLES = 200

REQUIRED_COLUMNS = [
    "open",
    "high",
    "low",
    "close",
    "volume",
]


# =========================================================
# INPUT VALIDATION
# =========================================================

def validate_input_data(df):
    if df is None or df.empty:
        raise ValueError(
            "Market data is empty"
        )

    missing = [
        column
        for column in REQUIRED_COLUMNS
        if column not in df.columns
    ]

    if missing:
        raise ValueError(
            f"Missing required OHLCV columns: {missing}"
        )

    data = df.copy()

    for column in REQUIRED_COLUMNS:
        data[column] = pd.to_numeric(
            data[column],
            errors="coerce",
        )

    data = data.replace(
        [np.inf, -np.inf],
        np.nan,
    )

    data = data.dropna(
        subset=REQUIRED_COLUMNS
    )

    valid_prices = (
        (data["open"] > 0)
        & (data["high"] > 0)
        & (data["low"] > 0)
        & (data["close"] > 0)
    )

    valid_ohlc = (
        (data["high"] >= data["low"])
        & (data["high"] >= data["open"])
        & (data["high"] >= data["close"])
        & (data["low"] <= data["open"])
        & (data["low"] <= data["close"])
    )

    valid_volume = (
        data["volume"] >= 0
    )

    data = data.loc[
        valid_prices
        & valid_ohlc
        & valid_volume
    ].copy()

    if len(data) < MIN_CANDLES:
        raise ValueError(
            f"At least {MIN_CANDLES} valid candles are required; "
            f"received {len(data)}"
        )

    return data


# =========================================================
# EXPONENTIAL MOVING AVERAGES
# =========================================================

def calculate_emas(df):
    df["ema20"] = df["close"].ewm(
        span=20,
        adjust=False,
        min_periods=20,
    ).mean()

    df["ema50"] = df["close"].ewm(
        span=50,
        adjust=False,
        min_periods=50,
    ).mean()

    df["ema200"] = df["close"].ewm(
        span=200,
        adjust=False,
        min_periods=200,
    ).mean()

    return df


# =========================================================
# RELATIVE STRENGTH INDEX
# =========================================================

def calculate_rsi(df, period=14):
    delta = df["close"].diff()

    gain = delta.clip(
        lower=0
    )

    loss = -delta.clip(
        upper=0
    )

    avg_gain = gain.ewm(
        alpha=1 / period,
        adjust=False,
        min_periods=period,
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / period,
        adjust=False,
        min_periods=period,
    ).mean()

    rs = avg_gain / avg_loss.replace(
        0,
        np.nan,
    )

    rsi = 100 - (
        100 / (1 + rs)
    )

    # Only upward movement.
    rsi.loc[
        (avg_loss == 0) & (avg_gain > 0)
    ] = 100

    # Only downward movement.
    rsi.loc[
        (avg_gain == 0) & (avg_loss > 0)
    ] = 0

    # No upward or downward movement.
    rsi.loc[
        (avg_gain == 0) & (avg_loss == 0)
    ] = 50

    df["rsi14"] = rsi.clip(
        lower=0,
        upper=100,
    )

    df["rsi_momentum"] = df["rsi14"].diff()

    return df


# =========================================================
# AVERAGE TRUE RANGE
# =========================================================

def calculate_atr(df, period=14):
    previous_close = df["close"].shift(1)

    true_range = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - previous_close).abs(),
            (df["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(
        axis=1,
        skipna=True,
    )

    df["atr14"] = true_range.ewm(
        alpha=1 / period,
        adjust=False,
        min_periods=period,
    ).mean()

    return df


# =========================================================
# VOLUME ANALYSIS
# =========================================================

def calculate_volume_indicators(df):
    df["volume_sma20"] = df["volume"].rolling(
        window=20,
        min_periods=20,
    ).mean()

    df["volume_ratio"] = (
        df["volume"]
        / df["volume_sma20"].replace(
            0,
            np.nan,
        )
    )

    return df


# =========================================================
# TREND CLASSIFICATION
# =========================================================

def calculate_trend(df):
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

    return df


# =========================================================
# MAIN INDICATOR FUNCTION
# =========================================================

def calculate_indicators(df):
    """
    Calculate MarketScope technical indicators.

    Required input:
        open, high, low, close, volume

    Output:
        ema20, ema50, ema200
        rsi14, rsi_momentum
        atr14
        volume_sma20, volume_ratio
        trend

    Note:
        Forex volume is zero in the current data feed.
        Forex scoring must not depend on volume_ratio.
    """

    data = validate_input_data(
        df
    )

    data = calculate_emas(
        data
    )

    data = calculate_rsi(
        data,
        period=14,
    )

    data = calculate_atr(
        data,
        period=14,
    )

    data = calculate_volume_indicators(
        data
    )

    data = calculate_trend(
        data
    )

    # Replace any remaining infinite values.
    numeric_columns = data.select_dtypes(
        include=[np.number]
    ).columns

    data[numeric_columns] = data[
        numeric_columns
    ].replace(
        [np.inf, -np.inf],
        np.nan,
    )

    return data
