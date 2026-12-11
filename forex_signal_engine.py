import logging
from datetime import datetime, timezone

import pandas as pd

import config
from forex_data import (
    FOREX_SYMBOLS,
    InsufficientDataError,
    get_forex_data,
    resample_forex_data,
)

from indicators import calculate_indicators
import signal_filters


logger = logging.getLogger("MarketScope.Forex")

# Strategy constants live in config.py (values unchanged).
MIN_SCORE = config.MIN_SCORE
ATR_MULTIPLIER = config.ATR_MULTIPLIER

# Risk/reward levels relative to initial risk.
TP1_R = config.TP1_R
TP2_R = config.TP2_R
TP3_R = config.TP3_R

MIN_CANDLES = 200


# =========================================================
# DATA VALIDATION
# =========================================================

def validate_forex_data(df):
    if df is None or df.empty:
        raise ValueError("No Forex data received")

    data = df.copy()

    required_columns = [
        "open_time",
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
            f"Missing Forex columns: {missing}"
        )

    data["open_time"] = pd.to_datetime(
        data["open_time"],
        utc=True,
        errors="coerce",
    )

    for column in [
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]:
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
    )

    data = data.drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    invalid = (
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
        ~invalid
    ].copy()

    return data.reset_index(drop=True)


# =========================================================
# COMPLETE RESAMPLED CANDLE VALIDATION
# =========================================================

def keep_complete_timeframes(
    original_1m,
    resampled,
    minutes,
):
    """
    Keep only resampled candles containing every expected
    1-minute timestamp.

    Example:
        A complete 5m candle must contain:
        10:00, 10:01, 10:02, 10:03, 10:04.

        A complete 15m candle must contain all 15 minutes.
    """

    if (
        original_1m is None
        or original_1m.empty
        or resampled is None
        or resampled.empty
    ):
        return pd.DataFrame()

    source = original_1m.copy()
    result = resampled.copy()

    source["open_time"] = pd.to_datetime(
        source["open_time"],
        utc=True,
    )

    result["open_time"] = pd.to_datetime(
        result["open_time"],
        utc=True,
    )

    source_times = set(
        source["open_time"].tolist()
    )

    complete_starts = []

    for candle_start in result["open_time"]:
        candle_start = candle_start.floor(
            f"{minutes}min"
        )

        expected_times = [
            candle_start + pd.Timedelta(minutes=i)
            for i in range(minutes)
        ]

        if all(
            timestamp in source_times
            for timestamp in expected_times
        ):
            complete_starts.append(candle_start)

    result["open_time"] = result[
        "open_time"
    ].dt.floor(
        f"{minutes}min"
    )

    result = result[
        result["open_time"].isin(
            complete_starts
        )
    ].copy()

    result = result.sort_values(
        "open_time"
    ).drop_duplicates(
        subset=["open_time"],
        keep="last",
    )

    return result.reset_index(drop=True)


# =========================================================
# PREPARE CLOSED TIMEFRAMES
# =========================================================

def prepare_timeframes(df):
    """
    Prepare closed 1m, 5m and 15m candles.

    The data provider already excludes unfinished 1m candles.
    This function applies an additional time check and validates
    the completeness of higher timeframes.
    """

    data = validate_forex_data(df)

    now = pd.Timestamp.now(
        tz="UTC"
    )

    current_minute = now.floor("min")

    # Remove any unfinished 1m candle.
    data = data[
        data["open_time"] < current_minute
    ].copy()

    data = data.reset_index(
        drop=True
    )

    if data.empty:
        raise ValueError(
            "No completed 1m Forex candles"
        )

    # Build higher timeframes locally.
    raw_5m = resample_forex_data(
        data,
        "5min",
    )

    raw_15m = resample_forex_data(
        data,
        "15min",
    )

    # Keep only candles with every expected 1m candle.
    data_5m = keep_complete_timeframes(
        data,
        raw_5m,
        5,
    )

    data_15m = keep_complete_timeframes(
        data,
        raw_15m,
        15,
    )

    # Additional protection against unfinished timeframes.
    current_5m = now.floor("5min")
    current_15m = now.floor("15min")

    data_5m = data_5m[
        data_5m["open_time"] < current_5m
    ].copy()

    data_15m = data_15m[
        data_15m["open_time"] < current_15m
    ].copy()

    return (
        data.reset_index(drop=True),
        data_5m.reset_index(drop=True),
        data_15m.reset_index(drop=True),
    )


# =========================================================
# INDICATOR CALCULATION
# =========================================================

def analyze_dataframe(df):
    if df is None or len(df) < MIN_CANDLES:
        raise ValueError(
            "Insufficient candles for indicator calculation"
        )

    result = calculate_indicators(
        df.copy()
    )

    if result is None or result.empty:
        raise ValueError(
            "Forex indicator calculation failed"
        )

    return result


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
# FOREX QUALITY SCORE
# =========================================================

def calculate_forex_score_legacy(
    direction,
    data_1m,
    data_5m,
    data_15m,
):
    """
    Forex score:
        Trend structure:          25
        Timeframe confirmation:   20
        RSI and momentum:         15
        Volatility quality:       20
        Entry confirmation:       20

    Total: 100.

    Centralized Forex volume is not available in this feed,
    so volume is not included in the score.
    """

    if (
        len(data_1m) < 2
        or data_5m.empty
        or data_15m.empty
    ):
        raise ValueError(
            "Insufficient data for Forex scoring"
        )

    latest_1m = data_1m.iloc[-1]
    previous_1m = data_1m.iloc[-2]

    latest_5m = data_5m.iloc[-1]
    latest_15m = data_15m.iloc[-1]

    required = [
        "close",
        "ema20",
        "trend",
    ]

    if not valid_indicator_values(
        latest_5m,
        required,
    ):
        raise ValueError("Invalid 5m indicators")

    if not valid_indicator_values(
        latest_15m,
        required,
    ):
        raise ValueError("Invalid 15m indicators")

    if not valid_indicator_values(
        latest_1m,
        [
            "close",
            "ema20",
            "rsi14",
            "rsi_momentum",
            "atr14",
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
    rsi_momentum = float(
        latest_1m["rsi_momentum"]
    )

    if not 0 <= rsi <= 100:
        raise ValueError("Invalid Forex RSI value")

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
    # 4. VOLATILITY QUALITY: 20 POINTS
    # -----------------------------------------------------

    atr = float(latest_1m["atr14"])
    price = float(latest_1m["close"])

    if atr <= 0 or price <= 0:
        raise ValueError(
            "Invalid Forex price or ATR"
        )

    atr_history = pd.to_numeric(
        data_1m["atr14"],
        errors="coerce",
    ).dropna()

    atr_median = float(
        atr_history.tail(50).median()
    )

    if pd.isna(atr_median) or atr_median <= 0:
        raise ValueError(
            "Invalid Forex ATR median"
        )

    atr_ratio = atr / atr_median

    volatility_score = 0

    if 0.7 <= atr_ratio <= 1.8:
        volatility_score = 20

    elif 0.5 <= atr_ratio < 0.7:
        volatility_score = 15

    elif 1.8 < atr_ratio <= 2.2:
        volatility_score = 15

    elif 0.3 <= atr_ratio < 0.5:
        volatility_score = 8

    elif 2.2 < atr_ratio <= 3.0:
        volatility_score = 8

    breakdown["volatility"] = volatility_score
    score += volatility_score

    # -----------------------------------------------------
    # 5. ENTRY CONFIRMATION: 20 POINTS
    # -----------------------------------------------------

    entry_score = 0

    ema20 = float(latest_1m["ema20"])
    previous_ema20 = float(
        previous_1m["ema20"]
    )

    if direction == "LONG":
        if price > ema20:
            entry_score += 10

        if ema20 > previous_ema20:
            entry_score += 10

    else:
        if price < ema20:
            entry_score += 10

        if ema20 < previous_ema20:
            entry_score += 10

    breakdown["entry_confirmation"] = entry_score
    score += entry_score

    return {
        "score": int(score),
        "score_breakdown": breakdown,
        "atr_ratio": round(atr_ratio, 3),
    }


# =========================================================
# FOREX QUALITY SCORE v2 (independent confirmations)
# =========================================================
# Same principle as the crypto v2 score (see signal_engine.py): only
# evidence the entry gate does not already require is scored. Forex has no
# centralized volume and no spread in the paper feed, so the 100 points
# are: trend strength 30, entry location 25, momentum 20, volatility
# regime 25. A ranking of setup quality, NOT a probability of profit.

def _forex_regime_points(atr_ratio, full):
    if 0.8 <= atr_ratio <= 1.6:
        return full

    if 0.6 <= atr_ratio < 0.8 or 1.6 < atr_ratio <= 2.2:
        return int(round(full * 0.55))

    return 0


def calculate_forex_score_v2(
    direction,
    data_1m,
    data_5m,
    data_15m,
):
    if len(data_1m) < 60 or data_5m.empty or data_15m.empty:
        raise ValueError("Insufficient data for Forex scoring")

    latest_1m = data_1m.iloc[-1]
    latest_15m = data_15m.iloc[-1]

    if not valid_indicator_values(
        latest_15m, ["close", "ema20", "ema50", "atr14", "trend"]
    ):
        raise ValueError("Invalid 15m indicators")

    if not valid_indicator_values(
        latest_1m, ["close", "ema20", "rsi14", "atr14"]
    ):
        raise ValueError("Invalid 1m indicators")

    price = float(latest_1m["close"])
    atr = float(latest_1m["atr14"])

    if price <= 0 or atr <= 0:
        raise ValueError("Invalid Forex price or ATR")

    breakdown = {}

    separation = signal_filters.trend_separation_atr(
        latest_15m["ema20"],
        latest_15m["ema50"],
        float(latest_15m["atr14"]),
    ) or 0.0

    if separation >= 2.0:
        breakdown["trend_strength"] = 30
    elif separation >= 1.5:
        breakdown["trend_strength"] = 24
    elif separation >= 1.0:
        breakdown["trend_strength"] = 18
    elif separation >= 0.5:
        breakdown["trend_strength"] = 10
    else:
        breakdown["trend_strength"] = 0

    extension = signal_filters.extension_atr(
        price, latest_1m["ema20"], atr
    )

    if extension is None or extension > 1.5:
        breakdown["entry_location"] = 0
    elif extension <= 0.5:
        breakdown["entry_location"] = 25
    elif extension <= 1.0:
        breakdown["entry_location"] = 17
    else:
        breakdown["entry_location"] = 9

    rsi = float(latest_1m["rsi14"])

    if not 0 <= rsi <= 100:
        raise ValueError("Invalid Forex RSI value")

    rsi_change = rsi - float(data_1m["rsi14"].iloc[-4])
    momentum = 0

    if direction == "LONG":
        momentum += 10 if 52 <= rsi <= 65 else 0
        momentum += 10 if rsi_change > 0 else 0
    else:
        momentum += 10 if 35 <= rsi <= 48 else 0
        momentum += 10 if rsi_change < 0 else 0

    breakdown["momentum"] = momentum

    atr_history = pd.to_numeric(
        data_1m["atr14"], errors="coerce"
    ).dropna()
    atr_median = float(atr_history.tail(50).median())

    if pd.isna(atr_median) or atr_median <= 0:
        raise ValueError("Invalid Forex ATR median")

    atr_ratio = atr / atr_median
    breakdown["volatility"] = _forex_regime_points(atr_ratio, 25)

    return {
        "score": int(sum(breakdown.values())),
        "score_breakdown": breakdown,
        "score_model": "v2",
        "atr_ratio": round(atr_ratio, 3),
    }


def calculate_forex_score(direction, data_1m, data_5m, data_15m):
    """Dispatch on config.SCORE_MODEL ("v2" default, "legacy" rollback)."""
    if config.SCORE_MODEL == "legacy":
        result = calculate_forex_score_legacy(
            direction, data_1m, data_5m, data_15m
        )
        result["score_model"] = "legacy"
        return result

    return calculate_forex_score_v2(
        direction, data_1m, data_5m, data_15m
    )


# =========================================================
# ANALYZE ONE FOREX PAIR
# =========================================================

def analyze_forex_symbol(symbol):
    try:
        # One Twelve Data request per pair.
        raw_data = get_forex_data(
            symbol=symbol,
            interval="1min",
            outputsize=5000,
        )

        if raw_data is None or raw_data.empty:
            logger.warning(
                "%s: no Forex data received",
                symbol,
            )
            return None

        data_1m, data_5m, data_15m = prepare_timeframes(
            raw_data
        )

        if (
            len(data_1m) < MIN_CANDLES
            or len(data_5m) < MIN_CANDLES
            or len(data_15m) < MIN_CANDLES
        ):
            # Missing 1m candles break higher-timeframe buckets. Make the
            # reason visible instead of silently producing no signal.
            logger.warning(
                "%s: insufficient complete candles "
                "(1m=%s, 5m=%s, 15m=%s); need %s each",
                symbol,
                len(data_1m),
                len(data_5m),
                len(data_15m),
                MIN_CANDLES,
            )
            return None

        # Calculate indicators independently per timeframe.
        df_1m = analyze_dataframe(data_1m)
        df_5m = analyze_dataframe(data_5m)
        df_15m = analyze_dataframe(data_15m)

        latest_1m = df_1m.iloc[-1]
        latest_5m = df_5m.iloc[-1]
        latest_15m = df_15m.iloc[-1]

        required = [
            "close",
            "ema20",
            "trend",
        ]

        if not valid_indicator_values(
            latest_5m,
            required,
        ):
            return None

        if not valid_indicator_values(
            latest_15m,
            required,
        ):
            return None

        if not valid_indicator_values(
            latest_1m,
            [
                "close",
                "ema20",
                "rsi14",
                "atr14",
            ],
        ):
            return None

        trend_5m = latest_5m["trend"]
        trend_15m = latest_15m["trend"]

        price = float(latest_1m["close"])
        ema20 = float(latest_1m["ema20"])
        rsi = float(latest_1m["rsi14"])
        atr = float(latest_1m["atr14"])

        if (
            price <= 0
            or atr <= 0
            or not 0 <= rsi <= 100
        ):
            return None

        direction = None

        # LONG conditions.
        if (
            trend_15m == "BULLISH"
            and trend_5m == "BULLISH"
            and price > ema20
            and 50 < rsi < 70
        ):
            direction = "LONG"

        # SHORT conditions.
        elif (
            trend_15m == "BEARISH"
            and trend_5m == "BEARISH"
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
                market="FOREX",
            )

            if not ok:
                logger.info(
                    "%s %s rejected by selective gate: %s",
                    symbol,
                    direction,
                    reason,
                )
                return None

        quality = calculate_forex_score(
            direction,
            df_1m,
            df_5m,
            df_15m,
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
                "%s rejected: score %s below %s",
                symbol,
                score,
                MIN_SCORE,
            )
            return None

        # -------------------------------------------------
        # STOP LOSS AND TAKE PROFIT
        # -------------------------------------------------

        risk = atr * ATR_MULTIPLIER

        if direction == "LONG":
            entry = price
            stop_loss = entry - risk

            tp1 = entry + risk * TP1_R
            tp2 = entry + risk * TP2_R
            tp3 = entry + risk * TP3_R

        else:
            entry = price
            stop_loss = entry + risk

            tp1 = entry - risk * TP1_R
            tp2 = entry - risk * TP2_R
            tp3 = entry - risk * TP3_R

        if min(
            entry,
            stop_loss,
            tp1,
            tp2,
            tp3,
        ) <= 0:
            return None

        # The reference entry is the close of this fully closed
        # 1-minute candle. Keep both timestamps separate from the
        # later scan-processing time so monitoring starts with the
        # first candle after the reference candle.
        entry_candle_open_time = pd.Timestamp(
            latest_1m["open_time"]
        ).isoformat()

        entry_time = (
            pd.Timestamp(latest_1m["open_time"])
            + pd.Timedelta(minutes=1)
        ).isoformat()

        return {
            "symbol": symbol,
            "direction": direction,
            "entry": round(entry, 6),
            "stop_loss": round(stop_loss, 6),
            "tp1": round(tp1, 6),
            "tp2": round(tp2, 6),
            "tp3": round(tp3, 6),
            "risk_reward": TP3_R,
            "rsi": round(rsi, 2),
            "atr": round(atr, 6),
            "quality_score": score,
            "score_breakdown": quality["score_breakdown"],
            "score_model": quality.get("score_model"),
            "atr_ratio": quality["atr_ratio"],
            "trend_5m": trend_5m,
            "trend_15m": trend_15m,
            "entry_candle_open_time": entry_candle_open_time,
            "signal_candle_time": entry_candle_open_time,
            "entry_time": entry_time,
            "time": datetime.now(
                timezone.utc
            ).isoformat(),
            "status": "PAPER_ONLY",
        }

    except InsufficientDataError as exc:
        # Gaps in the 1m data leave no complete higher-timeframe candle.
        # Expected condition, not a failure: warn without a traceback.
        logger.warning(
            "%s: insufficient complete candles (%s)",
            symbol,
            exc,
        )
        return None

    except Exception:
        logger.exception(
            "Forex analysis failed for %s",
            symbol,
        )
        return None


# =========================================================
# FOREX SCANNER
# =========================================================

def scan_forex_market():
    signals = []

    for symbol in FOREX_SYMBOLS:
        signal = analyze_forex_symbol(symbol)

        if signal:
            signals.append(signal)

    # EUR/USD, GBP/USD, EUR/GBP, EUR/CHF and USD/CHF share currency legs:
    # keep one signal per signed currency exposure.
    signals, dropped = signal_filters.select_uncorrelated(
        signals, "FOREX"
    )

    for signal, reason in dropped:
        logger.info(
            "%s %s dropped in scan: %s",
            signal["symbol"],
            signal["direction"],
            reason,
        )

    return signals


# =========================================================
# LOCAL TEST
# =========================================================

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
    )

    results = scan_forex_market()

    if not results:
        print(
            "No Forex signals passed the quality filter."
        )

    for signal in results:
        print(signal)
