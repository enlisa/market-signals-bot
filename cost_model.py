"""
Shadow cost model. Crypto and Forex are calculated separately.

Rules
  * Every figure is labelled MEASURED (supplied by the caller from a real
    quote) or ESTIMATE (config default). Nothing here is exchange or broker
    data unless the caller passes it in.
  * Gross R and net R are always separate fields. `net_r` is None unless a
    gross R was supplied, and it is never filled with the gross value.
  * Nothing here changes a stored outcome or any historical R value.

Costs are expressed in PRICE units for one unit of the instrument, then in
R (cost / risk distance).
"""

import config

MEASURED = "MEASURED"
ESTIMATE = "ESTIMATE"

CRYPTO_QUOTE_NOTE = "fees and slippage are config estimates"


def pip_size(symbol):
    """0.01 for JPY quotes, 0.0001 otherwise (documented convention)."""
    return 0.01 if str(symbol).upper().replace("/", "").endswith("JPY") \
        else 0.0001


def _net(gross_r, cost_r):
    if gross_r is None or cost_r is None:
        return None

    return round(float(gross_r) - float(cost_r), 4)


def crypto_cost(
    entry,
    risk_distance,
    gross_r=None,
    fee_rate=None,
    spread_price=None,
    slippage_rate=None,
    entry_includes_half_spread=False,
):
    """
    Round-trip crypto cost: entry fee + exit fee + spread + slippage.

    Units: every *_price figure is quote currency per 1 unit of base for
    ONE round trip; every *_r figure is that value divided by
    `risk_distance` (also in price). `fee_rate` and `slippage_rate` are
    PER SIDE fractions of the entry price (0.001 = 0.1%); slippage is
    charged on entry and on exit, fees are charged on entry and on exit.

    Spread: a market round trip crosses the spread twice (half at each
    side), i.e. ONE full spread when the reference entry is a mid or a
    last-trade price. If the entry price is already the ASK (LONG) or BID
    (SHORT), the entry already paid half the spread, so pass
    `entry_includes_half_spread=True` and only the other half is charged
    (no double counting).

    `spread_price` (ask - bid, in price) is MEASURED when given; otherwise
    an ESTIMATE from config. Slippage is always an ESTIMATE unless the
    caller passes a value. Slippage is applied on entry and on exit.
    """
    entry = float(entry)
    risk = float(risk_distance)

    if entry <= 0 or risk <= 0:
        raise ValueError("entry and risk_distance must be positive")

    fee_rate = config.CRYPTO_FEE_RATE if fee_rate is None else fee_rate
    spread_measured = spread_price is not None
    slippage_given = slippage_rate is not None

    if spread_price is None:
        spread_price = entry * config.SHADOW_CRYPTO_SPREAD_RATE

    if slippage_rate is None:
        slippage_rate = config.SHADOW_CRYPTO_SLIPPAGE_RATE

    entry_fee = entry * fee_rate
    exit_fee = entry * fee_rate
    slippage = entry * slippage_rate * 2
    spread_cost = float(spread_price) * (
        0.5 if entry_includes_half_spread else 1.0
    )
    total = entry_fee + exit_fee + spread_cost + slippage
    cost_r = total / risk

    return {
        "market": "CRYPTO",
        "entry_fee": round(entry_fee, 8),
        "exit_fee": round(exit_fee, 8),
        "spread": round(spread_cost, 8),
        "spread_quoted": round(float(spread_price), 8),
        "slippage": round(slippage, 8),
        "total_cost_price": round(total, 8),
        "cost_r": round(cost_r, 4),
        "fee_r": round((entry_fee + exit_fee) / risk, 4),
        "spread_r": round(spread_cost / risk, 4),
        "slippage_r": round(slippage / risk, 4),
        "risk_distance": round(risk, 8),
        "risk_pct_of_entry": round(risk / entry * 100, 5),
        "cost_pct_of_entry": round(total / entry * 100, 5),
        "entry_includes_half_spread": bool(entry_includes_half_spread),
        "units": {"price": "quote per base, one round trip",
                  "r": "price cost / risk_distance"},
        "basis": {
            "fee": ESTIMATE,
            "spread": MEASURED if spread_measured else ESTIMATE,
            "slippage": MEASURED if slippage_given else ESTIMATE,
        },
        "gross_r": None if gross_r is None else round(float(gross_r), 4),
        "net_r": _net(gross_r, cost_r),
        "note": CRYPTO_QUOTE_NOTE,
    }


def forex_cost(
    symbol,
    risk_distance,
    gross_r=None,
    spread_pips=None,
    slippage_pips=None,
    commission_pips=None,
    entry_includes_half_spread=False,
):
    """
    Round-trip forex cost: spread + slippage + commission, in pips.

    Units: `spread_pips` is the quoted spread in pips; `slippage_pips` is
    PER SIDE (charged twice); `commission_pips` is the ROUND-TRIP total.
    One pip = `pip_size(symbol)` in price. `risk_distance` is in price.
    `entry_includes_half_spread` works as for crypto (no double count).

    The live bot has no spread data (`FOREX_SPREAD_PIPS` is None). Without
    a caller-supplied spread the figure is an ESTIMATE from config.
    """
    risk = float(risk_distance)

    if risk <= 0:
        raise ValueError("risk_distance must be positive")

    spread_measured = spread_pips is not None
    slippage_given = slippage_pips is not None
    commission_given = commission_pips is not None

    if spread_pips is None:
        spread_pips = config.SHADOW_FOREX_SPREAD_PIPS

    if slippage_pips is None:
        slippage_pips = config.SHADOW_FOREX_SLIPPAGE_PIPS

    if commission_pips is None:
        commission_pips = config.SHADOW_FOREX_COMMISSION_PIPS

    pip = pip_size(symbol)
    spread_cost_pips = float(spread_pips) * (
        0.5 if entry_includes_half_spread else 1.0
    )
    slippage_total_pips = 2 * float(slippage_pips)
    total_pips = (
        spread_cost_pips + slippage_total_pips + float(commission_pips)
    )
    total = total_pips * pip
    cost_r = total / risk

    return {
        "market": "FOREX",
        "spread_pips": float(spread_pips),
        "slippage_pips": float(slippage_pips),
        "commission_pips": float(commission_pips),
        "total_cost_pips": round(total_pips, 4),
        "total_cost_price": round(total, 8),
        "cost_r": round(cost_r, 4),
        "spread_r": round(spread_cost_pips * pip / risk, 4),
        "slippage_r": round(slippage_total_pips * pip / risk, 4),
        "commission_r": round(float(commission_pips) * pip / risk, 4),
        "pip_size": pip,
        "risk_distance": round(risk, 8),
        "risk_pips": round(risk / pip, 3),
        "entry_includes_half_spread": bool(entry_includes_half_spread),
        "units": {"price": "quote per base, one round trip",
                  "pips": "pips, one round trip",
                  "r": "price cost / risk_distance"},
        "basis": {
            "spread": MEASURED if spread_measured else ESTIMATE,
            "slippage": MEASURED if slippage_given else ESTIMATE,
            "commission": MEASURED if commission_given else ESTIMATE,
        },
        "gross_r": None if gross_r is None else round(float(gross_r), 4),
        "net_r": _net(gross_r, cost_r),
        "note": "spread, slippage and commission are config estimates",
    }


def candidate_cost(market, symbol, entry, risk_distance, **kwargs):
    """Dispatch by market; gross R is unknown at signal time (None)."""
    if str(market).upper() == "CRYPTO":
        return crypto_cost(entry, risk_distance, **kwargs)

    return forex_cost(symbol, risk_distance, **kwargs)
