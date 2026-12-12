"""
Twelve Data 15-minute candles for the 15M-ONLY strategy.

Requests ONLY interval=15min. The request, rate limiting and error
handling are the existing ones from forex_data.py (not modified). Only
fully closed candles are returned (open_time + 15 min <= now).
"""

import os

import pandas as pd

import config
import forex_data
from http_client import ApiError, request_json

INTERVAL = "15min"
CANDLE = pd.Timedelta(minutes=15)


def get_forex_data_15m(symbol, outputsize=600, now=None):
    api_key = os.getenv("TWELVE_DATA_API_KEY")

    if not api_key:
        raise ValueError("TWELVE_DATA_API_KEY is missing")

    if symbol not in forex_data.FOREX_SYMBOLS:
        raise ValueError(f"Unsupported Forex symbol: {symbol}")

    outputsize = int(outputsize)

    if not 1 <= outputsize <= forex_data.MAX_OUTPUTSIZE:
        raise ValueError("outputsize out of range")

    params = {
        "symbol": symbol,
        "interval": INTERVAL,
        "outputsize": outputsize,
        "timezone": "UTC",
        "format": "JSON",
    }

    try:
        payload = request_json(
            forex_data.API_URL,
            params=params,
            headers={"Authorization": f"apikey {api_key}"},
            timeout=forex_data.REQUEST_TIMEOUT,
            max_attempts=config.HTTP_MAX_ATTEMPTS,
            base_delay=max(config.HTTP_BASE_DELAY, 2.0),
            max_delay=config.HTTP_MAX_DELAY,
            label=f"Twelve Data {symbol} 15min",
            body_check=forex_data._is_rate_limited,
            before_attempt=forex_data._before_attempt,
        )

    except ApiError as exc:
        raise RuntimeError(
            f"Could not retrieve Twelve Data for {symbol}: {exc}"
        ) from None

    if not isinstance(payload, dict) or payload.get("status") == "error" \
            or "values" not in payload:
        message = (payload.get("message", "Unknown Twelve Data error")
                   if isinstance(payload, dict) else "Unexpected response")
        raise ValueError(f"Twelve Data error for {symbol}: {message}")

    values = payload.get("values")

    if not isinstance(values, list) or not values:
        raise ValueError(f"No Forex 15min candles returned for {symbol}")

    df = pd.DataFrame(values).rename(columns={"datetime": "open_time"})
    df["volume"] = 0.0
    df = forex_data.validate_ohlc(df, symbol)

    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")
    df = df[df["open_time"] + CANDLE <= now].reset_index(drop=True)

    if df.empty:
        raise ValueError(f"No fully closed 15min candles for {symbol}")

    return df[["open_time", "open", "high", "low", "close", "volume"]]
