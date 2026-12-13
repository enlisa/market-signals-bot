"""
Registration and publication checks for 15M-ONLY signals.

A 15M signal is a fixed-price PENDING entry (entry_mode LIMIT). It is
registered, and therefore published to Telegram, only when ALL hold:

  1. ENTRY_MODEL is PENDING (the emergency IMMEDIATE switch would turn the
     signal into an instant fill, which this strategy never does).
  2. No duplicate for the same market, symbol, direction and 15m candle,
     no open signal, no cooldown (signal_tracker.can_register).
  3. At least M15_MIN_REACTION_MINUTES remain before the entry deadline.
  4. A CURRENT price exists (live Binance bid/ask for Crypto; the last
     closed 1m candle, at most a few minutes old, for Forex) and it has not
     already passed the entry price.

Every refusal is recorded with its reason (signal_engine_15m.DECISIONS and
the log). 1m data is used here only to read the current price for the
execution check; it never influences the analysis.
"""

import logging

import pandas as pd

import config
import entry_rules_15m as rules
import m15_decisions
import outbox_15m
import signal_engine_15m as engine
import signal_tracker as st

logger = logging.getLogger("MarketScope.M15")

MAX_FOREX_QUOTE_AGE_SECONDS = 180


def crypto_quote(symbol):
    from market_data import get_book_ticker

    return get_book_ticker(symbol)


def forex_last_price(symbol):
    """(price, age_seconds) from the last closed 1m candle, or (None, None)."""
    from forex_data import get_forex_data

    df = get_forex_data(symbol=symbol, interval="1min", outputsize=5)

    if df is None or df.empty:
        return None, None

    row = df.iloc[-1]
    closed_at = pd.Timestamp(row["open_time"]) + pd.Timedelta(minutes=1)
    age = (pd.Timestamp.now(tz="UTC") - closed_at).total_seconds()

    return float(row["close"]), age


def _decision_key(signal, market):
    return (signal.get("strategy", config.M15_STRATEGY_ID), market,
            signal.get("symbol"), signal.get("candle_open"))


def _finish(signal, market, decision, reason, signal_id=None, **detail):
    try:
        m15_decisions.finish(*_decision_key(signal, market), decision,
                             reason, detail or None, signal_id=signal_id)

    except Exception:
        logger.exception("M15 could not store the final decision")


def _reject(signal, market, reason, **detail):
    engine.record(market, signal.get("symbol"), reason,
                  direction=signal.get("direction"), **detail)
    _finish(signal, market, m15_decisions.CANCELLED, reason, **detail)

    return {"status": "rejected", "reason": reason}


def register_m15_signal(signal, market, now=None, get_quote=None,
                        get_forex_price=None, register=None):
    market = str(market).upper()
    now = pd.Timestamp(now) if now is not None else pd.Timestamp(
        st.utc_now())

    # Nothing is published without a stored decision. The engine already
    # claimed the candle (QUALIFIED); a direct caller claims it here. A
    # candle that already has any other decision is never published.
    try:
        key = _decision_key(signal, market)
        row = m15_decisions.get(*key)

        if row is None:
            m15_decisions.claim(*key, m15_decisions.QUALIFIED, "qualified")
            row = m15_decisions.get(*key)

    except Exception:
        logger.exception("M15 decision could not be stored")
        engine.record(market, signal.get("symbol"), "decision_not_stored")
        return {"status": "rejected", "reason": "decision_not_stored"}

    if row is None or row["decision"] != m15_decisions.QUALIFIED:
        engine.record(market, signal.get("symbol"), "already_decided",
                      decision=row["decision"] if row else None)
        return {"status": "rejected", "reason": "already_decided"}

    if not m15_decisions.owns(*key):
        # QUALIFIED by an earlier process that never published it. Fail
        # closed: an old decision is never recovered and published later.
        engine.record(market, signal.get("symbol"), "decision_not_owned")
        return {"status": "rejected", "reason": "decision_not_owned"}

    if config.ENTRY_MODEL != "PENDING":
        return _reject(signal, market, "entry_model_not_pending")

    ok, reason = st.can_register(signal, market)

    if not ok:
        return _reject(signal, market, reason)

    deadline = pd.Timestamp(signal["valid_until"])
    ok, left = rules.reaction_ok(now, deadline)

    if not ok:
        return _reject(signal, market, rules.REASON_NO_REACTION,
                       seconds_left=round(left))

    direction = signal["direction"]
    spread = None

    try:
        if market == "CRYPTO":
            quote = (get_quote or crypto_quote)(signal["symbol"])
            price = quote["ask"] if direction == "LONG" else quote["bid"]
            spread = quote.get("spread")
            bid, ask = quote["bid"], quote["ask"]

        else:
            price, age = (get_forex_price or forex_last_price)(
                signal["symbol"])
            bid = ask = None

            if age is not None and age > MAX_FOREX_QUOTE_AGE_SECONDS:
                return _reject(signal, market, rules.REASON_NO_PRICE,
                               age_seconds=round(age))

    except Exception:
        logger.exception("M15 current price unavailable for %s",
                         signal.get("symbol"))
        return _reject(signal, market, rules.REASON_NO_PRICE)

    ok, reason = rules.approach_ok(direction, signal["entry"], price)

    if not ok:
        return _reject(signal, market, reason, entry=signal["entry"],
                       current=price)

    prepared = dict(signal)
    prepared["entry_mode"] = "LIMIT"
    prepared["market"] = market
    prepared["time"] = now.isoformat()
    prepared["activation_not_before"] = rules.activation_cutoff(
        now).isoformat()
    prepared["spread"] = spread

    if market == "CRYPTO" and spread is not None:
        risk = float(signal["risk_distance"])
        prepared["cost_to_risk"] = (
            (spread + 2.0 * config.CRYPTO_FEE_RATE * float(signal["entry"]))
            / risk if risk > 0 else None)

    not_after = prepared["activation_not_before"]

    def on_created(conn, new_signal_id):
        # Same transaction as the signal: the notification is queued and
        # the decision becomes PUBLISHED atomically with the registration.
        # PUBLISHED means "registered and queued for Telegram", NOT
        # "delivered": delivery has its own state in m15_outbox.
        outbox_15m.enqueue_in_txn(conn, new_signal_id, market, prepared,
                                  deadline, not_after, now=now)
        m15_decisions.finish_in_txn(
            conn, *_decision_key(signal, market),
            m15_decisions.PUBLISHED, "published_queued",
            signal_id=new_signal_id)

    try:
        signal_id, created = (register or st.register_signal_ex)(
            prepared,
            market=market,
            execution_price=float(signal["entry"]),
            bid=bid, ask=ask, spread=spread,
            entry_time=now.isoformat(),
            entry_mode="LIMIT",
            entry_deadline=deadline.isoformat(),
            activation_not_before=not_after,
            on_created=on_created,
        )

    except st.SignalRejected as exc:
        return _reject(signal, market, str(getattr(exc, "reason", exc)))

    if not created:
        return _reject(signal, market, "duplicate_key")

    m15_decisions.OWNED.discard(_decision_key(signal, market))
    engine.record(market, signal["symbol"], "published",
                  direction=direction, signal_id=signal_id,
                  seconds_left=round(left))

    return {
        "status": "registered",
        "prepared": prepared,
        "signal_id": signal_id,
        "entry_price": float(signal["entry"]),
    }
