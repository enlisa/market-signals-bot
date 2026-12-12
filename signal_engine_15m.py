"""
15M-ONLY scanners (Crypto and Forex).

Decisions are stored in the m15_decisions table (migration v6) BEFORE any
publication, so a restart or a second process can neither re-evaluate nor
re-publish a candle. The in-memory sets are only a cache.

Fetches ONLY 15-minute candles (Binance `15m`, Twelve Data `15min`) and
hands them to strategy_15m. A symbol is evaluated once per closed 15m
candle. Signals are produced only while at least the minimum reaction time
remains before the entry deadline; every decision, including every
cancellation and its reason, is recorded in DECISIONS and logged.

The shadow ledger is intentionally not called from here.
"""

import logging
from collections import deque

import pandas as pd

import config
import entry_rules_15m as rules
import m15_decisions
import strategy_15m as strat

logger = logging.getLogger("MarketScope.M15")

# Bounded in-memory record of decisions and cancellations (also logged).
DECISIONS = deque(maxlen=1000)

# (market, symbol, candle_open) already evaluated in this process.
_evaluated = set()


def reset_state():
    _evaluated.clear()
    m15_decisions.reset_memory()
    DECISIONS.clear()


def record(market, symbol, reason, **detail):
    entry = {"market": market, "symbol": symbol, "reason": reason, **detail}
    DECISIONS.append(entry)
    logger.info("M15 %s %s: %s %s", market, symbol, reason, detail or "")

    return entry


def fetch_crypto_15m(symbol):
    from market_data import get_market_data

    return get_market_data(
        symbol=symbol, interval="15m", limit=config.CRYPTO_CANDLE_LIMIT)


def fetch_forex_15m(symbol):
    from forex_data_15m import get_forex_data_15m

    return get_forex_data_15m(symbol)


def expected_candle_open(now):
    """Open time of the most recent 15m candle that is closed at `now`."""
    return pd.Timestamp(now).floor(
        f"{config.M15_TIMEFRAME_MINUTES}min") - strat.CANDLE


def _decide(market, symbol, candle_key, decision, reason, **detail):
    """Persist a final decision for this candle (atomic, idempotent)."""
    created = m15_decisions.claim(
        config.M15_STRATEGY_ID, market, symbol, candle_key,
        decision, reason, detail or None)
    _evaluated.add((market, symbol, candle_key))

    return created


def _max_attempts():
    return 1 + config.M15_DATA_RETRIES


def _failed_attempt(market, symbol, candle_key, reason, **detail):
    """
    The newest closed candle could not be obtained (feed not updated, or
    the request failed). The attempt was already COUNTED in the database
    before the request, so the limit survives restarts and other processes.
    After `1 + M15_DATA_RETRIES` requests the candle is closed as
    DATA_UNAVAILABLE and no further request is made for it.
    """
    state = m15_decisions.end_attempt_failed(
        config.M15_STRATEGY_ID, market, symbol, candle_key, reason,
        _max_attempts(), detail or None)
    record(market, symbol, reason, state=state,
           attempts_allowed=_max_attempts(), **detail)

    if state != m15_decisions.RETRYING:
        _evaluated.add((market, symbol, candle_key))
        record(market, symbol, "data_unavailable_giving_up",
               attempts_allowed=_max_attempts())

    return None


def analyze_symbol_15m(symbol, market, fetch, now=None):
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")
    expected = expected_candle_open(now)
    candle_key = expected.isoformat()
    key = (market, symbol, candle_key)

    if key in _evaluated:
        return None

    row = m15_decisions.get(config.M15_STRATEGY_ID, market, symbol,
                            candle_key)

    if row is not None and row["decision"] != m15_decisions.RETRYING:
        # Decided earlier (before a restart, or by another process).
        _evaluated.add(key)
        record(market, symbol, "already_decided", candle=candle_key)
        return None

    # Count the request BEFORE making it: a crash during the request, a
    # restart or a second process can never exceed the budget.
    allowed, used, state = m15_decisions.begin_attempt(
        config.M15_STRATEGY_ID, market, symbol, candle_key, _max_attempts())

    if not allowed:
        _evaluated.add(key)
        record(market, symbol, "no_request_budget", state=state,
               attempts=used, candle=candle_key)
        return None

    try:
        frame = fetch(symbol)

    except Exception as exc:
        # Only the exception TYPE is logged: messages can carry URLs.
        logger.warning("M15 %s %s fetch failed: %s", market, symbol,
                       type(exc).__name__)
        return _failed_attempt(market, symbol, candle_key, "fetch_error",
                               error=type(exc).__name__)

    signal, reason, detail = strat.analyze_15m(frame, symbol, market, now)

    if reason == "INSUFFICIENT_DATA":
        record(market, symbol, "INSUFFICIENT_DATA", **detail)
        _decide(market, symbol, candle_key, m15_decisions.INSUFFICIENT_DATA,
                "INSUFFICIENT_DATA", **detail)
        return None

    latest_open = pd.Timestamp(detail["candle_open"]) \
        if "candle_open" in detail else None

    if latest_open is not None and latest_open < expected:
        # The feed has not published the newest closed candle yet.
        return _failed_attempt(market, symbol, candle_key, "data_not_updated",
                               latest=detail["candle_open"],
                               expected=candle_key)

    if signal is None:
        record(market, symbol, reason, **detail)
        _decide(market, symbol, candle_key, m15_decisions.REJECTED,
                reason, **detail)
        return None

    ok, left = rules.reaction_ok(now, signal["valid_until"])

    if not ok:
        record(market, symbol, rules.REASON_NO_REACTION,
               seconds_left=round(left), direction=signal["direction"])
        _decide(market, symbol, candle_key, m15_decisions.CANCELLED,
                rules.REASON_NO_REACTION, direction=signal["direction"],
                seconds_left=round(left), score=signal["quality_score"])
        return None

    # The decision is stored BEFORE the signal can be published. Only the
    # caller that creates the row may publish; after a restart or in a
    # second process the claim fails and nothing is published again.
    if not _decide(market, symbol, candle_key, m15_decisions.QUALIFIED,
                   "qualified", direction=signal["direction"],
                   score=signal["quality_score"], seconds_left=round(left)):
        record(market, symbol, "already_decided", candle=candle_key)
        return None

    signal["market"] = market
    signal["time"] = now.isoformat()
    record(market, symbol, "qualified", direction=signal["direction"],
           score=signal["quality_score"], seconds_left=round(left))

    return signal


def _scan(market, symbols, fetch, now):
    signals = []

    for symbol in symbols:
        try:
            signal = analyze_symbol_15m(symbol, market, fetch, now)

        except Exception:
            logger.exception("M15 %s analysis error for %s", market, symbol)
            record(market, symbol, "analysis_error")
            continue

        if signal:
            signals.append(signal)

    return signals


def scan_market_15m(now=None, fetch=None):
    return _scan("CRYPTO", config.CRYPTO_SYMBOLS,
                 fetch or fetch_crypto_15m, now)


def scan_forex_market_15m(now=None, fetch=None):
    return _scan("FOREX", config.FOREX_SYMBOLS,
                 fetch or fetch_forex_15m, now)
