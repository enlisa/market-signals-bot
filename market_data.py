
import logging
import time
import pandas as pd

from datetime import datetime, timezone

import config
from http_client import (
    ApiError,
    GeoBlockedError,
    request_json,
)

KLINES_PATH = "/api/v3/klines"
BOOK_TICKER_PATH = "/api/v3/ticker/bookTicker"

REQUEST_TIMEOUT = 15
MAX_LIMIT = 1000

# After the primary host is region-blocked (HTTP 451/403) the fallback is
# tried first for this many seconds, then the primary is probed again.
GEO_BLOCK_PREFERENCE_SECONDS = 600
TRANSIENT_PREFERENCE_SECONDS = 60

_monotonic = time.monotonic
_host_preference = {"host": None, "until": 0.0}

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

SUPPORTED_SYMBOLS = set(config.CRYPTO_SYMBOLS)

logger = logging.getLogger("MarketScope.MarketData")



# =========================================================
# BINANCE HOST FAILOVER
# =========================================================

def binance_hosts():
    hosts = []

    for host in (
        config.BINANCE_PRIMARY_URL,
        config.BINANCE_FALLBACK_URL,
    ):
        host = (host or "").rstrip("/")

        if host and host not in hosts:
            hosts.append(host)

    return hosts


def _ordered_hosts():
    hosts = binance_hosts()
    preferred = _host_preference["host"]

    if (
        preferred in hosts
        and _monotonic() < _host_preference["until"]
    ):
        hosts = [preferred] + [h for h in hosts if h != preferred]

    return hosts


def binance_get(path, params, label):
    """
    GET a public Binance market-data endpoint with retry/backoff on the
    primary host and automatic failover to data-api.binance.vision.
    """
    hosts = _ordered_hosts()
    last_error = None

    for position, host in enumerate(hosts):
        has_next = position < len(hosts) - 1

        try:
            data = request_json(
                host + path,
                params=params,
                timeout=REQUEST_TIMEOUT,
                # fail over sooner when another host is available
                max_attempts=(
                    2 if has_next else config.HTTP_MAX_ATTEMPTS
                ),
                base_delay=config.HTTP_BASE_DELAY,
                max_delay=config.HTTP_MAX_DELAY,
                label=f"Binance {label}",
            )

        except GeoBlockedError as exc:
            last_error = exc
            logger.warning(
                "Binance host blocked, failing over: %s", exc
            )

            if has_next:
                _host_preference["host"] = hosts[position + 1]
                _host_preference["until"] = (
                    _monotonic() + GEO_BLOCK_PREFERENCE_SECONDS
                )

            continue

        except ApiError as exc:
            last_error = exc

            if has_next:
                logger.warning(
                    "Binance host failed, trying fallback: %s", exc
                )
                _host_preference["host"] = hosts[position + 1]
                _host_preference["until"] = (
                    _monotonic() + TRANSIENT_PREFERENCE_SECONDS
                )
                continue

            break

        if position > 0:
            logger.info(
                "Binance data served by fallback host %s", host
            )

        return data

    raise RuntimeError(
        f"Could not retrieve Binance data ({label})"
    ) from last_error


def reset_host_preference():
    _host_preference["host"] = None
    _host_preference["until"] = 0.0


def get_book_ticker(symbol):
    symbol = str(symbol).upper()

    if symbol not in SUPPORTED_SYMBOLS:
        raise ValueError(f"Unsupported Crypto symbol: {symbol}")

    data = binance_get(
        BOOK_TICKER_PATH,
        {"symbol": symbol},
        f"bookTicker {symbol}",
    )

    try:
        bid = float(data["bidPrice"])
        ask = float(data["askPrice"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(
            f"Invalid Binance book ticker for {symbol}"
        ) from None

    if bid <= 0 or ask <= 0 or ask < bid:
        raise ValueError("Invalid Binance bid/ask quote")

    return {"bid": bid, "ask": ask, "spread": ask - bid}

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

    data = binance_get(
        KLINES_PATH,
        params,
        f"klines {symbol} {interval}",
    )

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
