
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

def get_forex_data(symbol, interval="1min", outputsize=250):
    api_key = os.getenv("TWELVE_DATA_API_KEY")

    if not api_key:
        raise ValueError("TWELVE_DATA_API_KEY is missing")

    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": outputsize,
        "timezone": "UTC",
        "apikey": api_key,
    }

    response = requests.get(
        API_URL,
        params=params,
        timeout=20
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
        df[column] = pd.to_numeric(df[column])

    df["volume"] = 0.0
    df["open_time"] = pd.to_datetime(
        df["open_time"], utc=True
    )

    df = df.sort_values("open_time").reset_index(drop=True)

    return df[[
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume"
    ]]
