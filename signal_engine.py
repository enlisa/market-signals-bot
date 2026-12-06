
from datetime import datetime, timezone
import logging

from market_data import get_market_data
from indicators import calculate_indicators


logger = logging.getLogger("MarketScope.Crypto")

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

MIN_SCORE = 80
MIN_RISK_REWARD = 2.0
ATR_MULTIPLIER = 1.5


# =========================================================
# TIMEFRAME ANALYSIS
# =========================================================

def analyze_timeframe(symbol, interval):
    df = get_market_data(
        symbol=symbol,
        interval=interval,
        limit=250,
    )

    if df is None or df.empty:
        raise ValueError(
            f"No data received for {symbol} {interval}"
        )

    # Ignore the currently forming candle.
    df = df.iloc[:-1].copy()

    if len(df) < 200:
        raise ValueError(
            f"Not enough closed candles for {symbol} {interval}"
        )

    df = calculate_indicators(df)

    return df


# =========================================================
# QUALITY SCORE
# =========================================================

def calculate_signal_score(
    direction,
    data_15m,
    data_5m,
    data_1m,
):
    score = 0
    breakdown = {}

    latest_15m = data_15m.iloc[-1]
    latest_5m = data_5m.iloc[-1]

    latest_1m = data_1m.iloc[-1]
    previous_1m = data_1m.iloc[-2]

    # -----------------------------------------------------
    # 1. TREND STRUCTURE: 25 POINTS
    # -----------------------------------------------------

    trend_score = 0

    expected_trend = (
        "BULLISH" if direction == "LONG" else "BEARISH"
    )

    if latest_15m["trend"] == expected_trend:
        trend_score += 15

    if latest_5m["trend"] == expected_trend:
        trend_score += 10

    breakdown["trend"] = trend_score
    score += trend_score

    # -----------------------------------------------------
    # 2. MULTI-TIMEFRAME CONFIRMATION: 20 POINTS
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

    volume_ratio = latest_1m["volume_ratio"]

    volume_score = 0

    if volume_ratio == volume_ratio:
        volume_ratio = float(volume_ratio)

        if volume_ratio >= 1.5:
            volume_score = 10
        elif volume_ratio >= 1.2:
            volume_score = 8
        elif volume_ratio >= 1.0:
            volume_score = 6
        elif volume_ratio >= 0.8:
            volume_score = 3

    else:
        volume_ratio = 0.0

    breakdown["volume"] = volume_score
    score += volume_score

    # -----------------------------------------------------
    # 5. ATR QUALITY: 15 POINTS
    # -----------------------------------------------------

    price = float(latest_1m["close"])
    atr = float(latest_1m["atr14"])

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
        data_15m = analyze_timeframe(symbol, "15m")
        data_5m = analyze_timeframe(symbol, "5m")
        data_1m = analyze_timeframe(symbol, "1m")

        latest_15m = data_15m.iloc[-1]
        latest_5m = data_5m.iloc[-1]

        latest_1m = data_1m.iloc[-1]

        direction_15m = latest_15m["trend"]
        direction_5m = latest_5m["trend"]

        price = float(latest_1m["close"])
        ema20 = float(latest_1m["ema20"])
        rsi = float(latest_1m["rsi14"])
        atr = float(latest_1m["atr14"])

        if (
            atr <= 0
            or price <= 0
            or not all(
                value == value
                for value in [ema20, rsi, atr, price]
            )
        ):
            return None

        direction = None

        # LONG confirmation
        if (
            direction_15m == "BULLISH"
            and direction_5m == "BULLISH"
            and price > ema20
            and 50 < rsi < 70
        ):
            direction = "LONG"

        # SHORT confirmation
        elif (
            direction_15m == "BEARISH"
            and direction_5m == "BEARISH"
            and price < ema20
            and 30 < rsi < 50
        ):
            direction = "SHORT"

        if direction is None:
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

        # Only publish high-scoring signals.
        if score < MIN_SCORE:
            logger.info(
                "%s rejected: score below %s",
                symbol,
                MIN_SCORE,
            )
            return None

        risk = atr * ATR_MULTIPLIER

        if direction == "LONG":
            stop_loss = price - risk
            tp1 = price + risk * 2
            tp2 = price + risk * 3
            tp3 = price + risk * 4

        else:
            stop_loss = price + risk
            tp1 = price - risk * 2
            tp2 = price - risk * 3
            tp3 = price - risk * 4

        if min(price, stop_loss, tp1, tp2, tp3) <= 0:
            return None

        return {
            "symbol": symbol,
            "direction": direction,
            "entry": round(price, 8),
            "stop_loss": round(stop_loss, 8),
            "tp1": round(tp1, 8),
            "tp2": round(tp2, 8),
            "tp3": round(tp3, 8),
            "risk_reward": MIN_RISK_REWARD,
            "rsi": round(rsi, 2),
            "atr": round(atr, 8),
            "quality_score": score,
            "score_breakdown": quality["score_breakdown"],
            "volume_ratio": quality["volume_ratio"],
            "atr_percent": quality["atr_percent"],
            "trend_5m": direction_5m,
            "trend_15m": direction_15m,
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

    return signals


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    results = scan_market()

    if not results:
        print("No signals passed the quality filter.")

    for signal in results:
        print(signal)
