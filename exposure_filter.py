"""
Correlation and exposure filter (SHADOW MODE: it blocks nothing).

Goal: do not treat several highly correlated candidates as independent
opportunities. Two ingredients, kept separate:

1. STRUCTURAL exposure (a fact, not a statistic): the signed assets a
   candidate is long or short, e.g. EUR/USD LONG = +EUR -USD,
   BTCUSDT SHORT = -BTC +USD. Two candidates sharing a signed leg carry
   the same exposure.

2. MEASURED correlation: Pearson correlation of log returns computed from
   candle closes the caller supplies. If there is not enough overlapping
   data the correlation is None ("NO_DATA"). No correlation value is ever
   invented or hard-coded.

The signed correlation of two candidates is corr(returns) multiplied by
the product of their directions, so a LONG on one asset and a SHORT on a
positively correlated asset count as OFFSETTING, not as the same bet.

LIMITATIONS (important)
  * This module is a pure calculator. It holds no state and enforces
    nothing; it is NOT a portfolio-wide exposure control.
  * The shadow ledger feeds it from an in-process cache of recent candles.
    That cache is lost on restart and is not shared between processes, so
    right after a restart pairs report NO_DATA until candles are seen
    again. Peers are read from the database (persistent), their candles
    are not.
  * Correlation is measured on a short window of closed candles and is
    unstable; the threshold is a research default, not a calibrated value.
"""

import math

import pandas as pd

import config

QUOTES = ("FDUSD", "USDT", "USDC", "BUSD", "USD")


def exposure(symbol, direction):
    """Signed exposure legs, e.g. {"EUR": 1, "USD": -1}."""
    sign = 1 if str(direction).upper() == "LONG" else -1
    raw = str(symbol).upper().replace(" ", "")

    if "/" in raw:
        base, quote = raw.split("/", 1)
    else:
        base, quote = raw, None

        for suffix in QUOTES:
            if raw.endswith(suffix) and len(raw) > len(suffix):
                base, quote = raw[:-len(suffix)], "USD"
                break

    legs = {base: sign}

    if quote:
        legs[quote] = -sign

    return legs


def shared_exposure(a, b):
    """Signed legs both candidates hold in the SAME direction."""
    ea = exposure(a["symbol"], a["direction"])
    eb = exposure(b["symbol"], b["direction"])
    return sorted(k for k, v in ea.items() if eb.get(k) == v)


def log_returns(closes):
    values = [float(v) for v in closes if v is not None]
    returns = []

    for earlier, later in zip(values, values[1:]):
        if earlier > 0 and later > 0:
            returns.append(math.log(later / earlier))

    return returns


def pearson(xs, ys):
    n = min(len(xs), len(ys))

    if n < 2:
        return None

    xs, ys = xs[-n:], ys[-n:]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)

    if sxx <= 0 or syy <= 0:
        return None

    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


def measured_correlation(closes_a, closes_b, min_bars=None):
    """Correlation of aligned log returns, or None without enough data."""
    min_bars = min_bars or config.CORRELATION_MIN_BARS
    ra, rb = log_returns(closes_a), log_returns(closes_b)
    n = min(len(ra), len(rb))

    if n < min_bars:
        return None

    value = pearson(ra[-n:], rb[-n:])
    return None if value is None else round(value, 4)


def returns_by_time(frame, as_of=None):
    """
    Log returns indexed by candle open time, from a frame with
    `open_time` and `close`. Only CLOSED candles up to `as_of` (inclusive)
    are used, and a return is dropped when the two candles it spans are
    not adjacent (a gap must not look like one big move).
    """
    if frame is None or len(frame) < 3:
        return pd.Series(dtype=float)

    data = frame[["open_time", "close"]].copy()
    data["open_time"] = pd.to_datetime(data["open_time"], utc=True)
    data = data.drop_duplicates("open_time").sort_values("open_time")

    if as_of is not None:
        data = data[data["open_time"] <= pd.Timestamp(as_of)]

    if len(data) < 3:
        return pd.Series(dtype=float)

    data["close"] = pd.to_numeric(data["close"], errors="coerce")
    step = data["open_time"].diff().median()
    gap_ok = data["open_time"].diff() == step
    ratio = data["close"] / data["close"].shift(1)
    valid = gap_ok & (data["close"] > 0) & (data["close"].shift(1) > 0)
    returns = ratio.where(valid).apply(
        lambda v: math.log(v) if pd.notna(v) and v > 0 else float("nan")
    )
    returns.index = data["open_time"]
    return returns.dropna()


def aligned_correlation(frame_a, frame_b, min_bars=None, as_of=None):
    """
    Correlation of log returns on the COMMON candle timestamps only.

    status: OK, INSUFFICIENT_DATA (fewer than `min_bars` common returns),
    ZERO_VARIANCE. `value` is None unless status is OK. Nothing after
    `as_of` is read.
    """
    min_bars = min_bars or config.CORRELATION_MIN_BARS
    ra = returns_by_time(frame_a, as_of)
    rb = returns_by_time(frame_b, as_of)
    common = ra.index.intersection(rb.index)

    if len(common) < min_bars:
        return {"value": None, "n": int(len(common)),
                "status": "INSUFFICIENT_DATA"}

    value = pearson(list(ra.loc[common]), list(rb.loc[common]))

    if value is None:
        return {"value": None, "n": int(len(common)),
                "status": "ZERO_VARIANCE"}

    return {"value": round(value, 4), "n": int(len(common)),
            "status": "OK"}


def _direction_sign(direction):
    return 1 if str(direction).upper() == "LONG" else -1


def signed_correlation(a, b, corr):
    """Correlation of the two TRADES (direction-adjusted)."""
    if corr is None:
        return None

    return round(
        corr * _direction_sign(a["direction"])
        * _direction_sign(b["direction"]),
        4,
    )


def assess_pair(a, b, closes_a=None, closes_b=None, threshold=None):
    """
    Relationship between two candidates.

    status: CORRELATED (signed corr >= threshold), INDEPENDENT (measured,
    below threshold), NO_DATA (no measurable correlation). `shared_legs`
    is the structural overlap and is reported independently.
    """
    threshold = (
        config.CORRELATION_THRESHOLD if threshold is None else threshold
    )
    shared = shared_exposure(a, b)
    corr = None
    data_status = "NO_DATA"
    n_bars = 0

    if isinstance(closes_a, pd.DataFrame) and isinstance(
        closes_b, pd.DataFrame
    ):
        measured = aligned_correlation(closes_a, closes_b)
        corr = measured["value"]
        data_status, n_bars = measured["status"], measured["n"]
    elif closes_a is not None and closes_b is not None:
        corr = measured_correlation(closes_a, closes_b)
        data_status = "OK" if corr is not None else "INSUFFICIENT_DATA"

    signed = signed_correlation(a, b, corr)

    if signed is None:
        status = "NO_DATA"
    elif signed >= threshold:
        status = "CORRELATED"
    else:
        status = "INDEPENDENT"

    return {
        "symbol": b["symbol"],
        "direction": b["direction"],
        "correlation": corr,
        "signed_correlation": signed,
        "shared_legs": shared,
        "status": status,
        "data_status": data_status,
        "n_bars": n_bars,
    }


def cluster_candidates(candidates, closes_by_symbol, threshold=None):
    """
    Group candidates into clusters of correlated trades (union-find).

    Returns {"clusters": [[index, ...], ...], "effective_independent": n,
    "pairs": [...]}. A cluster of k candidates counts as ONE independent
    opportunity. Pairs with NO_DATA are never merged on numbers; they are
    reported so a human can see the gap.
    """
    count = len(candidates)
    parent = list(range(count))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]

        return i

    pairs = []

    for i in range(count):
        for j in range(i + 1, count):
            a, b = candidates[i], candidates[j]
            result = assess_pair(
                a, b,
                closes_by_symbol.get(a["symbol"]),
                closes_by_symbol.get(b["symbol"]),
                threshold,
            )
            pairs.append({"a": i, "b": j, **result})

            if result["status"] == "CORRELATED":
                parent[find(i)] = find(j)

    groups = {}

    for i in range(count):
        groups.setdefault(find(i), []).append(i)

    clusters = sorted(groups.values())
    return {
        "clusters": clusters,
        "effective_independent": len(clusters),
        "pairs": pairs,
    }
