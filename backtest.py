
import time
from pathlib import Path

import requests
import pandas as pd
import numpy as np

from indicators import calculate_indicators


# ==========================================================
# CONFIGURATION
# ==========================================================

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

DAYS_BACK = 7

BASE_URL = "https://api.binance.com/api/v3/klines"

INTERVALS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
}

EMA_COLUMN = "EMA20"
RSI_COLUMN = "RSI"
ATR_COLUMN = "ATR"

STOP_ATR_MULTIPLIER = 1.5

TP_LEVELS = [2.0, 3.0, 4.0]

# Estimated costs. These are assumptions, not verified
# exchange fees or actual historical execution costs.
FEE_RATE = 0.001
SLIPPAGE_RATE = 0.0005

OUTPUT_DIR = Path(__file__).resolve().parent / "backtest_results"


# ==========================================================
# HISTORICAL DATA
# ==========================================================

def get_historical_data(symbol, interval, days=DAYS_BACK):

    print(f"Downloading {symbol} {interval} data...")

    interval_ms = INTERVALS[interval]

    end_time = int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)
    start_time = end_time - days * 24 * 60 * 60 * 1000

    all_candles = []

    current_start = start_time

    while current_start < end_time:

        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": current_start,
            "endTime": end_time,
            "limit": 1000,
        }

        response = requests.get(
            BASE_URL,
            params=params,
            timeout=30
        )

        response.raise_for_status()

        candles = response.json()

        if not candles:
            break

        all_candles.extend(candles)

        last_open_time = candles[-1][0]
        next_start = last_open_time + interval_ms

        if next_start <= current_start:
            break

        current_start = next_start

        time.sleep(0.15)

    if not all_candles:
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
        "taker_buy_base",
        "taker_buy_quote",
        "ignore",
    ]

    df = pd.DataFrame(
        all_candles,
        columns=columns
    )

    df = df[
        ["open_time", "open", "high", "low", "close", "volume"]
    ].copy()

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
            errors="coerce"
        )

    df["open_time"] = pd.to_datetime(
        df["open_time"],
        unit="ms",
        utc=True
    )

    # Exclude candles that have not fully closed.
    now = pd.Timestamp.now(tz="UTC")

    df["available_at"] = (
        df["open_time"] +
        pd.to_timedelta(interval_ms, unit="ms")
    )

    df = df[df["available_at"] <= now]

    df = df.dropna()
    df = df.drop_duplicates(subset=["open_time"])
    df = df.sort_values("open_time")
    df = df.reset_index(drop=True)

    print(f"Downloaded {len(df)} closed candles.")

    return df


# ==========================================================
# INDICATORS
# ==========================================================

def prepare_timeframe(df):

    result = calculate_indicators(df.copy())

    required_columns = [
        "EMA20",
        "EMA50",
        "EMA200",
        "RSI",
        "ATR",
        "trend",
    ]

    missing = [
        column
        for column in required_columns
        if column not in result.columns
    ]

    if missing:
        raise ValueError(
            f"Missing indicator columns: {missing}"
        )

    result = result.copy()

    result["available_at"] = df["available_at"].values

    result = result.dropna(
        subset=[
            "EMA20",
            "EMA50",
            "EMA200",
            "RSI",
            "ATR",
        ]
    )

    return result.reset_index(drop=True)


# ==========================================================
# TIMEFRAME MERGING
# ==========================================================

def prepare_backtest_data(symbol):

    data_1m = get_historical_data(symbol, "1m")
    data_5m = get_historical_data(symbol, "5m")
    data_15m = get_historical_data(symbol, "15m")

    data_1m = prepare_timeframe(data_1m)
    data_5m = prepare_timeframe(data_5m)
    data_15m = prepare_timeframe(data_15m)

    # A 1m signal is evaluated only after its candle closes.
    left = data_1m.copy()

    left["signal_time"] = left["available_at"]

    left = left.drop(
        columns=["available_at"]
    )

    # Keep only the higher-timeframe information needed.
    right_5m = data_5m[
        ["available_at", "trend"]
    ].rename(
        columns={
            "available_at": "available_5m",
            "trend": "trend_5m",
        }
    )

    right_15m = data_15m[
        ["available_at", "trend"]
    ].rename(
        columns={
            "available_at": "available_15m",
            "trend": "trend",
        }
    )

    # Use only candles that had already closed at signal time.
    merged = pd.merge_asof(
        left.sort_values("signal_time"),
        right_5m.sort_values("available_5m"),
        left_on="signal_time",
        right_on="available_5m",
        direction="backward",
    )

    merged = pd.merge_asof(
        merged.sort_values("signal_time"),
        right_15m.sort_values("available_15m"),
        left_on="signal_time",
        right_on="available_15m",
        direction="backward",
    )

    merged = merged.rename(
        columns={"trend": "trend_15m"}
    )

    merged = merged.dropna(
        subset=["trend_5m", "trend_15m"]
    )

    return merged.reset_index(drop=True), data_1m


# ==========================================================
# SIGNAL GENERATION
# ==========================================================

def get_signal(row):

    required = [
        "close",
        EMA_COLUMN,
        RSI_COLUMN,
        ATR_COLUMN,
        "trend_5m",
        "trend_15m",
    ]

    for column in required:
        if column not in row.index:
            return None

        if pd.isna(row[column]):
            return None

    price = float(row["close"])
    ema20 = float(row[EMA_COLUMN])
    rsi = float(row[RSI_COLUMN])
    atr = float(row[ATR_COLUMN])

    if atr <= 0:
        return None

    trend_5m = str(row["trend_5m"]).upper()
    trend_15m = str(row["trend_15m"]).upper()

    if (
        trend_5m == "BULLISH"
        and trend_15m == "BULLISH"
        and price > ema20
        and 50 <= rsi <= 70
    ):
        return "LONG"

    if (
        trend_5m == "BEARISH"
        and trend_15m == "BEARISH"
        and price < ema20
        and 30 <= rsi <= 50
    ):
        return "SHORT"

    return None


# ==========================================================
# TRADE SIMULATION
# ==========================================================

def simulate_trade(df, signal_index, direction):

    if signal_index + 1 >= len(df):
        return None

    signal_row = df.iloc[signal_index]

    # Entry occurs at the next 1m candle open.
    entry_row = df.iloc[signal_index + 1]

    raw_entry = float(entry_row["open"])
    atr = float(signal_row[ATR_COLUMN])

    if atr <= 0 or raw_entry <= 0:
        return None

    if direction == "LONG":
        entry = raw_entry * (1 + SLIPPAGE_RATE)
        stop_loss = entry - STOP_ATR_MULTIPLIER * atr
        risk = entry - stop_loss

        targets = [
            entry + risk * multiplier
            for multiplier in TP_LEVELS
        ]

    else:
        entry = raw_entry * (1 - SLIPPAGE_RATE)
        stop_loss = entry + STOP_ATR_MULTIPLIER * atr
        risk = stop_loss - entry

        targets = [
            entry - risk * multiplier
            for multiplier in TP_LEVELS
        ]

    if risk <= 0:
        return None

    remaining_fraction = 1.0
    total_r = 0.0
    target_hits = 0

    exit_price = None
    exit_time = None
    exit_reason = None

    # Start from the entry candle.
    for index in range(signal_index + 1, len(df)):

        candle = df.iloc[index]

        high = float(candle["high"])
        low = float(candle["low"])

        # Conservative rule:
        # If stop and target are both touched in one candle,
        # assume the stop was hit first.

        if direction == "LONG":

            if low <= stop_loss:
                exit_price = stop_loss
                exit_time = candle["open_time"]
                exit_reason = "STOP_LOSS"
                break

            for target_index, target in enumerate(targets):

                if target_index < target_hits:
                    continue

                if high >= target:

                    fraction = 1.0 / 3.0

                    adjusted_exit = (
                        target * (1 - SLIPPAGE_RATE)
                    )

                    adjusted_entry = entry

                    gross_pnl = (
                        adjusted_exit - adjusted_entry
                    )

                    fees = (
                        adjusted_entry + adjusted_exit
                    ) * FEE_RATE

                    net_pnl = gross_pnl - fees

                    total_r += (
                        net_pnl * fraction / risk
                    )

                    remaining_fraction -= fraction
                    target_hits += 1

        else:

            if high >= stop_loss:
                exit_price = stop_loss
                exit_time = candle["open_time"]
                exit_reason = "STOP_LOSS"
                break

            for target_index, target in enumerate(targets):

                if target_index < target_hits:
                    continue

                if low <= target:

                    fraction = 1.0 / 3.0

                    adjusted_exit = (
                        target * (1 + SLIPPAGE_RATE)
                    )

                    adjusted_entry = entry

                    gross_pnl = (
                        adjusted_entry - adjusted_exit
                    )

                    fees = (
                        adjusted_entry + adjusted_exit
                    ) * FEE_RATE

                    net_pnl = gross_pnl - fees

                    total_r += (
                        net_pnl * fraction / risk
                    )

                    remaining_fraction -= fraction
                    target_hits += 1

        if target_hits == 3:
            exit_price = targets[2]
            exit_time = candle["open_time"]
            exit_reason = "ALL_TARGETS"
            break

    # Close any remaining position at stop or end of data.
    if remaining_fraction > 0:

        if exit_price is None:

            last_candle = df.iloc[-1]

            exit_price = float(last_candle["close"])
            exit_time = last_candle["open_time"]
            exit_reason = "END_OF_DATA"

        if direction == "LONG":

            adjusted_exit = (
                exit_price * (1 - SLIPPAGE_RATE)
            )

            gross_pnl = adjusted_exit - entry

        else:

            adjusted_exit = (
                exit_price * (1 + SLIPPAGE_RATE)
            )

            gross_pnl = entry - adjusted_exit

        fees = (
            entry + adjusted_exit
        ) * FEE_RATE

        net_pnl = gross_pnl - fees

        total_r += (
            net_pnl * remaining_fraction / risk
        )

    return {
        "direction": direction,
        "entry_time": entry_row["open_time"],
        "exit_time": exit_time,
        "entry": entry,
        "stop_loss": stop_loss,
        "tp1": targets[0],
        "tp2": targets[1],
        "tp3": targets[2],
        "targets_hit": target_hits,
        "exit_reason": exit_reason,
        "result_r": total_r,
    }


# ==========================================================
# BACKTEST ENGINE
# ==========================================================

def run_symbol_backtest(symbol):

    print("\n" + "=" * 50)
    print(f"BACKTEST: {symbol}")
    print("=" * 50)

    signals, candles = prepare_backtest_data(symbol)

    trades = []

    # Start after sufficient indicator warm-up.
    start_index = 200

    for index in range(start_index, len(signals)):

        row = signals.iloc[index]

        direction = get_signal(row)

        if direction is None:
            continue

        # Match the signal candle to the 1m candle data.
        signal_time = row["signal_time"]

        matching = candles.index[
            candles["available_at"] == signal_time
        ]

        if len(matching) == 0:
            continue

        candle_index = int(matching[0])

        trade = simulate_trade(
            candles,
            candle_index,
            direction
        )

        if trade is not None:

            trade["symbol"] = symbol

            trades.append(trade)

    return trades


# ==========================================================
# PERFORMANCE METRICS
# ==========================================================

def calculate_metrics(trades):

    if not trades:
        return {
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "total_r": 0.0,
            "profit_factor": 0.0,
            "max_drawdown_r": 0.0,
            "average_r": 0.0,
        }

    results = np.array(
        [trade["result_r"] for trade in trades],
        dtype=float
    )

    wins = results[results > 0]
    losses = results[results < 0]

    gross_profit = wins.sum()
    gross_loss = abs(losses.sum())

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = float("inf")
    else:
        profit_factor = 0.0

    equity = np.cumsum(results)

    # Drawdown measured in cumulative R, not account percentage.
    running_peak = np.maximum.accumulate(
        np.concatenate(([0.0], equity))
    )[1:]

    drawdown = running_peak - equity

    max_drawdown_r = (
        float(drawdown.max())
        if len(drawdown)
        else 0.0
    )

    return {
        "total_trades": len(results),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(results) * 100,
        "total_r": float(results.sum()),
        "profit_factor": float(profit_factor),
        "max_drawdown_r": max_drawdown_r,
        "average_r": float(results.mean()),
    }


# ==========================================================
# MAIN
# ==========================================================

def main():

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    all_trades = []

    print("\nPRIVATE MARKET SIGNALS")
    print("HISTORICAL BACKTEST")
    print(f"Period: {DAYS_BACK} days")
    print(f"Symbols: {', '.join(SYMBOLS)}")

    for symbol in SYMBOLS:

        try:

            trades = run_symbol_backtest(symbol)

            all_trades.extend(trades)

            metrics = calculate_metrics(trades)

            print("\nRESULTS:", symbol)
            print("-" * 40)

            for key, value in metrics.items():
                print(f"{key}: {value}")

        except Exception as error:

            print(
                f"\nERROR while testing {symbol}: {error}"
            )

    print("\n" + "=" * 50)
    print("OVERALL BACKTEST RESULTS")
    print("=" * 50)

    overall = calculate_metrics(all_trades)

    for key, value in overall.items():
        print(f"{key}: {value}")

    if all_trades:

        trades_df = pd.DataFrame(all_trades)

        output_file = OUTPUT_DIR / "backtest_trades.csv"

        trades_df.to_csv(
            output_file,
            index=False
        )

        print(
            f"\nTrade history saved to: {output_file}"
        )

    else:

        print("\nNo trades were generated.")

    print("\nBacktest completed.")


if __name__ == "__main__":
    main()
