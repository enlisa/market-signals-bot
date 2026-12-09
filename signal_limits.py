"""
Publication limits: minimum Quality Score and a global rolling-window cap.

This module does not touch the strategy, scoring or tracking. It only
decides which already-validated signals may be published, and keeps a
persistent, atomic quota across Crypto and Forex.

Storage: an additive table `signal_publication_log`, created lazily with
CREATE TABLE IF NOT EXISTS (no schema migration; older code ignores it).
"""
import logging
import math
from datetime import datetime, timedelta, timezone

import config
import db

logger = logging.getLogger("MarketScope")

# A reservation that never finished (crash) stops counting after this.
RESERVATION_TTL_MINUTES = 10

QUOTE_SUFFIXES = ("FDUSD", "USDT", "USDC", "BUSD", "USD")


def now_utc():
    return datetime.now(timezone.utc)


def _parse(value):
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed


# =========================================================
# QUALITY FILTER AND SELECTION (pure functions)
# =========================================================

def score_of(signal):
    """Existing Quality Score, or None if missing/invalid."""
    try:
        value = float(signal.get("quality_score"))
    except (TypeError, ValueError):
        return None

    return None if math.isnan(value) else value


def is_eligible(signal):
    score = score_of(signal)

    return score is not None and score >= config.MIN_SIGNAL_QUALITY_SCORE


def exposure(signal):
    """
    Net currency/asset exposure of a signal as {asset: +1/-1}.
    Forex EUR/USD LONG = {EUR: +1, USD: -1}. Crypto BTCUSDT LONG =
    {BTC: +1} (the quote stablecoin is ignored).
    """
    symbol = str(signal.get("symbol", "")).upper()
    sign = 1 if str(signal.get("direction", "")).upper() == "LONG" else -1

    if "/" in symbol:
        base, _, quote = symbol.partition("/")
        return {base: sign, quote: -sign}

    for suffix in QUOTE_SUFFIXES:
        if symbol.endswith(suffix) and len(symbol) > len(suffix):
            return {symbol[: -len(suffix)]: sign}

    return {symbol: sign}


def correlated(a, b):
    """True when two signals carry the same exposure to any asset."""
    ea, eb = exposure(a), exposure(b)

    return any(asset in eb and eb[asset] == sign for asset, sign in ea.items())


def select_candidates(signals, open_signals=()):
    """
    Eligible signals only (score >= MIN_SIGNAL_QUALITY_SCORE), best first,
    one per symbol+direction, skipping candidates that duplicate the
    exposure of an already selected or currently open signal.
    Existing scores only; no new formula.
    """
    eligible = [s for s in signals if is_eligible(s)]

    # highest score first; stable for equal scores (scan order kept)
    ranked = sorted(eligible, key=lambda s: -score_of(s))

    chosen, seen = [], set()

    for signal in ranked:
        key = (
            str(signal.get("symbol", "")).upper(),
            str(signal.get("direction", "")).upper(),
        )

        if key in seen:
            continue

        if any(correlated(signal, other) for other in chosen):
            logger.info("Signal %s skipped: correlated exposure", key)
            continue

        if any(correlated(signal, other) for other in open_signals):
            logger.info("Signal %s skipped: overlaps an open signal", key)
            continue

        seen.add(key)
        chosen.append(signal)

    return chosen


# =========================================================
# PERSISTENT ROLLING QUOTA
# =========================================================

def _ensure_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signal_publication_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            market TEXT NOT NULL,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            quality_score REAL,
            state TEXT NOT NULL,
            reserved_at TEXT NOT NULL,
            published_at TEXT,
            signal_id INTEGER,
            signal_key TEXT
        )
    """)


def _used(conn, now):
    """Signals counted inside the rolling window ending at `now`."""
    window = timedelta(minutes=config.SIGNAL_RATE_WINDOW_MINUTES)
    cutoff = now - window
    reservation_cutoff = max(
        cutoff, now - timedelta(minutes=RESERVATION_TTL_MINUTES)
    )
    used = 0
    logged_keys = set()

    for row in conn.execute(
        "SELECT state, reserved_at, published_at, signal_key "
        "FROM signal_publication_log"
    ):
        if row["signal_key"]:
            logged_keys.add(row["signal_key"])

        if row["state"] == "PUBLISHED":
            stamp = _parse(row["published_at"])

            if stamp and stamp > cutoff:
                used += 1

        elif row["state"] == "RESERVED":
            stamp = _parse(row["reserved_at"])

            if stamp and stamp > reservation_cutoff:
                used += 1

    # Signals published before this feature existed (or by an older
    # version) are still real publications: count them from history.
    for row in conn.execute(
        "SELECT signal_key, created_at FROM tracked_signals "
        "ORDER BY id DESC LIMIT 500"
    ):
        if row["signal_key"] in logged_keys:
            continue

        stamp = _parse(row["created_at"])

        if stamp and stamp > cutoff:
            used += 1

    return used


def used_in_window(now=None):
    db.ensure_ready()

    with db.transaction() as conn:
        _ensure_table(conn)
        return _used(conn, now or now_utc())


def reserve(signal, market, now=None):
    """
    Atomically take one slot (BEGIN IMMEDIATE). Returns a reservation id,
    or None when the rolling window is full. Safe across threads, scanner
    overlaps and processes sharing the database.
    """
    db.ensure_ready()
    now = now or now_utc()

    with db.transaction() as conn:
        _ensure_table(conn)

        if _used(conn, now) >= config.MAX_SIGNALS_PER_HOUR:
            return None

        cursor = conn.execute(
            "INSERT INTO signal_publication_log "
            "(market, symbol, direction, quality_score, state, reserved_at) "
            "VALUES (?, ?, ?, ?, 'RESERVED', ?)",
            (
                str(market).upper(),
                str(signal.get("symbol", "")).upper(),
                str(signal.get("direction", "")).upper(),
                score_of(signal),
                now.isoformat(),
            ),
        )

        return cursor.lastrowid


def attach(reservation_id, signal_id):
    """Link the reservation to the registered signal (counts it once)."""
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT signal_key FROM tracked_signals WHERE id = ?",
            (signal_id,),
        ).fetchone()

        conn.execute(
            "UPDATE signal_publication_log "
            "SET signal_id = ?, signal_key = ? WHERE id = ?",
            (signal_id, row["signal_key"] if row else None, reservation_id),
        )


def release(reservation_id):
    """Give the slot back (nothing was published)."""
    with db.transaction() as conn:
        conn.execute(
            "UPDATE signal_publication_log SET state = 'FAILED' "
            "WHERE id = ? AND state = 'RESERVED'",
            (reservation_id,),
        )


def confirm(reservation_id, now=None):
    """The signal was delivered: the slot is consumed for the window."""
    with db.transaction() as conn:
        conn.execute(
            "UPDATE signal_publication_log "
            "SET state = 'PUBLISHED', published_at = ? "
            "WHERE id = ? AND state = 'RESERVED'",
            ((now or now_utc()).isoformat(), reservation_id),
        )
