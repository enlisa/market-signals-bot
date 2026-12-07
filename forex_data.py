
import os
import logging
import requests
import pandas as pd

from datetime import datetime, timedelta, timezone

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


# =========================================================
# DATA VALIDATION
# =========================================================

def validate_ohlc(df, symbol):
    required = [
        "open_time",
        "open",
        "high",
        "low",
        "close",
    ]

    missing = [
        column for column in required
        if column not in df.columns
    ]

    if missing:
        raise ValueError(
            f"Missing Forex columns for {symbol}: {missing}"
        )

    data = df.copy()

    for column in ["open", "high", "low", "close"]:
        data[column] = pd.to_numeric(
            data[column],
            errors="coerce",
        )

    data["open_time"] = pd.to_datetime(
        data["open_time"],
        utc=True,
        errors="coerce",
    )

    data = data.dropna(
        subset=[
            "open_time",
            "open",
            "high",
            "low",
            "close",
        ]
    )

    # Reject zero or negative prices.
    positive_prices = (
        (data["open"] > 0)
        & (data["high"] > 0)
        & (data["low"] > 0)
        & (data["close"] > 0)
    )

    data = data.loc[positive_prices].copy()

    # Validate candle relationships.
    valid_candles = (
        (data["high"] >= data["low"])
        & (data["high"] >= data["open"])
        & (data["high"] >= data["close"])
        & (data["low"] <= data["open"])
        & (data["low"] <= data["close"])
    )

    data = data.loc[valid_candles].copy()

    data = data.sort_values("open_time")

    data = data.drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    data = data.reset_index(drop=True)

    if data.empty:
        raise ValueError(
            f"No valid Forex OHLC candles for {symbol}"
        )

    if "volume" not in data.columns:
        data["volume"] = 0.0
    else:
        data["volume"] = pd.to_numeric(
            data["volume"],
            errors="coerce",
        ).fillna(0.0)

    return data[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]]


# =========================================================
# FETCH FOREX DATA
# =========================================================

def get_forex_data(
    symbol,
    interval="1min",
    outputsize=5000,
):

    api_key = os.getenv("TWELVE_DATA_API_KEY")

    if not api_key:
        raise ValueError(
            "TWELVE_DATA_API_KEY is missing"
        )

    if symbol not in FOREX_SYMBOLS:
        raise ValueError(
            f"Unsupported Forex symbol: {symbol}"
        )

    if interval != "1min":
        raise ValueError(
            "This module requests 1min data only"
        )

    try:
        outputsize = int(outputsize)
    except (TypeError, ValueError):
        raise ValueError(
            "outputsize must be an integer"
        ) from None

    if not 1 <= outputsize <= MAX_OUTPUTSIZE:
        raise ValueError(
            f"outputsize must be between 1 and "
            f"{MAX_OUTPUTSIZE}"
        )

    params = {
        "symbol": symbol,
        "interval": "1min",
        "outputsize": outputsize,
        "timezone": "UTC",
        "format": "JSON",
    }

    headers = {
        "Authorization": f"apikey {api_key}",
    }

    try:
        response = requests.get(
            API_URL,
            params=params,
            headers=headers,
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

    if response.status_code != 200:
        logger.error(
            "Twelve Data HTTP error for %s: status %s",
            symbol,
            response.status_code,
        )

        raise RuntimeError(
            f"Twelve Data returned HTTP "
            f"{response.status_code} for {symbol}"
        )

    try:
        data = response.json()

    except ValueError:
        raise ValueError(
            f"Invalid JSON response from Twelve Data "
            f"for {symbol}"
        ) from None

    if not isinstance(data, dict):
        raise ValueError(
            f"Unexpected Twelve Data response for {symbol}"
        )

    if data.get("status") == "error" or "values" not in data:

        message = data.get(
            "message",
            "Unknown Twelve Data error",
        )

        logger.error(
            "Twelve Data returned an error for %s: %s",
            symbol,
            message,
        )

        raise ValueError(
            f"Twelve Data error for {symbol}: {message}"
        )

    values = data.get("values")

    if not isinstance(values, list) or not values:
        raise ValueError(
            f"No Forex candles returned for {symbol}"
        )

    df = pd.DataFrame(values)

    if "datetime" not in df.columns:
        raise ValueError(
            f"Missing datetime column for {symbol}"
        )

    df = df.rename(columns={
        "datetime": "open_time",
    })

    # Forex has no centralized exchange volume.
    df["volume"] = 0.0

    df = validate_ohlc(df, symbol)

    # Only use fully closed 1-minute candles.
    now = datetime.now(timezone.utc)

    latest_completed_minute = pd.Timestamp(
        now.replace(second=0, microsecond=0)
    )

    # A candle opened at 13:06 is complete at 13:07.
    # A candle opened at 13:07 is still forming.
    df = df[
        df["open_time"] < latest_completed_minute
    ].copy()

    df = df.reset_index(drop=True)

    if df.empty:
        raise ValueError(
            f"No fully closed Forex candles for {symbol}"
        )

    return df[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]]


# =========================================================
# RESAMPLE FOREX DATA
# =========================================================

def resample_forex_data(df, timeframe):

    timeframe_minutes = {
        "5min": 5,
        "15min": 15,
    }

    if timeframe not in timeframe_minutes:
        raise ValueError(
            f"Unsupported timeframe: {timeframe}"
        )

    if df is None or df.empty:
        raise ValueError(
            "Cannot resample empty Forex data"
        )

    required_columns = [
        "open_time",
        "open",
        "high",
        "low",
        "close",
    ]

    missing = [
        column for column in required_columns
        if column not in df.columns
    ]

    if missing:
        raise ValueError(
            f"Missing columns for resampling: {missing}"
        )

    data = df.copy()

    data["open_time"] = pd.to_datetime(
        data["open_time"],
        utc=True,
        errors="coerce",
    )

    for column in ["open", "high", "low", "close"]:
        data[column] = pd.to_numeric(
            data[column],
            errors="coerce",
        )

    if "volume" not in data.columns:
        data["volume"] = 0.0

    data["volume"] = pd.to_numeric(
        data["volume"],
        errors="coerce",
    ).fillna(0.0)

    data = data.dropna(
        subset=[
            "open_time",
            "open",
            "high",
            "low",
            "close",
        ]
    )

    data = data.sort_values("open_time")

    data = data.drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    if data.empty:
        raise ValueError(
            "No valid Forex data available for resampling"
        )

    data = data.set_index("open_time")

    minutes_required = timeframe_minutes[timeframe]

    # Resample OHLC values.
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

    # Count actual one-minute candles in each group.
    counts = data["close"].resample(
        timeframe,
        label="left",
        closed="left",
    ).count()

    # Require every minute in the interval.
    # This prevents incomplete 5m/15m candles from
    # entering the indicator calculations.
    result["minute_count"] = counts

    result = result[
        result["minute_count"] == minutes_required
    ].copy()

    result = result.drop(
        columns=["minute_count"]
    )

    result = result.dropna(
        subset=[
            "open",
            "high",
            "low",
            "close",
        ]
    )

    result = result.reset_index()

    if result.empty:
        raise ValueError(
            f"No complete {timeframe} Forex candles available"
        )

    return result[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]]
