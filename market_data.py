
import logging
import requests
import pandas as pd

from datetime import datetime, timezone

BINANCE_URL = "https://api.binance.com/api/v3/klines"

REQUEST_TIMEOUT = 15
MAX_LIMIT = 1000

SUPPORTED_INTERVALS = {
    "1m",
    "3m",
    "5m",
    "15m",
    "30m",
    "1h",
    "2h",
    "4h",
    "6h",
    "8h",
    "12h",
    "1d",
}

SUPPORTED_SYMBOLS = {
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
}

logger = logging.getLogger("MarketScope.MarketData")


# =========================================================
# FETCH CRYPTO MARKET DATA
# =========================================================

def get_market_data(
    symbol,
    interval="15m",
    limit=250,
):
    symbol = str(symbol).upper()
    interval = str(interval)

    if symbol not in SUPPORTED_SYMBOLS:
        raise ValueError(
            f"Unsupported Crypto symbol: {symbol}"
        )

    if interval not in SUPPORTED_INTERVALS:
        raise ValueError(
            f"Unsupported Binance interval: {interval}"
        )

    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError(
            "limit must be an integer"
        ) from None

    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(
            f"limit must be between 1 and {MAX_LIMIT}"
        )

    params = {
        "symbol": symbol,
        "interval": interval,
        "limit": limit,
    }

    try:
        response = requests.get(
            BINANCE_URL,
            params=params,
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

    except requests.RequestException:
        logger.exception(
            "Binance request failed for %s (%s)",
            symbol,
            interval,
        )

        raise RuntimeError(
            f"Could not retrieve Binance data for {symbol}"
        ) from None

    try:
        data = response.json()

    except ValueError:
        raise ValueError(
            f"Invalid Binance JSON response for {symbol}"
        ) from None

    if not isinstance(data, list):
        error_message = (
            data.get("msg", "Unknown Binance API error")
            if isinstance(data, dict)
            else "Unexpected Binance response"
        )

        raise ValueError(
            f"Binance API error for {symbol}: {error_message}"
        )

    if not data:
        raise ValueError(
            f"No Binance candles returned for {symbol}"
        )

    columns = [
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "close_time",
        "quote_volume",
        "trades",
        "taker_buy_base",
        "taker_buy_quote",
        "ignore",
    ]

    df = pd.DataFrame(
        data,
        columns=columns,
    )

    # Convert numeric fields.
    numeric_columns = [
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]

    for column in numeric_columns:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce",
        )

    df["open_time"] = pd.to_datetime(
        df["open_time"],
        unit="ms",
        utc=True,
        errors="coerce",
    )

    df["close_time"] = pd.to_datetime(
        df["close_time"],
        unit="ms",
        utc=True,
        errors="coerce",
    )

    # Remove invalid rows.
    df = df.dropna(
        subset=[
            "open_time",
            "close_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
        ]
    )

    # Reject invalid prices and negative volume.
    positive_prices = (
        (df["open"] > 0)
        & (df["high"] > 0)
        & (df["low"] > 0)
        & (df["close"] > 0)
        & (df["volume"] >= 0)
    )

    df = df.loc[positive_prices].copy()

    # Validate OHLC relationships.
    valid_candles = (
        (df["high"] >= df["low"])
        & (df["high"] >= df["open"])
        & (df["high"] >= df["close"])
        & (df["low"] <= df["open"])
        & (df["low"] <= df["close"])
    )

    df = df.loc[valid_candles].copy()

    # Keep only fully closed candles.
    now = pd.Timestamp(
        datetime.now(timezone.utc)
    )

    df = df[
        df["close_time"] < now
    ].copy()

    # Sort and remove duplicate candle timestamps.
    df = df.sort_values("open_time")

    df = df.drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    df = df.reset_index(drop=True)

    if df.empty:
        raise ValueError(
            f"No fully closed valid Binance candles "
            f"available for {symbol}"
        )

    logger.debug(
        "Retrieved %s closed candles for %s (%s)",
        len(df),
        symbol,
        interval,
    )

    # Preserve the output format used by the signal engines.
    return df[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]]
