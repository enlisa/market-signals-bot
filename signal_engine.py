
from datetime import datetime, timezone
import logging

import pandas as pd

import config
from market_data import get_market_data
from indicators import calculate_indicators
import shadow_ledger
import scan_diagnostics


logger = logging.getLogger("MarketScope.Crypto")

# Diagnostics only (see scan_diagnostics.py): records WHY a symbol did not
# become a signal and logs one throttled summary line per scan. It never
# influences a decision.
_diag = scan_diagnostics.ScanDiagnostics()


def _note(symbol, cause, detail=""):
    try:
        _diag.note(symbol, cause, detail)
    except Exception:
        pass            # diagnostics must never affect a scan


def _note_direction_gate(symbol, direction_15m, direction_5m,
                         price, ema20, rsi):
    try:
        _note(symbol, *scan_diagnostics.direction_gate_cause(
            direction_15m, direction_5m, price, ema20, rsi))
    except Exception:
        pass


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

def calculate_signal_score(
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
            _note(symbol, "indicators_not_ready", "ema/rsi/atr/trend missing")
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
            _note(symbol, "invalid_atr_price_or_rsi",
                  f"atr={atr} price={price} rsi={rsi}")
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
            _note_direction_gate(
                symbol, direction_15m, direction_5m, price, ema20, rsi)
            return None

        quality = calculate_signal_score(
            direction,
            data_15m,
            data_5m,
            data_1m,
        )

        score = quality["score"]

        # Shadow research only: records the candidate (also when the
        # threshold below rejects it). Never raises, never alters the
        # result, never sends anything.
        shadow_ledger.observe_candidate(
            market="CRYPTO",
            symbol=symbol,
            direction=direction,
            price=price,
            atr=atr,
            quality=quality,
            frames={"15m": data_15m, "5m": data_5m, "1m": data_1m},
            candle_time=pd.Timestamp(latest_1m["open_time"]).isoformat(),
            min_score=MIN_SCORE,
        )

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
            _note(symbol, "score_below_threshold",
                  f"{direction} {score}/100")
            return None

        _note(symbol, "qualified", f"{direction} {score}/100")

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

    except Exception as exc:
        _note(symbol, "analysis_error", type(exc).__name__)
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

    try:
        _diag.start()
    except Exception:
        pass            # diagnostics must never affect a scan

    try:
        for symbol in SYMBOLS:
            signal = analyze_symbol(symbol)

            if signal:
                signals.append(signal)
    finally:
        try:
            _diag.finish(logger, "Crypto")
        except Exception:
            pass

        # Read-only count of the shadow ledger (a number only). Does nothing
        # when the ledger is disabled; never affects the scan.
        try:
            shadow_ledger.report_row_count(logger)
        except Exception:
            pass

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
