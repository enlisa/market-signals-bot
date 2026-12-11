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
):
    """
    Round-trip crypto cost: entry fee + exit fee + spread + slippage.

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
    total = entry_fee + exit_fee + float(spread_price) + slippage
    cost_r = total / risk

    return {
        "market": "CRYPTO",
        "entry_fee": round(entry_fee, 8),
        "exit_fee": round(exit_fee, 8),
        "spread": round(float(spread_price), 8),
        "slippage": round(slippage, 8),
        "total_cost_price": round(total, 8),
        "cost_r": round(cost_r, 4),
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
):
    """
    Round-trip forex cost: spread + slippage + commission, in pips.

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
    total_pips = (
        float(spread_pips) + 2 * float(slippage_pips)
        + float(commission_pips)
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
