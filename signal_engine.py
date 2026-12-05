
from datetime import datetime, timezone

from market_data import get_market_data
from indicators import calculate_indicators


SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

TIMEFRAMES = ["15m", "5m", "1m"]

MIN_RISK_REWARD = 2.0
ATR_MULTIPLIER = 1.5


def analyze_timeframe(symbol, interval):
    df = get_market_data(
        symbol=symbol,
        interval=interval,
        limit=250
    )

    # Ignore the currently forming candle
    df = df.iloc[:-1].copy()

    if len(df) < 200:
        raise ValueError("Not enough closed candles")

    df = calculate_indicators(df)

    return df.iloc[-1]


def analyze_symbol(symbol):
    try:
        trend_15m = analyze_timeframe(symbol, "15m")
        trend_5m = analyze_timeframe(symbol, "5m")
        entry_1m = analyze_timeframe(symbol, "1m")

        direction_15m = trend_15m["trend"]
        direction_5m = trend_5m["trend"]

        price = float(entry_1m["close"])
        ema20 = float(entry_1m["ema20"])
        rsi = float(entry_1m["rsi14"])
        atr = float(entry_1m["atr14"])

        if atr <= 0 or price <= 0:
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
            "time": datetime.now(
                timezone.utc
            ).isoformat(),
            "status": "PAPER_ONLY"
        }

    except Exception as error:
        print(f"Analysis error for {symbol}: {error}")
        return None


def scan_market():
    signals = []

    for symbol in SYMBOLS:
        signal = analyze_symbol(symbol)

        if signal:
            signals.append(signal)

    return signals


if __name__ == "__main__":
    results = scan_market()

    if not results:
        print("No valid signals found.")

    for signal in results:
        print(signal)
