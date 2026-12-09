
import os
import logging
import pandas as pd

from datetime import datetime, timezone

import config
from http_client import ApiError, RateLimiter, request_json


API_URL = config.TWELVE_DATA_URL

logger = logging.getLogger("MarketScope.ForexData")

FOREX_SYMBOLS = list(config.FOREX_SYMBOLS)

# Client-side limiter so a scan of several pairs never exceeds the plan's
# per-minute allowance. Shared by scans, monitoring and /testforex.
_limiter = RateLimiter(config.TWELVE_DATA_MAX_PER_MINUTE, 60.0)

# Requests made today (UTC), logged so credit usage is visible.
_usage = {"day": None, "count": 0}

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

    if df is None or df.empty:
        raise ValueError(
            f"No Forex data received for {symbol}"
        )

    missing = [
        column
        for column in required
        if column not in df.columns
    ]

    if missing:
        raise ValueError(
            f"Missing Forex columns for {symbol}: {missing}"
        )

    data = df.copy()

    data["open_time"] = pd.to_datetime(
        data["open_time"],
        utc=True,
        errors="coerce",
    )

    for column in [
        "open",
        "high",
        "low",
        "close",
    ]:
        data[column] = pd.to_numeric(
            data[column],
            errors="coerce",
        )

    data = data.replace(
        [float("inf"), float("-inf")],
        float("nan"),
    )

    data = data.dropna(
        subset=required
    )

    valid_prices = (
        (data["open"] > 0)
        & (data["high"] > 0)
        & (data["low"] > 0)
        & (data["close"] > 0)
    )

    valid_relationships = (
        (data["high"] >= data["low"])
        & (data["high"] >= data["open"])
        & (data["high"] >= data["close"])
        & (data["low"] <= data["open"])
        & (data["low"] <= data["close"])
    )

    data = data.loc[
        valid_prices & valid_relationships
    ].copy()

    data = data.sort_values(
        "open_time"
    )

    data = data.drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    if "volume" not in data.columns:
        data["volume"] = 0.0
    else:
        data["volume"] = pd.to_numeric(
            data["volume"],
            errors="coerce",
        ).fillna(0.0)

        data["volume"] = data["volume"].replace(
            [float("inf"), float("-inf")],
            0.0,
        )

        data["volume"] = data["volume"].clip(
            lower=0
        )

    data = data.reset_index(
        drop=True
    )

    if data.empty:
        raise ValueError(
            f"No valid Forex OHLC candles for {symbol}"
        )

    return data[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]]


# =========================================================
# REQUEST ACCOUNTING AND RATE LIMITS
# =========================================================

def _count_request():
    today = datetime.now(timezone.utc).date().isoformat()

    if _usage["day"] != today:
        _usage["day"] = today
        _usage["count"] = 0

    _usage["count"] += 1

    logger.info(
        "Twelve Data requests today (UTC): %s", _usage["count"]
    )


def _before_attempt():
    _limiter.acquire()
    _count_request()


def _is_rate_limited(payload):
    return (
        isinstance(payload, dict)
        and payload.get("status") == "error"
        and str(payload.get("code")) == "429"
    )


# =========================================================
# FETCH FOREX DATA
# =========================================================

def get_forex_data(
    symbol,
    interval="1min",
    outputsize=5000,
):
    api_key = os.getenv(
        "TWELVE_DATA_API_KEY"
    )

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
        payload = request_json(
            API_URL,
            params=params,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            max_attempts=config.HTTP_MAX_ATTEMPTS,
            base_delay=max(config.HTTP_BASE_DELAY, 2.0),
            max_delay=config.HTTP_MAX_DELAY,
            label=f"Twelve Data {symbol}",
            body_check=_is_rate_limited,
            before_attempt=_before_attempt,
        )

    except ApiError as exc:
        logger.error("Twelve Data request failed: %s", exc)

        raise RuntimeError(
            f"Could not retrieve Twelve Data for {symbol}: {exc}"
        ) from None

    if not isinstance(payload, dict):
        raise ValueError(
            f"Unexpected Twelve Data response for {symbol}"
        )

    if (
        payload.get("status") == "error"
        or "values" not in payload
    ):
        message = payload.get(
            "message",
            "Unknown Twelve Data error",
        )

        logger.error(
            "Twelve Data error for %s: %s",
            symbol,
            message,
        )

        raise ValueError(
            f"Twelve Data error for {symbol}: {message}"
        )

    values = payload.get("values")

    if not isinstance(values, list) or not values:
        raise ValueError(
            f"No Forex candles returned for {symbol}"
        )

    df = pd.DataFrame(values)

    if "datetime" not in df.columns:
        raise ValueError(
            f"Missing datetime column for {symbol}"
        )

    df = df.rename(
        columns={
            "datetime": "open_time",
        }
    )

    # Forex does not have centralized exchange volume.
    df["volume"] = 0.0

    df = validate_ohlc(
        df,
        symbol,
    )

    # Only use fully closed 1-minute candles.
    now = pd.Timestamp.now(
        tz="UTC"
    )

    current_minute = now.floor("min")

    df = df[
        df["open_time"] < current_minute
    ].copy()

    df = df.reset_index(
        drop=True
    )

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

class InsufficientDataError(ValueError):
    """Not enough complete candles to build a timeframe (expected, not a bug)."""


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

    minutes_required = timeframe_minutes[
        timeframe
    ]

    data = validate_ohlc(
        df,
        "resampling",
    )

    data = data.sort_values(
        "open_time"
    ).reset_index(
        drop=True
    )

    # Group each 1m candle into its timeframe bucket.
    data["bucket"] = data["open_time"].dt.floor(
        timeframe
    )

    # Build exact expected timestamps for each bucket.
    source_times = set(
        data["open_time"].tolist()
    )

    complete_buckets = []

    for bucket_start in data["bucket"].drop_duplicates():
        expected_times = {
            bucket_start + pd.Timedelta(minutes=i)
            for i in range(minutes_required)
        }

        if expected_times.issubset(source_times):
            complete_buckets.append(
                bucket_start
            )

    if not complete_buckets:
        raise InsufficientDataError(
            f"No complete {timeframe} Forex candles available"
        )

    # Aggregate OHLC only after identifying complete buckets.
    grouped = data[
        data["bucket"].isin(complete_buckets)
    ].groupby(
        "bucket",
        sort=True,
    )

    result = grouped.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )

    result = result.reset_index()

    result = result.rename(
        columns={
            "bucket": "open_time",
        }
    )

    result = result.dropna(
        subset=[
            "open",
            "high",
            "low",
            "close",
        ]
    )

    result = result.sort_values(
        "open_time"
    ).reset_index(
        drop=True
    )

    if result.empty:
        raise InsufficientDataError(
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
