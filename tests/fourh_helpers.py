"""Deterministic 4H / daily candle builders for the 4H strategy tests."""
import numpy as np
import pandas as pd

NOW = pd.Timestamp("2026-12-09 08:30", tz="UTC")   # 08:00 candle just closed
SIGNAL_OPEN = pd.Timestamp("2026-12-09 04:00", tz="UTC")


def _frame(opens, closes, highs, lows, vols, end_open, hours):
    n = len(closes)
    idx = pd.date_range(end=end_open, periods=n, freq=f"{hours}h")
    return pd.DataFrame({
        "open_time": idx, "open": opens, "high": highs, "low": lows,
        "close": closes, "volume": vols,
    })


def trend_frame(n=420, hours=4, base=100.0, step=0.0035, noise=0.006,
                seed=3, end_open=SIGNAL_OPEN, direction="LONG",
                volume=100.0):
    """A steady trend with realistic candle ranges, ending at end_open."""
    rng = np.random.default_rng(seed)
    sign = 1 if direction == "LONG" else -1
    closes = [base]
    for _ in range(n - 1):
        closes.append(closes[-1] * (1 + sign * step
                                    + rng.normal(0, noise * 0.25)))
    closes = np.array(closes)
    opens = np.concatenate(([base], closes[:-1]))
    rng_hl = np.abs(rng.normal(0, noise, n)) * closes
    highs = np.maximum(opens, closes) + rng_hl
    lows = np.minimum(opens, closes) - rng_hl
    vols = volume * (1 + np.abs(rng.normal(0, 0.3, n)))
    return _frame(opens, closes, highs, lows, vols, end_open, hours)


def with_pullback_and_trigger(df, direction="LONG", depth=0.035,
                              trigger_gain=0.012, volume_mult=2.0):
    """
    Rewrite the last 5 candles: 3 pullback candles (toward EMA20), one
    reversal candle, then a trigger candle closing beyond the previous
    candle's extreme. Returns a copy.
    """
    d = df.copy().reset_index(drop=True)
    sign = 1 if direction == "LONG" else -1
    price = float(d["close"].iloc[-6])
    rows = []
    for i in range(3):
        o = price
        c = price * (1 - sign * depth / 3)
        rows.append((o, c))
        price = c
    # small reversal candle
    o = price
    c = price * (1 + sign * 0.002)
    rows.append((o, c))
    price = c
    # trigger candle: closes beyond previous extreme
    o = price
    c = price * (1 + sign * trigger_gain)
    rows.append((o, c))
    for k, (o, c) in enumerate(rows):
        i = len(d) - 5 + k
        span = abs(c - o)
        wick = 0.004 * o
        d.loc[i, "open"] = o
        d.loc[i, "close"] = c
        d.loc[i, "high"] = max(o, c) + wick * (0.5 if k == 4 else 1)
        d.loc[i, "low"] = min(o, c) - wick * (0.5 if k == 4 else 1)
    d.loc[len(d) - 1, "volume"] = d["volume"].iloc[-30:-1].mean() * volume_mult
    return d
