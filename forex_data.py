
import os
import logging
import requests
import pandas as pd

API_URL = "https://api.twelvedata.com/time_series"

logger = logging.getLogger("MarketScope.ForexData")

FOREX_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "EUR/GBP",
    "USD/CHF",
    "EUR/CHF",
]

MAX_OUTPUTSIZE = 5000
REQUEST_TIMEOUT = 30


def get_forex_data(symbol, interval="1min", outputsize=5000):

    api_key = os.getenv("TWELVE_DATA_API_KEY")

    if not api_key:
        raise ValueError("TWELVE_DATA_API_KEY is missing")

    if symbol not in FOREX_SYMBOLS:
        raise ValueError(f"Unsupported Forex symbol: {symbol}")

    if interval != "1min":
        raise ValueError("This module requests 1min data only")

    try:
        outputsize = int(outputsize)
    except (TypeError, ValueError):
        raise ValueError("outputsize must be an integer")

    if not 1 <= outputsize <= MAX_OUTPUTSIZE:
        raise ValueError(
            f"outputsize must be between 1 and {MAX_OUTPUTSIZE}"
        )

    params = {
        "symbol": symbol,
        "interval": "1min",
        "outputsize": outputsize,
        "timezone": "UTC",
        "apikey": api_key,
    }

    try:
        response = requests.get(
            API_URL,
            params=params,
            timeout=REQUEST_TIMEOUT,
        )

    except requests.RequestException:
        logger.exception(
            "Network error requesting Forex data for %s",
            symbol,
        )
        raise RuntimeError(
            f"Could not connect to Twelve Data for {symbol}"
        ) from None

    # Avoid exposing the complete request URL,
    # because it contains the API key.
    if response.status_code != 200:
        logger.error(
            "Twelve Data HTTP error for %s: status %s",
            symbol,
            response.status_code,
        )
        raise RuntimeError(
            f"Twelve Data returned HTTP {response.status_code} "
            f"for {symbol}"
        )

    try:
        data = response.json()
    except ValueError:
        raise ValueError(
            f"Invalid JSON response from Twelve Data for {symbol}"
        ) from None

    if data.get("status") == "error" or "values" not in data:
        message = data.get(
            "message",
            "Unknown Twelve Data error",
        )

        raise ValueError(
            f"Twelve Data error for {symbol}: {message}"
        )

    if not data["values"]:
        raise ValueError(
            f"No Forex candles returned for {symbol}"
        )

    df = pd.DataFrame(data["values"])

    required_columns = [
        "datetime",
        "open",
        "high",
        "low",
        "close",
    ]

    missing = [
        column
        for column in required_columns
        if column not in df.columns
    ]

    if missing:
        raise ValueError(
            f"Missing columns from Twelve Data: {missing}"
        )

    df = df.rename(columns={
        "datetime": "open_time"
    })

    for column in ["open", "high", "low", "close"]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce",
        )

    df["open_time"] = pd.to_datetime(
        df["open_time"],
        utc=True,
        errors="coerce",
    )

    # Twelve Data Forex feed does not provide
    # centralized exchange volume.
    df["volume"] = 0.0

    df = df.dropna(
        subset=[
            "open_time",
            "open",
            "high",
            "low",
            "close",
        ]
    )

    df = df.sort_values("open_time")
    df = df.drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    df = df.reset_index(drop=True)

    if df.empty:
        raise ValueError(
            f"No valid Forex candles available for {symbol}"
        )

    # Validate OHLC relationships.
    invalid_candles = (
        (df["high"] < df["low"])
        | (df["high"] < df["open"])
        | (df["high"] < df["close"])
        | (df["low"] > df["open"])
        | (df["low"] > df["close"])
    )

    df = df.loc[~invalid_candles].reset_index(drop=True)

    if df.empty:
        raise ValueError(
            f"No valid OHLC candles available for {symbol}"
        )

    return df[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]]


def resample_forex_data(df, timeframe):

    if timeframe not in ["5min", "15min"]:
        raise ValueError("Unsupported timeframe")

    if df is None or df.empty:
        raise ValueError("Cannot resample empty Forex data")

    data = df.copy()

    required_columns = [
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]

    missing = [
        column
        for column in required_columns
        if column not in data.columns
    ]

    if missing:
        raise ValueError(
            f"Missing columns for resampling: {missing}"
        )

    data["open_time"] = pd.to_datetime(
        data["open_time"],
        utc=True,
        errors="coerce",
    )

    data = data.dropna(subset=["open_time"])

    data = data.sort_values("open_time")
    data = data.drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    data = data.set_index("open_time")

    result = data.resample(
        timeframe,
        label="left",
        closed="left",
    ).agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    })

    result = result.dropna(
        subset=["open", "high", "low", "close"]
    )

    result = result.reset_index()

    if result.empty:
        raise ValueError(
            f"No valid candles after {timeframe} resampling"
        )

    return result
