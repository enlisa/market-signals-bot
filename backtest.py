"""
MarketScope historical backtest (EXPLORATORY ONLY).

Fixes versus the audited version
  * Uses the column names indicators.py really produces (ema20, rsi14,
    atr14). The old EMA20/RSI/ATR names made the script fail immediately.
  * Entry rules match the live engine (strict RSI bounds).
  * One open position per symbol and the same post-close cooldown as the
    live tracker (the old version opened overlapping trades on every
    qualifying candle, inflating the trade count).
  * Explicit cost model (fees, slippage, spread) applied to every leg,
    and the same thirds scale-out accounting as the live tracker.
  * Results are shown net AND gross of costs, with a chronological
    in-sample / out-of-sample split and confidence intervals.

Limitations (read before trusting any number)
  * The Quality Score (>= 80) filter is NOT simulated; this tests the
    entry rules, stop and targets only.
  * Cost figures are ASSUMPTIONS, not verified exchange data.
  * A few days of one market regime is not statistical evidence of
    profitability. The output says so and never claims otherwise.
  * Candle high/low ordering inside a candle is unknown; the stop is
    assumed to be hit first (conservative).
"""

import json
import os
import time
from dataclasses import dataclass
from math import sqrt
from pathlib import Path

import numpy as np
import pandas as pd

import config
from indicators import calculate_indicators
from market_data import KLINES_PATH, binance_get


# ==========================================================
# CONFIGURATION
# ==========================================================

SYMBOLS = list(config.CRYPTO_SYMBOLS)

DAYS_BACK = int(os.getenv("BACKTEST_DAYS", "7"))

INTERVALS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
}

STOP_ATR_MULTIPLIER = config.ATR_MULTIPLIER
TP_LEVELS = list(config.TP_MULTIPLES)

# ASSUMPTIONS, not verified exchange fees or historical execution costs.
FEE_RATE = config.CRYPTO_FEE_RATE
SLIPPAGE_RATE = 0.0005
SPREAD_RATE = 0.0

OUTPUT_DIR = Path(__file__).resolve().parent / "backtest_results"


@dataclass(frozen=True)
class Costs:
    """Per-side cost assumptions, as fractions of price."""

    fee_rate: float = FEE_RATE
    slippage_rate: float = SLIPPAGE_RATE
    spread_rate: float = SPREAD_RATE

    @property
    def per_side_price_impact(self):
        # Half the spread is paid on entry and half on exit.
        return self.slippage_rate + self.spread_rate / 2.0


ZERO_COSTS = Costs(0.0, 0.0, 0.0)


# ==========================================================
# HISTORICAL DATA
# ==========================================================

def get_historical_data(symbol, interval, days=None):
    days = DAYS_BACK if days is None else days

    print(f"Downloading {symbol} {interval} data...")

    interval_ms = INTERVALS[interval]

    end_time = int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)
    start_time = end_time - days * 24 * 60 * 60 * 1000

    all_candles = []
    current_start = start_time

    while current_start < end_time:
        candles = binance_get(
            KLINES_PATH,
            {
                "symbol": symbol,
                "interval": interval,
                "startTime": current_start,
                "endTime": end_time,
                "limit": 1000,
            },
            f"backtest klines {symbol} {interval}",
        )

        if not candles:
            break

        all_candles.extend(candles)

        next_start = candles[-1][0] + interval_ms

        if next_start <= current_start:
            break

        current_start = next_start
        time.sleep(0.15)

    if not all_candles:
        raise ValueError(
            f"No historical data received for {symbol} {interval}"
        )

    columns = [
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_volume", "trades",
        "taker_buy_base", "taker_buy_quote", "ignore",
    ]

    df = pd.DataFrame(all_candles, columns=columns)

    df = df[
        ["open_time", "open", "high", "low", "close", "volume"]
    ].copy()

    return finalize_candles(df, interval_ms, from_milliseconds=True)


def finalize_candles(df, interval_ms, from_milliseconds=False):
    """Numeric conversion, closed-candle filter, ordering, available_at."""
    df = df.copy()

    for column in ("open", "high", "low", "close", "volume"):
        df[column] = pd.to_numeric(df[column], errors="coerce")

    if from_milliseconds:
        df["open_time"] = pd.to_datetime(
            df["open_time"], unit="ms", utc=True
        )
    else:
        df["open_time"] = pd.to_datetime(df["open_time"], utc=True)

    df["available_at"] = (
        df["open_time"] + pd.to_timedelta(interval_ms, unit="ms")
    )

    now = pd.Timestamp.now(tz="UTC")

    df = df[df["available_at"] <= now]
    df = df.dropna()
    df = df.drop_duplicates(subset=["open_time"])
    df = df.sort_values("open_time").reset_index(drop=True)

    print(f"Prepared {len(df)} closed candles.")

    return df


# ==========================================================
# INDICATORS
# ==========================================================

REQUIRED_INDICATORS = ["ema20", "ema50", "ema200", "rsi14", "atr14", "trend"]


def prepare_timeframe(df):
    result = calculate_indicators(df.copy())

    missing = [
        column
        for column in REQUIRED_INDICATORS
        if column not in result.columns
    ]

    if missing:
        raise ValueError(f"Missing indicator columns: {missing}")

    if "available_at" not in result.columns:
        raise ValueError("available_at column was lost")

    result = result.dropna(
        subset=["ema20", "ema50", "ema200", "rsi14", "atr14"]
    )

    return result.reset_index(drop=True)


# ==========================================================
# TIMEFRAME MERGING (no look-ahead)
# ==========================================================

def build_signal_frame(data_1m, data_5m, data_15m):
    """
    Attach the 5m and 15m trend that was already CLOSED at the moment
    each 1m candle closed (merge_asof, backward).
    """
    left = data_1m.copy()
    left["signal_time"] = left["available_at"]

    right_5m = data_5m[["available_at", "trend"]].rename(
        columns={"available_at": "available_5m", "trend": "trend_5m"}
    )
    right_15m = data_15m[["available_at", "trend"]].rename(
        columns={"available_at": "available_15m", "trend": "trend_15m"}
    )

    left = left.rename(columns={"trend": "trend_1m"})

    for frame, column in (
        (left, "signal_time"),
        (right_5m, "available_5m"),
        (right_15m, "available_15m"),
    ):
        frame[column] = pd.to_datetime(frame[column], utc=True)

    # merge_asof needs identical datetime resolution on both sides.
    unit = left["signal_time"].dtype
    right_5m["available_5m"] = right_5m["available_5m"].astype(unit)
    right_15m["available_15m"] = right_15m["available_15m"].astype(unit)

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

    merged = merged.dropna(subset=["trend_5m", "trend_15m"])

    return merged.reset_index(drop=True)


# ==========================================================
# SIGNAL GENERATION (same rules as the live engine)
# ==========================================================

def get_signal(row):
    required = [
        "close", "ema20", "rsi14", "atr14", "trend_5m", "trend_15m",
    ]

    for column in required:
        if column not in row.index or pd.isna(row[column]):
            return None

    price = float(row["close"])
    ema20 = float(row["ema20"])
    rsi = float(row["rsi14"])
    atr = float(row["atr14"])

    if atr <= 0:
        return None

    trend_5m = str(row["trend_5m"]).upper()
    trend_15m = str(row["trend_15m"]).upper()

    if (
        trend_5m == "BULLISH"
        and trend_15m == "BULLISH"
        and price > ema20
        and 50 < rsi < 70
    ):
        return "LONG"

    if (
        trend_5m == "BEARISH"
        and trend_15m == "BEARISH"
        and price < ema20
        and 30 < rsi < 50
    ):
        return "SHORT"

    return None


# ==========================================================
# TRADE SIMULATION
# ==========================================================

def simulate_trade(candles, signal_index, direction, atr, costs):
    """
    Enter at the next 1m open, scale out in thirds at TP1/TP2/TP3, stop
    not moved. If stop and target are touched in one candle the stop is
    assumed to be hit first. Returns None if there is no next candle.

    `candles` is a dict of numpy arrays: open, high, low, close.
    """
    n = len(candles["open"])
    entry_index = signal_index + 1

    if entry_index >= n or atr <= 0:
        return None

    raw_entry = float(candles["open"][entry_index])

    if raw_entry <= 0:
        return None

    side = 1.0 if direction == "LONG" else -1.0
    impact = costs.per_side_price_impact

    entry = raw_entry * (1 + side * impact)
    risk = STOP_ATR_MULTIPLIER * atr
    stop = entry - side * risk
    targets = [entry + side * risk * m for m in TP_LEVELS]

    if risk <= 0 or stop <= 0:
        return None

    legs = len(targets)
    fraction = 1.0 / legs

    def leg_r(exit_price):
        adjusted = exit_price * (1 - side * impact)
        gross = side * (adjusted - entry)
        fees = costs.fee_rate * (entry + adjusted)

        return (gross - fees) / risk

    hits = 0
    total_r = 0.0
    reason = None
    exit_index = None

    for k in range(entry_index, n):
        high = float(candles["high"][k])
        low = float(candles["low"][k])

        stopped = low <= stop if side > 0 else high >= stop

        if stopped:
            total_r += (legs - hits) * fraction * leg_r(stop)
            reason = "STOP_AFTER_TARGETS" if hits else "STOP_LOSS"
            exit_index = k
            break

        while hits < legs:
            target = targets[hits]
            reached = high >= target if side > 0 else low <= target

            if not reached:
                break

            total_r += fraction * leg_r(target)
            hits += 1

        if hits == legs:
            reason = "ALL_TARGETS"
            exit_index = k
            break

    if reason is None:
        total_r += (
            (legs - hits) * fraction * leg_r(float(candles["close"][-1]))
        )
        reason = "END_OF_DATA"
        exit_index = n - 1

    return {
        "direction": direction,
        "entry_index": entry_index,
        "exit_index": exit_index,
        "entry": entry,
        "stop_loss": stop,
        "tp1": targets[0],
        "tp2": targets[1],
        "tp3": targets[2],
        "targets_hit": hits,
        "exit_reason": reason,
        "result_r": total_r,
    }


# ==========================================================
# BACKTEST ENGINE
# ==========================================================

def run_backtest_on_frames(
    data_1m,
    data_5m,
    data_15m,
    costs=None,
    symbol="TEST",
    cooldown_minutes=None,
):
    """
    Pure function (no network). The three inputs are raw OHLCV frames with
    open_time and available_at columns. Returns a list of trade dicts,
    each with net (result_r) and gross (result_r_gross) results.
    """
    costs = Costs() if costs is None else costs

    cooldown = (
        config.COOLDOWN_MINUTES["CRYPTO"]
        if cooldown_minutes is None
        else cooldown_minutes
    )

    p1 = prepare_timeframe(data_1m)
    p5 = prepare_timeframe(data_5m)
    p15 = prepare_timeframe(data_15m)

    signals = build_signal_frame(p1, p5, p15)

    candles = {
        name: p1[name].to_numpy(dtype=float)
        for name in ("open", "high", "low", "close")
    }
    open_times = p1["open_time"].reset_index(drop=True)

    index_by_available = {
        t: i for i, t in enumerate(p1["available_at"])
    }

    trades = []
    blocked_until = -1

    for _, row in signals.iterrows():
        candle_index = index_by_available.get(row["signal_time"])

        if candle_index is None or candle_index <= blocked_until:
            continue

        direction = get_signal(row)

        if direction is None:
            continue

        atr = float(row["atr14"])

        net = simulate_trade(candles, candle_index, direction, atr, costs)

        if net is None:
            continue

        gross = simulate_trade(
            candles, candle_index, direction, atr, ZERO_COSTS
        )

        net["result_r_gross"] = (
            gross["result_r"] if gross is not None else float("nan")
        )
        net["symbol"] = symbol
        net["entry_time"] = open_times.iloc[net["entry_index"]]
        net["exit_time"] = open_times.iloc[net["exit_index"]]

        trades.append(net)

        # One position per symbol, then the live cooldown.
        blocked_until = net["exit_index"] + max(0, cooldown)

    return trades


def run_symbol_backtest(symbol, costs=None):
    print("\n" + "=" * 50)
    print(f"BACKTEST: {symbol}")
    print("=" * 50)

    data_1m = get_historical_data(symbol, "1m")
    data_5m = get_historical_data(symbol, "5m")
    data_15m = get_historical_data(symbol, "15m")

    return run_backtest_on_frames(
        data_1m, data_5m, data_15m, costs=costs, symbol=symbol
    )


# ==========================================================
# PERFORMANCE METRICS
# ==========================================================

def _wilson(successes, total, z=1.96):
    if total <= 0:
        return None

    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = (
        z * sqrt(p * (1 - p) / total + z * z / (4 * total * total))
        / denominator
    )

    return (
        round(max(0.0, centre - margin) * 100, 2),
        round(min(1.0, centre + margin) * 100, 2),
    )


def calculate_metrics(trades, key="result_r"):
    empty = {
        "total_trades": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0.0,
        "win_rate_ci95": None,
        "total_r": 0.0,
        "average_r": 0.0,
        "average_r_ci95": None,
        "profit_factor": 0.0,
        "max_drawdown_r": 0.0,
    }

    if not trades:
        return empty

    results = np.array([t[key] for t in trades], dtype=float)
    results = results[~np.isnan(results)]

    if len(results) == 0:
        return empty

    wins = results[results > 0]
    losses = results[results < 0]

    gross_profit = float(wins.sum())
    gross_loss = float(abs(losses.sum()))

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = float("inf")
    else:
        profit_factor = 0.0

    equity = np.cumsum(results)
    peak = np.maximum.accumulate(np.concatenate(([0.0], equity)))[1:]
    max_drawdown = float((peak - equity).max())

    n = len(results)
    mean = float(results.mean())

    mean_ci = None

    if n >= 2:
        sem = float(results.std(ddof=1)) / sqrt(n)
        mean_ci = (
            round(mean - 1.96 * sem, 3),
            round(mean + 1.96 * sem, 3),
        )

    return {
        "total_trades": n,
        "wins": int(len(wins)),
        "losses": int(len(losses)),
        "win_rate": float(len(wins) / n * 100),
        "win_rate_ci95": _wilson(len(wins), n),
        "total_r": float(results.sum()),
        "average_r": mean,
        "average_r_ci95": mean_ci,
        "profit_factor": float(profit_factor),
        "max_drawdown_r": max_drawdown,
    }


def split_trades(trades, in_sample_fraction=0.7):
    """Chronological split. Nothing is tuned on the later part."""
    ordered = sorted(trades, key=lambda t: t["entry_time"])
    cut = int(len(ordered) * in_sample_fraction)

    return ordered[:cut], ordered[cut:]


def evidence_statement(net_metrics):
    """Plain-language verdict. Never claims profitability."""
    n = net_metrics["total_trades"]

    if n < config.MIN_SAMPLE_SIZE:
        return (
            f"INSUFFICIENT DATA: {n} trades (need at least "
            f"{config.MIN_SAMPLE_SIZE}). No conclusion can be drawn."
        )

    ci = net_metrics["average_r_ci95"]

    if ci is None or ci[1] <= 0:
        return (
            "No evidence of an edge after assumed costs "
            f"(95% CI of average R: {ci})."
        )

    if ci[0] <= 0 < ci[1]:
        return (
            "INCONCLUSIVE: the 95% CI of average R after assumed costs "
            f"includes zero ({ci})."
        )

    return (
        "The average R after ASSUMED costs is above zero in this sample "
        f"(95% CI {ci}). This is NOT proof of profitability: the sample "
        "is short, from one market regime, uses assumed costs, was not "
        "tested out-of-sample across regimes, and excludes the Quality "
        "Score filter."
    )


def _print_metrics(title, metrics):
    print(f"\n{title}")
    print("-" * 40)

    for key, value in metrics.items():
        print(f"{key}: {value}")


# ==========================================================
# MAIN
# ==========================================================

def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    costs = Costs()
    all_trades = []

    print("\nMARKETSCOPE HISTORICAL BACKTEST (EXPLORATORY)")
    print(f"Period: {DAYS_BACK} days")
    print(f"Symbols: {', '.join(SYMBOLS)}")
    print(
        "Assumed costs per side: "
        f"fee {costs.fee_rate:.4%}, slippage {costs.slippage_rate:.4%}, "
        f"spread {costs.spread_rate:.4%} (assumptions, not verified)"
    )

    for symbol in SYMBOLS:
        try:
            trades = run_symbol_backtest(symbol, costs)
            all_trades.extend(trades)

            _print_metrics(
                f"{symbol} NET of costs", calculate_metrics(trades)
            )

        except Exception as error:
            print(f"\nERROR while testing {symbol}: {error}")

    print("\n" + "=" * 50)
    print("OVERALL")
    print("=" * 50)

    _print_metrics("ALL NET of assumed costs", calculate_metrics(all_trades))
    _print_metrics(
        "ALL GROSS (no costs)",
        calculate_metrics(all_trades, key="result_r_gross"),
    )

    in_sample, out_sample = split_trades(all_trades)

    _print_metrics("FIRST 70% (in-sample) NET", calculate_metrics(in_sample))
    _print_metrics("LAST 30% (out-of-sample) NET", calculate_metrics(out_sample))

    verdict = evidence_statement(calculate_metrics(all_trades))

    print("\nSTATISTICAL READING\n" + verdict)

    if all_trades:
        frame = pd.DataFrame(all_trades)
        frame.to_csv(OUTPUT_DIR / "backtest_trades.csv", index=False)

        summary = {
            "days": DAYS_BACK,
            "costs": costs.__dict__,
            "net": calculate_metrics(all_trades),
            "gross": calculate_metrics(all_trades, key="result_r_gross"),
            "in_sample_net": calculate_metrics(in_sample),
            "out_of_sample_net": calculate_metrics(out_sample),
            "statement": verdict,
        }

        (OUTPUT_DIR / "backtest_summary.json").write_text(
            json.dumps(summary, indent=2, default=str)
        )

        print(f"\nSaved to {OUTPUT_DIR}")

    else:
        print("\nNo trades were generated.")

    print("\nBacktest completed. Exploratory only; not investment advice.")


if __name__ == "__main__":
    main()
