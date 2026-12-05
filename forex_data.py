
import os
import requests
import pandas as pd

API_URL = "https://api.twelvedata.com/time_series"

FOREX_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "EUR/GBP",
    "USD/CHF",
    "EUR/CHF",
]

def get_forex_data(symbol, interval="1min", outputsize=5000):

    api_key = os.getenv("TWELVE_DATA_API_KEY")

    if not api_key:
        raise ValueError("TWELVE_DATA_API_KEY is missing")

    if interval != "1min":
        raise ValueError("This module requests 1min data only")

    params = {
        "symbol": symbol,
        "interval": "1min",
        "outputsize": min(outputsize, 5000),
        "timezone": "UTC",
        "apikey": api_key,
    }

    response = requests.get(
        API_URL,
        params=params,
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    if data.get("status") == "error" or "values" not in data:
        raise ValueError(
            f"Twelve Data error for {symbol}: "
            f"{data.get('message', data)}"
        )

    df = pd.DataFrame(data["values"])

    df = df.rename(columns={
        "datetime": "open_time"
    })

    for column in ["open", "high", "low", "close"]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce"
        )

    df["open_time"] = pd.to_datetime(
        df["open_time"],
        utc=True
    )

    df["volume"] = 0.0

    df = df.dropna(
        subset=["open_time", "open", "high", "low", "close"]
    )

    df = df.sort_values("open_time")
    df = df.drop_duplicates("open_time")
    df = df.reset_index(drop=True)

    return df[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume"
    ]]


def resample_forex_data(df, timeframe):

    if timeframe not in ["5min", "15min"]:
        raise ValueError("Unsupported timeframe")

    data = df.copy()

    data = data.set_index("open_time")

    result = data.resample(
        timeframe,
        label="left",
        closed="left"
    ).agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum"
    })

    result = result.dropna(
        subset=["open", "high", "low", "close"]
    )

    result = result.reset_index()

    return result
