
import time
import logging
from datetime import datetime, timedelta, timezone

import requests
import pandas as pd

from indicators import calculate_indicators


# ==========================================
# CONFIGURATION
# ==========================================

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

DAYS_TO_TEST = 7

INTERVALS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
}

EMA_PERIODS = [20, 50, 200]

ATR_MULTIPLIER = 1.5
TP1_R = 2.0
TP2_R = 3.0
TP3_R = 4.0

# Estimated trading costs per side.
# Adjust these to match the exchange and account.
FEE_RATE = 0.001
SLIPPAGE_RATE = 0.0005

BINANCE_URL = "https://api.binance.com/api/v3/klines"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logger = logging.getLogger(__name__)


# ==========================================
# HISTORICAL MARKET DATA
# ==========================================

def get_historical_data(symbol, interval, days):

    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=days)

    start_ms = int(start_time.timestamp() * 1000)
    end_ms = int(end_time.timestamp() * 1000)

    all_rows = []

    while start_ms < end_ms:

        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": start_ms,
            "endTime": end_ms,
            "limit": 1000,
        }

        response = requests.get(
            BINANCE_URL,
            params=params,
            timeout=20
        )

        response.raise_for_status()

        rows = response.json()

        if not rows:
            break

        all_rows.extend(rows)

        last_open_time = rows[-1][0]
        next_start = last_open_time + INTERVALS[interval]

        if next_start <= start_ms:
            break

        start_ms = next_start

        time.sleep(0.15)

    if not all_rows:
        raise ValueError(
            f"No historical data received for {symbol} {interval}"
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
        "taker_buy_volume",
        "taker_buy_quote_volume",
        "ignore",
    ]

    df = pd.DataFrame(all_rows, columns=columns)

    df["open_time"] = pd.to_datetime(
        df["open_time"],
        unit="ms",
        utc=True
    )

    numeric_columns = [
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]

    for column in numeric_columns:
        df[column] = pd.to_numeric(df[column])

    df = df[
        ["open_time", "open", "high", "low", "close", "volume"]
    ]

    df = df.drop_duplicates("open_time")
    df = df.sort_values("open_time").reset_index(drop=True)

    # Remove the currently unfinished candle.
    now = pd.Timestamp.now(tz="UTC")

    candle_duration = pd.Timedelta(
        milliseconds=INTERVALS[interval]
    )

    df = df[
        df["open_time"] + candle_duration <= now
    ].copy()

    return df.reset_index(drop=True)


# ==========================================
# INDICATORS
# ==========================================

def prepare_timeframe(df, interval):

    df = calculate_indicators(df.copy())

    duration = pd.Timedelta(
        milliseconds=INTERVALS[interval]
    )

    # Indicators become available only after candle closes.
    df["available_at"] = df["open_time"] + duration

    return df


# ==========================================
# COMBINE TIMEFRAMES
# ==========================================

def prepare_backtest_data(symbol):

    logger.info(f"Downloading historical data: {symbol}")

    data_1m = get_historical_data(
        symbol, "1m", DAYS_TO_TEST
    )

    data_5m = get_historical_data(
        symbol, "5m", DAYS_TO_TEST
    )

    data_15m = get_historical_data(
        symbol, "15m", DAYS_TO_TEST
    )

    data_1m = prepare_timeframe(data_1m, "1m")
    data_5m = prepare_timeframe(data_5m, "5m")
    data_15m = prepare_timeframe(data_15m, "15m")

    data_1m["signal_time"] = (
        data_1m["open_time"]
        + pd.Timedelta(minutes=1)
    )

    data_5m = data_5m[
        ["available_at", "trend"]
    ].rename(columns={
        "trend": "trend_5m"
    })

    data_15m = data_15m[
        ["available_at", "trend"]
    ].rename(columns={
        "trend": "trend_15m"
    })

    merged = pd.merge_asof(
        data_1m.sort_values("signal_time"),
        data_5m.sort_values("available_at"),
        left_on="signal_time",
        right_on="available_at",
        direction="backward"
    )

    merged = pd.merge_asof(
        merged.sort_values("signal_time"),
        data_15m.sort_values("available_at"),
        left_on="signal_time",
        right_on="available_at",
        direction="backward"
    )

    return merged.reset_index(drop=True)


# ==========================================
# SIGNAL CONDITIONS
# ==========================================

def get_signal(row):

    required = [
        "trend_15m",
        "trend_5m",
        "close",
        "EMA_20",
        "RSI",
        "ATR",
    ]

    if any(column not in row.index for column in required):
        return None

    if pd.isna(row["ATR"]) or row["ATR"] <= 0:
        return None

    if pd.isna(row["EMA_20"]) or pd.isna(row["RSI"]):
        return None

    if (
        row["trend_15m"] == "BULLISH"
        and row["trend_5m"] == "BULLISH"
        and row["close"] > row["EMA_20"]
        and 50 <= row["RSI"] <= 70
    ):
        return "LONG"

    if (
        row["trend_15m"] == "BEARISH"
        and row["trend_5m"] == "BEARISH"
        and row["close"] < row["EMA_20"]
        and 30 <= row["RSI"] <= 50
    ):
        return "SHORT"

    return None


# ==========================================
# TRADE SIMULATION
# ==========================================

def simulate_trade(df, signal_index, direction):

    if signal_index + 1 >= len(df):
        return None

    signal_row = df.iloc[signal_index]

    # Enter at the next candle open to avoid look-ahead.
    entry_row = df.iloc[signal_index + 1]

    entry = float(entry_row["open"])
    atr = float(signal_row["ATR"])

    if atr <= 0:
        return None

    risk = atr * ATR_MULTIPLIER

    if direction == "LONG":

        entry = entry * (1 + SLIPPAGE_RATE)

        stop = entry - risk
        tp1 = entry + (risk * TP1_R)
        tp2 = entry + (risk * TP2_R)
        tp3 = entry + (risk * TP3_R)

    else:

        entry = entry * (1 - SLIPPAGE_RATE)

        stop = entry + risk
        tp1 = entry - (risk * TP1_R)
        tp2 = entry - (risk * TP2_R)
        tp3 = entry - (risk * TP3_R)

    exit_price = None
    exit_reason = "OPEN"
    exit_index = None

    highest_target = 0

    for j in range(signal_index + 1, len(df)):

        candle = df.iloc[j]

        high = float(candle["high"])
        low = float(candle["low"])

        if direction == "LONG":

            # Conservative rule: if stop and target
            # occur in the same candle, count the stop.
            if low <= stop:
                exit_price = stop
                exit_reason = "SL"
                exit_index = j
                break

            if high >= tp3:
                highest_target = 3
            elif high >= tp2:
                highest_target = max(highest_target, 2)
            elif high >= tp1:
                highest_target = max(highest_target, 1)

            if highest_target > 0:
                target_prices = {
                    1: tp1,
                    2: tp2,
                    3: tp3,
                }

                exit_price = target_prices[highest_target]
                exit_reason = f"TP{highest_target}"
                exit_index = j
                break

        else:

            if high >= stop:
                exit_price = stop
                exit_reason = "SL"
                exit_index = j
                break

            if low <= tp3:
                highest_target = 3
            elif low <= tp2:
                highest_target = max(highest_target, 2)
            elif low <= tp1:
                highest_target = max(highest_target, 1)

            if highest_target > 0:
                target_prices = {
                    1: tp1,
                    2: tp2,
                    3: tp3,
                }

                exit_price = target_prices[highest_target]
                exit_reason = f"TP{highest_target}"
                exit_index = j
                break

    if exit_price is None:
        # Mark the final open position at the last close.
        exit_price = float(df.iloc[-1]["close"])
        exit_reason = "END_OF_DATA"
        exit_index = len(df) - 1

    if direction == "LONG":
        gross_return = (exit_price - entry) / entry
    else:
        gross_return = (entry - exit_price) / entry

    net_return = (
        gross_return
        - (2 * FEE_RATE)
        - (2 * SLIPPAGE_RATE)
    )

    r_multiple = net_return / (risk / entry)

    return {
        "direction": direction,
        "entry_time": entry_row["open_time"],
        "exit_time": df.iloc[exit_index]["open_time"],
        "entry": entry,
        "stop_loss": stop,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "exit_price": exit_price,
        "exit_reason": exit_reason,
        "gross_return_pct": gross_return * 100,
        "net_return_pct": net_return * 100,
        "R_multiple": r_multiple,
    }


# ==========================================
# BACKTEST ENGINE
# ==========================================

def backtest_symbol(symbol):

    df = prepare_backtest_data(symbol)

    trades = []

    i = 200

    while i < len(df) - 1:

        row = df.iloc[i]

        direction = get_signal(row)

        if direction is None:
            i += 1
            continue

        trade = simulate_trade(
            df,
            i,
            direction
        )

        if trade is None:
            i += 1
            continue

        trade["symbol"] = symbol
        trades.append(trade)

        # Do not open another trade while this
        # simulated position is still active.
        exit_time = trade["exit_time"]

        next_index = i + 1

        while (
            next_index < len(df)
            and df.iloc[next_index]["open_time"] <= exit_time
        ):
            next_index += 1

        i = next_index

    return trades


# ==========================================
# PERFORMANCE METRICS
# ==========================================

def calculate_metrics(trades):

    if not trades:
        return {
            "trades": 0,
            "win_rate": 0,
            "profit_factor": 0,
            "net_return_pct": 0,
            "average_R": 0,
            "max_drawdown_pct": 0,
        }

    df = pd.DataFrame(trades)

    returns = df["net_return_pct"] / 100

    wins = df[df["R_multiple"] > 0]
    losses = df[df["R_multiple"] <= 0]

    gross_profit = wins["R_multiple"].sum()
    gross_loss = abs(losses["R_multiple"].sum())

    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0
        else float("inf")
    )

    equity = (1 + returns).cumprod()

    peak = equity.cummax()

    drawdown = (equity / peak) - 1

    return {
        "trades": len(df),
        "win_rate": round(
            len(wins) / len(df) * 100, 2
        ),
        "profit_factor": round(
            profit_factor, 3
        ),
        "net_return_pct": round(
            (equity.iloc[-1] - 1) * 100, 2
        ),
        "average_R": round(
            df["R_multiple"].mean(), 3
        ),
        "max_drawdown_pct": round(
            drawdown.min() * 100, 2
        ),
    }


# ==========================================
# RUN ALL BACKTESTS
# ==========================================

def main():

    all_trades = []

    print("\nPRIVATE MARKET SIGNALS")
    print("HISTORICAL BACKTEST")
    print("============================")

    for symbol in SYMBOLS:

        try:

            print(f"\nTesting {symbol}...")

            trades = backtest_symbol(symbol)

            all_trades.extend(trades)

            metrics = calculate_metrics(trades)

            print(f"Trades: {metrics['trades']}")
            print(f"Win rate: {metrics['win_rate']}%")
            print(f"Profit factor: {metrics['profit_factor']}")
            print(f"Net return: {metrics['net_return_pct']}%")
            print(f"Average R: {metrics['average_R']}")
            print(
                f"Max drawdown: "
                f"{metrics['max_drawdown_pct']}%"
            )

        except Exception as error:

            logger.exception(
                f"Backtest failed for {symbol}: {error}"
            )

    if all_trades:

        trades_df = pd.DataFrame(all_trades)

        trades_df.to_csv(
            "backtest_trades.csv",
            index=False
        )

        summary = calculate_metrics(all_trades)

        print("\n============================")
        print("OVERALL RESULTS")
        print("============================")

        for key, value in summary.items():
            print(f"{key}: {value}")

        print("\nResults saved to backtest_trades.csv")

    else:

        print("\nNo trades were generated.")


if __name__ == "__main__":
    main()
