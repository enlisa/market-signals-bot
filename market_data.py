
import requests
import pandas as pd

BINANCE_URL = "https://api.binance.com/api/v3/klines"

def get_market_data(symbol, interval="15m", limit=250):
    params = {
        "symbol": symbol,
        "interval": interval,
        "limit": limit
    }

    response = requests.get(
        BINANCE_URL,
        params=params,
        timeout=15
    )
    response.raise_for_status()

    data = response.json()

    columns = [
        "open_time", "open", "high", "low",
        "close", "volume", "close_time",
        "quote_volume", "trades",
        "taker_buy_base", "taker_buy_quote",
        "ignore"
    ]

    df = pd.DataFrame(data, columns=columns)

    for column in ["open", "high", "low", "close", "volume"]:
        df[column] = pd.to_numeric(df[column])

    df["open_time"] = pd.to_datetime(
        df["open_time"], unit="ms", utc=True
    )

    return df[[
        "open_time", "open", "high",
        "low", "close", "volume"
    ]]
