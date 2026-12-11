
from datetime import datetime, timezone
import logging

import pandas as pd

import config
from market_data import get_market_data
from indicators import calculate_indicators
import signal_filters


logger = logging.getLogger("MarketScope.Crypto")

SYMBOLS = list(config.CRYPTO_SYMBOLS)

# Strategy constants live in config.py (values unchanged).
MIN_SCORE = config.MIN_SCORE
ATR_MULTIPLIER = config.ATR_MULTIPLIER

# Risk/reward levels relative to the initial risk.
TP1_R = config.TP1_R
TP2_R = config.TP2_R
TP3_R = config.TP3_R


# =========================================================
# DATA VALIDATION
# =========================================================

def validate_market_data(df, symbol, interval):
    if df is None or df.empty:
        raise ValueError(
            f"No data received for {symbol} {interval}"
        )

    data = df.copy()

    required_columns = [
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]

    missing = [
        column
        for column in required_columns
        if column not in data.columns
    ]

    if missing:
        raise ValueError(
            f"Missing columns for {symbol} {interval}: {missing}"
        )

    for column in required_columns:
        data[column] = pd.to_numeric(
            data[column],
            errors="coerce",
        )

    data = data.replace(
        [float("inf"), float("-inf")],
        float("nan"),
    )

    data = data.dropna(
        subset=required_columns
    )

    data = data.sort_values(
        "open_time"
    ).drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    data = data.reset_index(drop=True)

    if len(data) < 200:
        raise ValueError(
            f"Not enough valid candles for {symbol} {interval}: "
            f"{len(data)}"
        )

    invalid_prices = (
        (data["open"] <= 0)
        | (data["high"] <= 0)
        | (data["low"] <= 0)
        | (data["close"] <= 0)
        | (data["volume"] < 0)
        | (data["high"] < data["low"])
        | (data["high"] < data["open"])
        | (data["high"] < data["close"])
        | (data["low"] > data["open"])
        | (data["low"] > data["close"])
    )

    data = data.loc[
        ~invalid_prices
    ].reset_index(drop=True)

    if len(data) < 200:
        raise ValueError(
            f"Not enough valid OHLC candles for {symbol} {interval}"
        )

    return data


# =========================================================
# TIMEFRAME ANALYSIS
# =========================================================

def analyze_timeframe(symbol, interval):
    df = get_market_data(
        symbol=symbol,
        interval=interval,
        limit=config.CRYPTO_CANDLE_LIMIT,
    )

    # market_data.py already removes unfinished candles.
    # Do not remove the last row again.
    df = validate_market_data(
        df,
        symbol,
        interval,
    )

    df = calculate_indicators(
        df.copy()
    )

    if df is None or df.empty:
        raise ValueError(
            f"Indicator calculation failed for {symbol} {interval}"
        )

    return df


# =========================================================
# INDICATOR VALIDATION
# =========================================================

TREND_VALUES = ("BULLISH", "BEARISH", "NEUTRAL")


def valid_indicator_values(row, columns):
    """
    True when every listed column holds a usable value.

    "trend" is a TEXT column (BULLISH/BEARISH/NEUTRAL). The previous
    version coerced every column to a number, which turns "BULLISH" into
    NaN, so any check that included "trend" always failed and the engine
    could never produce a signal.
    """
    for column in columns:
        if column not in row.index:
            return False

        if column == "trend":
            if row[column] not in TREND_VALUES:
                return False

            continue

        value = pd.to_numeric(
            row[column],
            errors="coerce",
        )

        if pd.isna(value):
            return False

    return True


# =========================================================
# QUALITY SCORE
# =========================================================

def calculate_signal_score_legacy(
    direction,
    data_15m,
    data_5m,
    data_1m,
):
    latest_15m = data_15m.iloc[-1]
    latest_5m = data_5m.iloc[-1]

    latest_1m = data_1m.iloc[-1]
    previous_1m = data_1m.iloc[-2]

    required = [
        "close",
        "ema20",
        "trend",
        "rsi14",
    ]

    if not valid_indicator_values(
        latest_15m,
        required,
    ):
        raise ValueError("Invalid 15m indicators")

    if not valid_indicator_values(
        latest_5m,
        required,
    ):
        raise ValueError("Invalid 5m indicators")

    if not valid_indicator_values(
        latest_1m,
        [
            "close",
            "ema20",
            "rsi14",
            "rsi_momentum",
            "atr14",
            "volume_ratio",
        ],
    ):
        raise ValueError("Invalid 1m indicators")

    if not valid_indicator_values(
        previous_1m,
        ["ema20"],
    ):
        raise ValueError("Invalid previous 1m EMA")

    score = 0
    breakdown = {}

    expected_trend = (
        "BULLISH"
        if direction == "LONG"
        else "BEARISH"
    )

    # -----------------------------------------------------
    # 1. TREND STRUCTURE: 25 POINTS
    # -----------------------------------------------------

    trend_score = 0

    if latest_15m["trend"] == expected_trend:
        trend_score += 15

    if latest_5m["trend"] == expected_trend:
        trend_score += 10

    breakdown["trend"] = trend_score
    score += trend_score

    # -----------------------------------------------------
    # 2. TIMEFRAME CONFIRMATION: 20 POINTS
    # -----------------------------------------------------

    confirmation_score = 0

    if direction == "LONG":
        if latest_15m["close"] > latest_15m["ema20"]:
            confirmation_score += 10

        if latest_5m["close"] > latest_5m["ema20"]:
            confirmation_score += 10

    else:
        if latest_15m["close"] < latest_15m["ema20"]:
            confirmation_score += 10

        if latest_5m["close"] < latest_5m["ema20"]:
            confirmation_score += 10

    breakdown["timeframe_confirmation"] = confirmation_score
    score += confirmation_score

    # -----------------------------------------------------
    # 3. RSI AND MOMENTUM: 15 POINTS
    # -----------------------------------------------------

    rsi = float(latest_1m["rsi14"])
    rsi_momentum = float(latest_1m["rsi_momentum"])

    momentum_score = 0

    if direction == "LONG":
        if 50 < rsi < 68:
            momentum_score += 8

        if rsi_momentum > 0:
            momentum_score += 7

    else:
        if 32 < rsi < 50:
            momentum_score += 8

        if rsi_momentum < 0:
            momentum_score += 7

    breakdown["rsi_momentum"] = momentum_score
    score += momentum_score

    # -----------------------------------------------------
    # 4. VOLUME: 10 POINTS
    # -----------------------------------------------------

    volume_ratio = float(
        latest_1m["volume_ratio"]
    )

    volume_score = 0

    if volume_ratio >= 1.5:
        volume_score = 10
    elif volume_ratio >= 1.2:
        volume_score = 8
    elif volume_ratio >= 1.0:
        volume_score = 6
    elif volume_ratio >= 0.8:
        volume_score = 3

    breakdown["volume"] = volume_score
    score += volume_score

    # -----------------------------------------------------
    # 5. ATR QUALITY: 15 POINTS
    # -----------------------------------------------------

    price = float(latest_1m["close"])
    atr = float(latest_1m["atr14"])

    if price <= 0 or atr <= 0:
        raise ValueError("Invalid price or ATR")

    atr_percent = (atr / price) * 100

    atr_score = 0

    if 0.05 <= atr_percent <= 2.0:
        atr_score = 15
    elif 0.02 <= atr_percent < 0.05:
        atr_score = 10
    elif 2.0 < atr_percent <= 3.0:
        atr_score = 10
    elif 0.01 <= atr_percent < 0.02:
        atr_score = 5
    elif 3.0 < atr_percent <= 5.0:
        atr_score = 5

    breakdown["atr_quality"] = atr_score
    score += atr_score

    # -----------------------------------------------------
    # 6. ENTRY CONFIRMATION: 15 POINTS
    # -----------------------------------------------------

    entry_score = 0

    ema20 = float(latest_1m["ema20"])
    previous_ema20 = float(previous_1m["ema20"])

    if direction == "LONG":
        if price > ema20:
            entry_score += 8

        if ema20 > previous_ema20:
            entry_score += 7

    else:
        if price < ema20:
            entry_score += 8

        if ema20 < previous_ema20:
            entry_score += 7

    breakdown["entry_confirmation"] = entry_score
    score += entry_score

    return {
        "score": int(score),
        "score_breakdown": breakdown,
        "volume_ratio": round(volume_ratio, 3),
        "atr_percent": round(atr_percent, 5),
    }


# =========================================================
# QUALITY SCORE v2 (independent confirmations)
# =========================================================
#
# The legacy score awarded points for facts the entry gate already
# guarantees (15m/5m trend, price above EMA20, RSI range) and for
# correlated readings of one idea (trend stack, close above EMA20 and the
# EMA20 slope are all "trend"). A signal that reached the scorer therefore
# started with roughly 55 of 100 points, and the absolute-ATR band was
# nearly always full, so scores clustered near the top and the threshold
# of 80 removed almost nothing.
#
# v2 scores only information the gate does NOT already decide, one point
# source per independent family:
#   trend strength   how far the 15m EMA stack has opened (ATR units)
#   entry location   distance from EMA20 (pullback vs chasing)
#   momentum         RSI position and 3-bar RSI direction
#   volume           relative volume (crypto only)
#   volatility       ATR against its own recent median (regime)
#
# Round-trip fees are deliberately NOT part of the score. A cost is not
# evidence that a setup is good, and mixing it in would silently turn the
# score into a near-switch for 1m Crypto (the stop is only ~0.1-0.2% of
# price against 0.2% round-trip fees). Costs are reported with every
# signal (fee_r) and controlled by the separate, explicit
# MAX_COST_TO_RISK setting, which stays disabled until you decide to
# enable it.
#
# The result ranks setup quality. It is NOT a probability of profit.

def _band(value, bands):
    """bands: iterable of (minimum, points) sorted by minimum descending."""
    for minimum, points in bands:
        if value >= minimum:
            return points

    return 0


def _volatility_regime_points(atr_ratio, full):
    if 0.8 <= atr_ratio <= 1.6:
        return full

    if 0.6 <= atr_ratio < 0.8 or 1.6 < atr_ratio <= 2.2:
        return int(round(full * 0.55))

    return 0


def calculate_signal_score_v2(
    direction,
    data_15m,
    data_5m,
    data_1m,
):
    latest_15m = data_15m.iloc[-1]
    latest_1m = data_1m.iloc[-1]

    if len(data_1m) < 60:
        raise ValueError("Not enough 1m candles for scoring")

    if not valid_indicator_values(
        latest_15m,
        ["close", "ema20", "ema50", "atr14", "trend"],
    ):
        raise ValueError("Invalid 15m indicators")

    if not valid_indicator_values(
        latest_1m,
        ["close", "ema20", "rsi14", "atr14", "volume_ratio"],
    ):
        raise ValueError("Invalid 1m indicators")

    price = float(latest_1m["close"])
    atr = float(latest_1m["atr14"])

    if price <= 0 or atr <= 0:
        raise ValueError("Invalid price or ATR")

    long_side = direction == "LONG"
    breakdown = {}

    # 1. TREND STRENGTH: 25
    separation = signal_filters.trend_separation_atr(
        latest_15m["ema20"],
        latest_15m["ema50"],
        float(latest_15m["atr14"]),
    )
    breakdown["trend_strength"] = _band(
        separation or 0.0,
        ((2.0, 25), (1.5, 20), (1.0, 15), (0.5, 8)),
    )

    # 2. ENTRY LOCATION: 25 (nearer EMA20 = better; chasing = 0)
    extension = signal_filters.extension_atr(
        price, latest_1m["ema20"], atr
    )
    if extension is None or extension > 1.5:
        location = 0
    elif extension <= 0.5:
        location = 25
    elif extension <= 1.0:
        location = 17
    else:
        location = 9
    breakdown["entry_location"] = location

    # 3. MOMENTUM: 15 (RSI zone + 3-bar RSI direction)
    rsi = float(latest_1m["rsi14"])
    rsi_change = rsi - float(data_1m["rsi14"].iloc[-4])
    momentum = 0
    if long_side:
        momentum += 8 if 52 <= rsi <= 65 else 0
        momentum += 7 if rsi_change > 0 else 0
    else:
        momentum += 8 if 35 <= rsi <= 48 else 0
        momentum += 7 if rsi_change < 0 else 0
    breakdown["momentum"] = momentum

    # 4. VOLUME: 20
    volume_ratio = float(latest_1m["volume_ratio"])
    breakdown["volume"] = _band(
        volume_ratio,
        ((2.0, 20), (1.5, 16), (1.2, 11), (1.0, 6)),
    )

    # 5. VOLATILITY REGIME: 15
    atr_history = pd.to_numeric(
        data_1m["atr14"], errors="coerce"
    ).dropna()
    atr_median = float(atr_history.tail(50).median())
    atr_percent = atr / price * 100
    if pd.isna(atr_median) or atr_median <= 0:
        raise ValueError("Invalid ATR median")
    atr_ratio = atr / atr_median
    if 0.01 <= atr_percent <= 5.0:
        breakdown["volatility"] = _volatility_regime_points(
            atr_ratio, 15
        )
    else:
        breakdown["volatility"] = 0

    # Informational only (not scored): round-trip fees in R.
    risk = atr * ATR_MULTIPLIER
    fee_r = 2 * config.CRYPTO_FEE_RATE * price / risk

    return {
        "score": int(sum(breakdown.values())),
        "score_breakdown": breakdown,
        "score_model": "v2",
        "volume_ratio": round(volume_ratio, 3),
        "atr_percent": round(atr_percent, 5),
        "fee_r": round(fee_r, 3),
    }


def calculate_signal_score(direction, data_15m, data_5m, data_1m):
    """Dispatch on config.SCORE_MODEL ("v2" default, "legacy" rollback)."""
    if config.SCORE_MODEL == "legacy":
        result = calculate_signal_score_legacy(
            direction, data_15m, data_5m, data_1m
        )
        result["score_model"] = "legacy"
        return result

    return calculate_signal_score_v2(
        direction, data_15m, data_5m, data_1m
    )


# =========================================================
# SYMBOL ANALYSIS
# =========================================================

def analyze_symbol(symbol):
    try:
        data_15m = analyze_timeframe(
            symbol,
            "15m",
        )

        data_5m = analyze_timeframe(
            symbol,
            "5m",
        )

        data_1m = analyze_timeframe(
            symbol,
            "1m",
        )

        latest_15m = data_15m.iloc[-1]
        latest_5m = data_5m.iloc[-1]
        latest_1m = data_1m.iloc[-1]

        required = [
            "close",
            "ema20",
            "rsi14",
            "atr14",
            "trend",
        ]

        if not all(
            valid_indicator_values(row, required)
            for row in [
                latest_15m,
                latest_5m,
                latest_1m,
            ]
        ):
            return None

        direction_15m = latest_15m["trend"]
        direction_5m = latest_5m["trend"]

        price = float(latest_1m["close"])
        ema20 = float(latest_1m["ema20"])
        rsi = float(latest_1m["rsi14"])
        atr = float(latest_1m["atr14"])

        if (
            atr <= 0
            or price <= 0
            or not 0 <= rsi <= 100
        ):
            return None

        direction = None

        # LONG confirmation.
        if (
            direction_15m == "BULLISH"
            and direction_5m == "BULLISH"
            and price > ema20
            and 50 < rsi < 70
        ):
            direction = "LONG"

        # SHORT confirmation.
        elif (
            direction_15m == "BEARISH"
            and direction_5m == "BEARISH"
            and price < ema20
            and 30 < rsi < 50
        ):
            direction = "SHORT"

        if direction is None:
            return None

        if config.SELECTIVE_FILTERS:
            ok, reason = signal_filters.selective_gate(
                price=price,
                ema20_1m=ema20,
                atr_1m=atr,
                ema20_15m=latest_15m["ema20"],
                ema50_15m=latest_15m["ema50"],
                atr_15m=float(latest_15m["atr14"]),
                volume_ratio=float(latest_1m["volume_ratio"])
                if not pd.isna(latest_1m["volume_ratio"])
                else None,
                market="CRYPTO",
            )

            if not ok:
                logger.info(
                    "%s %s rejected by selective gate: %s",
                    symbol,
                    direction,
                    reason,
                )
                return None

        quality = calculate_signal_score(
            direction,
            data_15m,
            data_5m,
            data_1m,
        )

        score = quality["score"]

        logger.info(
            "%s %s quality score: %s/100",
            symbol,
            direction,
            score,
        )

        if score < MIN_SCORE:
            logger.info(
                "%s rejected: score below %s",
                symbol,
                MIN_SCORE,
            )
            return None

        # -------------------------------------------------
        # STOP LOSS AND TAKE PROFIT
        # -------------------------------------------------

        risk = atr * ATR_MULTIPLIER

        if direction == "LONG":
            stop_loss = price - risk
            tp1 = price + risk * TP1_R
            tp2 = price + risk * TP2_R
            tp3 = price + risk * TP3_R

        else:
            stop_loss = price + risk
            tp1 = price - risk * TP1_R
            tp2 = price - risk * TP2_R
            tp3 = price - risk * TP3_R

        if min(
            price,
            stop_loss,
            tp1,
            tp2,
            tp3,
        ) <= 0:
            return None

        return {
            "symbol": symbol,
            "direction": direction,
            "entry": round(price, 8),
            "stop_loss": round(stop_loss, 8),
            "tp1": round(tp1, 8),
            "tp2": round(tp2, 8),
            "tp3": round(tp3, 8),
            "risk_reward": TP3_R,
            "rsi": round(rsi, 2),
            "atr": round(atr, 8),
            "quality_score": score,
            "score_breakdown": quality["score_breakdown"],
            "score_model": quality.get("score_model"),
            "volume_ratio": quality["volume_ratio"],
            "atr_percent": quality["atr_percent"],
            "trend_5m": direction_5m,
            "trend_15m": direction_15m,
            # Open time of the closed 1m candle this signal is based on;
            # used for stable duplicate identification.
            "signal_candle_time": pd.Timestamp(
                latest_1m["open_time"]
            ).isoformat(),
            "time": datetime.now(
                timezone.utc
            ).isoformat(),
            "status": "PAPER_ONLY",
        }

    except Exception:
        logger.exception(
            "Analysis error for %s",
            symbol,
        )
        return None


# =========================================================
# CRYPTO SCANNER
# =========================================================

def scan_market():
    signals = []

    for symbol in SYMBOLS:
        signal = analyze_symbol(symbol)

        if signal:
            signals.append(signal)

    # BTC/ETH/SOL move together: keep the best signal per direction.
    signals, dropped = signal_filters.select_uncorrelated(
        signals, "CRYPTO"
    )

    for signal, reason in dropped:
        logger.info(
            "%s %s dropped in scan: %s",
            signal["symbol"],
            signal["direction"],
            reason,
        )

    return signals


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
    )

    results = scan_market()

    if not results:
        print(
            "No signals passed the quality filter."
        )

    for signal in results:
        print(signal)
