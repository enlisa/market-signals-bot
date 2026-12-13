"""
Durable, atomic decisions of the M15_ONLY strategy (table m15_decisions,
migration v6).

One row per (strategy, market, symbol, candle_open). The row is written
BEFORE anything is published, in its own committed transaction, with
INSERT OR IGNORE against a UNIQUE key. Consequences:

  * restart: a candle that was cancelled, rejected, or already qualified is
    never evaluated or published again (the memory set in
    signal_engine_15m is only a cache in front of this table);
  * two processes: exactly one of them wins the claim and may publish;
  * fail-closed: if the process dies after the QUALIFIED claim and before
    the signal is registered, that candle is NOT published later (a lost
    signal is preferred over a late or duplicated one);
  * every cancellation keeps its reason and details for later analysis.

Nothing here reads or changes any other table.

Data-request budget: every request for the newest candle is COUNTED in the
`attempts` column BEFORE it is made (begin_attempt, one transaction), so a
restart, a crash in the middle of a request or a second process can never
exceed the limit for a candle. When the budget is used up the candle is
closed as DATA_UNAVAILABLE and no further request is made for it.

Fail-closed ownership: a QUALIFIED row can only be published by the process
that created it (OWNED). A QUALIFIED row found after a restart is never
picked up again: there is no auto-recovery that could publish an old
signal.

Decision values: RETRYING (candle still being fetched), QUALIFIED,
PUBLISHED, CANCELLED, REJECTED, INSUFFICIENT_DATA, DATA_UNAVAILABLE.
"""

import json
import logging
from datetime import datetime, timezone

import db

logger = logging.getLogger("MarketScope.M15")

RETRYING = "RETRYING"
QUALIFIED = "QUALIFIED"
PUBLISHED = "PUBLISHED"
CANCELLED = "CANCELLED"
REJECTED = "REJECTED"
INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
DATA_UNAVAILABLE = "DATA_UNAVAILABLE"

MAX_DETAIL_CHARS = 2000

# Keys (strategy, market, symbol, candle_open) whose QUALIFIED row was
# created by THIS process and may therefore be published by it.
OWNED = set()


def _key(strategy, market, symbol, candle_open):
    return (strategy, str(market).upper(), symbol, str(candle_open))


def owns(strategy, market, symbol, candle_open):
    return _key(strategy, market, symbol, candle_open) in OWNED


def reset_memory():
    OWNED.clear()


def _stamp(now=None):
    if now is None:
        return datetime.now(timezone.utc).isoformat()

    return now.isoformat() if hasattr(now, "isoformat") else str(now)


def _detail(detail):
    if not detail:
        return None

    try:
        text = json.dumps(detail, default=str, sort_keys=True)

    except (TypeError, ValueError):
        text = json.dumps({"detail": str(detail)})

    return text[:MAX_DETAIL_CHARS]


def get(strategy, market, symbol, candle_open, path=None):
    db.ensure_ready(path)

    with db.transaction(path, immediate=False) as conn:
        row = conn.execute(
            "SELECT * FROM m15_decisions WHERE strategy = ? AND market = ? "
            "AND symbol = ? AND candle_open = ?",
            (strategy, str(market).upper(), symbol, str(candle_open)),
        ).fetchone()

    return dict(row) if row is not None else None


def claim(strategy, market, symbol, candle_open, decision, reason,
          detail=None, now=None, path=None):
    """
    Atomically record the decision for this candle. True only for the ONE
    caller that created (or took over from RETRYING) the row; False when a
    decision already exists.
    """
    db.ensure_ready(path)
    market = str(market).upper()
    candle_open = str(candle_open)

    with db.transaction(path) as conn:
        cursor = conn.execute(
            "UPDATE m15_decisions SET decision = ?, reason = ?, "
            "detail = ?, decided_at = ?, updated_at = ? WHERE strategy = ? "
            "AND market = ? AND symbol = ? AND candle_open = ? "
            "AND decision = ?",
            (decision, reason, _detail(detail), _stamp(now), _stamp(now),
             strategy,
             market, symbol, candle_open, RETRYING),
        )
        created = cursor.rowcount == 1

        if not created:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO m15_decisions "
                "(strategy, market, symbol, candle_open, decision, reason, "
                "detail, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (strategy, market, symbol, candle_open, decision, reason,
                 _detail(detail), _stamp(now)),
            )
            created = cursor.rowcount == 1

    if created and decision == QUALIFIED:
        OWNED.add(_key(strategy, market, symbol, candle_open))

    return created


def begin_attempt(strategy, market, symbol, candle_open, max_attempts,
                  now=None, path=None):
    """
    Count ONE data request for this candle before it is made. Returns
    (allowed, attempts_used, state). Not allowed when the candle already has
    a final decision or the budget is used up (then it is closed as
    DATA_UNAVAILABLE).
    """
    db.ensure_ready(path)
    market = str(market).upper()
    candle_open = str(candle_open)

    with db.transaction(path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO m15_decisions "
            "(strategy, market, symbol, candle_open, decision, reason, "
            "attempts, decided_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
            (strategy, market, symbol, candle_open, RETRYING, "fetching",
             _stamp(now)),
        )
        row = conn.execute(
            "SELECT decision, attempts FROM m15_decisions WHERE strategy = ? "
            "AND market = ? AND symbol = ? AND candle_open = ?",
            (strategy, market, symbol, candle_open),
        ).fetchone()

        if row["decision"] != RETRYING:
            return False, row["attempts"], row["decision"]

        if row["attempts"] >= max_attempts:
            conn.execute(
                "UPDATE m15_decisions SET decision = ?, reason = ?, "
                "updated_at = ? WHERE strategy = ? AND market = ? "
                "AND symbol = ? AND candle_open = ? AND decision = ?",
                (DATA_UNAVAILABLE, "retry_budget_exhausted", _stamp(now),
                 strategy, market, symbol, candle_open, RETRYING),
            )
            return False, row["attempts"], DATA_UNAVAILABLE

        conn.execute(
            "UPDATE m15_decisions SET attempts = attempts + 1, "
            "updated_at = ? WHERE strategy = ? AND market = ? "
            "AND symbol = ? AND candle_open = ?",
            (_stamp(now), strategy, market, symbol, candle_open),
        )

        return True, row["attempts"] + 1, RETRYING


def end_attempt_failed(strategy, market, symbol, candle_open, reason,
                       max_attempts, detail=None, now=None, path=None):
    """
    A counted request produced no usable newest candle. Records why and, if
    the budget is used up, closes the candle. Returns the resulting state.
    """
    db.ensure_ready(path)
    market = str(market).upper()
    candle_open = str(candle_open)

    with db.transaction(path) as conn:
        conn.execute(
            "UPDATE m15_decisions SET reason = ?, detail = ?, "
            "updated_at = ? WHERE strategy = ? AND market = ? AND symbol = ? "
            "AND candle_open = ? AND decision = ?",
            (reason, _detail(detail), _stamp(now), strategy, market, symbol,
             candle_open, RETRYING),
        )
        conn.execute(
            "UPDATE m15_decisions SET decision = ?, updated_at = ? "
            "WHERE strategy = ? AND market = ? AND symbol = ? "
            "AND candle_open = ? AND decision = ? AND attempts >= ?",
            (DATA_UNAVAILABLE, _stamp(now), strategy, market, symbol,
             candle_open, RETRYING, max_attempts),
        )
        row = conn.execute(
            "SELECT decision FROM m15_decisions WHERE strategy = ? "
            "AND market = ? AND symbol = ? AND candle_open = ?",
            (strategy, market, symbol, candle_open),
        ).fetchone()

    return row["decision"] if row else None


def finish_in_txn(conn, strategy, market, symbol, candle_open, decision,
                  reason, detail=None, signal_id=None, now=None):
    """finish() inside a transaction the caller already holds."""
    cursor = conn.execute(
        "UPDATE m15_decisions SET decision = ?, reason = ?, "
        "detail = COALESCE(?, detail), signal_id = ?, updated_at = ? "
        "WHERE strategy = ? AND market = ? AND symbol = ? "
        "AND candle_open = ? AND decision = ?",
        (decision, reason, _detail(detail), signal_id, _stamp(now),
         strategy, str(market).upper(), symbol, str(candle_open),
         QUALIFIED),
    )

    return cursor.rowcount == 1


def finish(strategy, market, symbol, candle_open, decision, reason,
           detail=None, signal_id=None, now=None, path=None):
    """
    Move a QUALIFIED row to its final state (PUBLISHED or CANCELLED).
    Only a QUALIFIED row can be finished, so a final state is never
    overwritten. Returns True when a row was updated.
    """
    db.ensure_ready(path)

    with db.transaction(path) as conn:
        updated = finish_in_txn(conn, strategy, market, symbol,
                                candle_open, decision, reason, detail,
                                signal_id, now)

    OWNED.discard(_key(strategy, market, symbol, candle_open))

    return updated


def counts(path=None):
    db.ensure_ready(path)

    with db.transaction(path, immediate=False) as conn:
        rows = conn.execute(
            "SELECT decision, reason, COUNT(*) AS n FROM m15_decisions "
            "GROUP BY decision, reason ORDER BY decision, reason"
        ).fetchall()

    return [(r["decision"], r["reason"], r["n"]) for r in rows]
