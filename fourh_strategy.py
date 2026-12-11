"""
MarketScope 4H PAPER strategy: signal rules, cost model and R maths.

PAPER ONLY. This module is pure (no database, no network, no Telegram) so
every rule can be tested on its own. It is a SEPARATE strategy: it shares
only the indicator library with the 1m/5m/15m strategies and never reads
or writes their records.

Strategy: trend pullback continuation, evaluated on FULLY CLOSED candles.

  LONG (SHORT is the exact mirror)
    1. Daily structure   last closed daily candle: EMA20 > EMA50 and
                         close > EMA50.
    2. 4H trend          EMA20 > EMA50 > EMA200 and EMA50 rising over the
                         last 6 candles.
    3. Pullback          within the 6 candles before the signal candle,
                         price traded down to the EMA20 value zone.
    4. Trigger           the signal candle is bullish, closes above its
                         EMA20 and above the previous candle's high.
    5. Not extended      close - EMA20 <= 1.5 ATR.
    6. Momentum          RSI 45-65 and rising versus the previous candle.
    7. Volume (crypto)   volume ratio >= 1.0 (Forex has no volume feed).
    8. Risk band         stop = pullback swing -/+ 0.25 ATR; risk must be
                         1.0-3.0 ATR.
    9. Cost cap          estimated fees + spread + slippage <= 0.25 R.

  Entry   close of the signal candle (reference price)
  Stop    beyond the pullback swing
  TP1     1.5 R: half the position closes, the stop moves to entry
  TP2     3.0 R: the remaining half closes
  Timeout the trade closes at the close of the 18th candle after entry

Nothing here is a prediction of profit. All thresholds are PROVISIONAL
design values, to be judged on forward paper results only.
"""

from datetime import timedelta

import pandas as pd

import config
from indicators import calculate_indicators

CANDLE_HOURS = {"4h": 4, "1d": 24}
STRATEGY_NAME = "FOURH_V1"

PULLBACK_LOOKBACK = 6
SLOPE_LOOKBACK = 6
MAX_EXTENSION_ATR_4H = 1.5


# =========================================================
# CLOSED CANDLES ONLY
# =========================================================

def closed_only(df, now, interval="4h"):
    """
    Keep only candles that are fully closed at `now`: the candle that
    opened at T closes at T + interval, so it is usable only when
    T + interval <= now. This is applied no matter what the data provider
    already filtered, because a half-formed candle would repaint.
    """
    if df is None or df.empty:
        return df

    hours = CANDLE_HOURS[interval]
    now = pd.Timestamp(now)

    if now.tzinfo is None:
        now = now.tz_localize("UTC")

    opens = pd.to_datetime(df["open_time"], utc=True)
    keep = opens + pd.Timedelta(hours=hours) <= now

    return df.loc[keep].sort_values("open_time").reset_index(drop=True)


def latest_closed_open(now, interval="4h"):
    """Open time of the most recent candle that has fully closed."""
    hours = CANDLE_HOURS[interval]
    now = pd.Timestamp(now)

    if now.tzinfo is None:
        now = now.tz_localize("UTC")

    boundary = now.floor(f"{hours}h")

    return boundary - pd.Timedelta(hours=hours)


# =========================================================
# COST MODEL (ASSUMPTIONS, NOT MARKET DATA)
# =========================================================

def pip_size(symbol):
    return 0.01 if "JPY" in str(symbol).upper() else 0.0001


def cost_in_price(market, symbol, entry):
    """
    Estimated round-trip cost as a price distance:
      CRYPTO  2 x (fee + slippage) x price
      FOREX   (assumed spread + 2 x slippage) in pips
    """
    market = str(market).upper()

    if market == "CRYPTO":
        per_side = (
            config.FOURH_CRYPTO_FEE_RATE
            + config.FOURH_CRYPTO_SLIPPAGE_RATE
        )
        return 2 * per_side * float(entry)

    pip = pip_size(symbol)

    return (
        config.FOURH_FOREX_SPREAD_PIPS
        + 2 * config.FOURH_FOREX_SLIPPAGE_PIPS
    ) * pip


def cost_r(market, symbol, entry, risk):
    if risk is None or float(risk) <= 0:
        return None

    return cost_in_price(market, symbol, entry) / float(risk)


# =========================================================
# SETUP EVALUATION
# =========================================================

def prepare(df):
    """Indicators on a closed-candle frame (needs ~220+ candles)."""
    if df is None or len(df) < config.FOURH_MIN_CANDLES:
        raise ValueError("Not enough closed candles for the 4H strategy")

    return calculate_indicators(df.copy()).reset_index(drop=True)


def _ok(row, columns):
    return all(
        column in row.index and not pd.isna(row[column])
        for column in columns
    )


def evaluate_setup(market, symbol, df_4h, df_1d, now):
    """
    Returns (signal_dict, "") or (None, reason). `df_4h` and `df_1d` are
    raw OHLCV frames; they are cut to closed candles here.
    """
    market = str(market).upper()
    now = pd.Timestamp(now)

    closed_4h = closed_only(df_4h, now, "4h")
    closed_1d = closed_only(df_1d, now, "1d")

    try:
        h4 = prepare(closed_4h)
    except ValueError:
        return None, "not_enough_4h_candles"

    try:
        d1 = prepare(closed_1d)
    except ValueError:
        return None, "not_enough_daily_candles"

    signal_row = h4.iloc[-1]
    previous = h4.iloc[-2]
    daily = d1.iloc[-1]

    # The signal candle must be the candle that just closed. A provider
    # lagging behind, or a market pause such as a weekend, would otherwise
    # let an old candle produce a late signal.
    signal_open = pd.Timestamp(signal_row["open_time"])

    if signal_open.tzinfo is None:
        signal_open = signal_open.tz_localize("UTC")

    if signal_open != latest_closed_open(now, "4h"):
        return None, "stale_candle"

    needed = [
        "open", "high", "low", "close", "ema20", "ema50", "ema200",
        "atr14", "rsi14", "trend",
    ]

    if not _ok(signal_row, needed) or not _ok(previous, needed):
        return None, "invalid_indicators"

    if not _ok(daily, ["close", "ema20", "ema50"]):
        return None, "invalid_daily_indicators"

    price = float(signal_row["close"])
    atr = float(signal_row["atr14"])

    if price <= 0 or atr <= 0:
        return None, "invalid_price_or_atr"

    # ---- direction from 4H trend, then every other condition must agree
    if signal_row["trend"] == "BULLISH":
        direction = "LONG"
    elif signal_row["trend"] == "BEARISH":
        direction = "SHORT"
    else:
        return None, "no_4h_trend"

    long_side = direction == "LONG"
    sign = 1 if long_side else -1

    # 1. daily structure
    if long_side:
        daily_ok = (
            daily["ema20"] > daily["ema50"]
            and daily["close"] > daily["ema50"]
        )
    else:
        daily_ok = (
            daily["ema20"] < daily["ema50"]
            and daily["close"] < daily["ema50"]
        )

    if not daily_ok:
        return None, "daily_structure_disagrees"

    # 2. EMA50 slope in the trend direction
    ema50_then = float(h4["ema50"].iloc[-1 - SLOPE_LOOKBACK])

    if (float(signal_row["ema50"]) - ema50_then) * sign <= 0:
        return None, "ema50_not_sloping"

    # 3. pullback into the EMA20 zone before the signal candle
    window = h4.iloc[-1 - PULLBACK_LOOKBACK:-1]

    if long_side:
        pulled_back = bool((window["low"] <= window["ema20"]).any())
    else:
        pulled_back = bool((window["high"] >= window["ema20"]).any())

    if not pulled_back:
        return None, "no_pullback"

    # 4. trigger candle
    if long_side:
        trigger = (
            signal_row["close"] > signal_row["open"]
            and signal_row["close"] > signal_row["ema20"]
            and signal_row["close"] > previous["high"]
        )
    else:
        trigger = (
            signal_row["close"] < signal_row["open"]
            and signal_row["close"] < signal_row["ema20"]
            and signal_row["close"] < previous["low"]
        )

    if not trigger:
        return None, "no_trigger"

    # 5. not extended
    if abs(price - float(signal_row["ema20"])) > (
        MAX_EXTENSION_ATR_4H * atr
    ):
        return None, "extended_entry"

    # 6. momentum
    rsi = float(signal_row["rsi14"])
    rsi_prev = float(previous["rsi14"])

    if long_side:
        momentum_ok = 45 <= rsi <= 65 and rsi > rsi_prev
    else:
        momentum_ok = 35 <= rsi <= 55 and rsi < rsi_prev

    if not momentum_ok:
        return None, "momentum_not_aligned"

    # 7. volume (crypto only)
    volume_ratio = None

    if market == "CRYPTO":
        volume_ratio = signal_row.get("volume_ratio")

        if pd.isna(volume_ratio) or float(volume_ratio) < 1.0:
            return None, "low_volume"

        volume_ratio = float(volume_ratio)

    # 8. stop beyond the pullback swing, inside the risk band
    swing_window = h4.iloc[-PULLBACK_LOOKBACK:]
    pad = config.FOURH_STOP_PAD_ATR * atr

    if long_side:
        stop = float(swing_window["low"].min()) - pad
    else:
        stop = float(swing_window["high"].max()) + pad

    risk = (price - stop) * sign

    if risk <= 0:
        return None, "invalid_stop"

    if not (
        config.FOURH_MIN_RISK_ATR * atr
        <= risk
        <= config.FOURH_MAX_RISK_ATR * atr
    ):
        return None, "risk_out_of_band"

    # 9. cost cap
    estimated_cost_r = cost_r(market, symbol, price, risk)

    if (
        estimated_cost_r is None
        or estimated_cost_r > config.FOURH_MAX_COST_R
    ):
        return None, "cost_too_high"

    tp1 = price + sign * config.FOURH_TP1_R * risk
    tp2 = price + sign * config.FOURH_TP2_R * risk

    if min(price, stop, tp1, tp2) <= 0:
        return None, "invalid_levels"

    candle_open = pd.Timestamp(signal_row["open_time"])

    if candle_open.tzinfo is None:
        candle_open = candle_open.tz_localize("UTC")

    return {
        "strategy": STRATEGY_NAME,
        "market": market,
        "symbol": symbol,
        "direction": direction,
        "entry": price,
        "stop_loss": stop,
        "tp1": tp1,
        "tp2": tp2,
        "risk_distance": risk,
        "atr": atr,
        "rsi": round(rsi, 2),
        "volume_ratio": volume_ratio,
        "estimated_cost_r": round(estimated_cost_r, 4),
        "signal_candle_open": candle_open.isoformat(),
        "signal_candle_close": (
            candle_open + pd.Timedelta(hours=4)
        ).isoformat(),
        "conditions": {
            "daily_structure": True,
            "trend_4h": True,
            "pullback": True,
            "trigger": True,
            "not_extended": True,
            "momentum": True,
            "volume": market == "CRYPTO" or None,
            "risk_band": True,
            "cost_cap": True,
        },
    }, ""


# =========================================================
# LIFECYCLE ON CLOSED CANDLES
# =========================================================

def gross_r_from_levels(direction, entry, risk, tp1_hit, exit_price,
                        leg_fraction=None):
    """Gross R of a trade given what happened, before costs."""
    fraction = (
        config.FOURH_TP1_FRACTION
        if leg_fraction is None else leg_fraction
    )
    sign = 1 if direction == "LONG" else -1
    exit_r = (float(exit_price) - float(entry)) * sign / float(risk)

    if tp1_hit:
        return fraction * config.FOURH_TP1_R + (1 - fraction) * exit_r

    return exit_r


def advance(signal, candle):
    """
    Apply ONE fully closed candle to an ACTIVE signal.

    `signal` needs direction, entry, stop_loss, tp1, tp2, risk_distance,
    tp1_hit, candles_held. `candle` needs open_time, open, high, low,
    close. Returns a dict describing what happened:

        {"event": None | "TP1" | "CLOSE", "tp1_hit": bool,
         "result": None | "STOP" | "TP1_BE" | "TP2" | "TIMEOUT",
         "exit_price": float | None, "ambiguous": bool,
         "candles_held": int}

    Conservative intrabar order: a candle that touches both the stop and a
    target is treated as stopped (and flagged ambiguous), because the
    order of events inside a candle is unknown.
    """
    long_side = signal["direction"] == "LONG"
    entry = float(signal["entry"])
    risk = float(signal["risk_distance"])
    high = float(candle["high"])
    low = float(candle["low"])
    close = float(candle["close"])
    held = int(signal.get("candles_held") or 0) + 1
    tp1_hit = bool(signal.get("tp1_hit"))

    stop = entry if tp1_hit else float(signal["stop_loss"])
    tp1 = float(signal["tp1"])
    tp2 = float(signal["tp2"])

    def touched(level, kind):
        if kind == "stop":
            return low <= level if long_side else high >= level
        return high >= level if long_side else low <= level

    out = {
        "event": None, "tp1_hit": tp1_hit, "result": None,
        "exit_price": None, "ambiguous": False, "candles_held": held,
    }

    if not tp1_hit:
        stop_hit = touched(stop, "stop")
        tp1_touched = touched(tp1, "target")

        if stop_hit:
            out.update(
                event="CLOSE", result="STOP", exit_price=stop,
                ambiguous=tp1_touched,
            )
            return out

        if tp1_touched:
            out.update(event="TP1", tp1_hit=True)

            # The stop now sits at entry. If this same candle also
            # returned to entry, the order is unknown: assume it did.
            be_touched = touched(entry, "stop")
            tp2_touched = touched(tp2, "target")

            if be_touched:
                out.update(
                    event="CLOSE", result="TP1_BE", exit_price=entry,
                    ambiguous=True,
                )
            elif tp2_touched:
                out.update(
                    event="CLOSE", result="TP2", exit_price=tp2,
                )

            if out["event"] == "CLOSE":
                return out

            tp1_hit = True
    else:
        be_touched = touched(entry, "stop")
        tp2_touched = touched(tp2, "target")

        if be_touched:
            out.update(
                event="CLOSE", result="TP1_BE", exit_price=entry,
                ambiguous=tp2_touched,
            )
            return out

        if tp2_touched:
            out.update(event="CLOSE", result="TP2", exit_price=tp2)
            return out

    if held >= config.FOURH_MAX_HOLD_CANDLES:
        out.update(
            event="CLOSE", result="TIMEOUT", exit_price=close,
            tp1_hit=tp1_hit,
        )

    return out


def final_r(signal, outcome):
    """(gross_r, cost_r, net_r) for a closed outcome."""
    risk = float(signal["risk_distance"])
    gross = gross_r_from_levels(
        signal["direction"], signal["entry"], risk,
        outcome["tp1_hit"], outcome["exit_price"],
    )
    cost = cost_r(
        signal["market"], signal["symbol"], signal["entry"], risk
    ) or 0.0

    return gross, cost, gross - cost


def cooldown_until(close_time, candles=None):
    candles = (
        config.FOURH_COOLDOWN_CANDLES if candles is None else candles
    )

    return pd.Timestamp(close_time) + timedelta(hours=4 * candles)
