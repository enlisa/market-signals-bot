"""
Durable Telegram outbox for 15M-ONLY signals.

Why: a signal is written to tracked_signals (its own state: PENDING_ENTRY,
ACTIVE, ...). Telling people about it is a SEPARATE step that can fail or be
interrupted. This module gives the notification its own, stored state, so a
process that stops right after registration leaves a row that says exactly
what is still owed.

Two tables (migration v7), both written in the SAME transaction as the
signal itself (signal_tracker.register_signal_ex(on_created=...)):

  m15_outbox             one row per signal.   QUEUED -> SENDING ->
                         SENT | CANCELLED | UNKNOWN
  m15_outbox_deliveries  one row per (signal, chat). PENDING -> SENDING ->
                         SENT | FAILED | BLOCKED | LATE | UNKNOWN

Delivery rules
  * Time is checked WHEN SENDING, per recipient: at least
    min_reaction_seconds must remain before the entry deadline, and the
    send must happen before the activation cutoff (the earliest moment a
    1m candle may fill the entry). Otherwise that recipient is skipped
    (LATE) and, if nobody got the message, the signal is cancelled
    (EXPIRED with reason notification_cancelled:..., no position, no loss).
  * The signal must still be PENDING_ENTRY in tracked_signals. This is
    checked inside the SAME write transaction as the claim and as every
    delivery start (the tracker needs the same write lock), so the tracker
    cannot change the signal between the check and the claim. Any other
    status (EXPIRED, CLOSED, ACTIVE, missing...) means nothing is sent.
  * A delivery is marked SENDING in the database BEFORE the Telegram call.
    A crash in between leaves SENDING, which recovery turns into UNKNOWN
    and NEVER resends: at-most-once for ambiguous cases.
  * A delivery that was never started (PENDING) may be sent by recovery,
    but only while the time rules above still hold.

What this does NOT promise
  * Not exactly-once. The Telegram Bot API gives no idempotency key: when a
    request times out, the message may or may not have been delivered. Such
    a recipient is stored as UNKNOWN and is not retried (a possible missed
    message is preferred over a possible duplicate).
  * The reaction time is measured when the bot sends, not when the person
    sees the message. Telegram delivery latency is outside the code.
  * A signal cancelled here is never cancelled once any recipient has
    received (or may have received) it.
"""

import json
import logging

import pandas as pd

import config
import db
import signal_tracker as st

logger = logging.getLogger("MarketScope.M15")

# outbox states
QUEUED = "QUEUED"
SENDING = "SENDING"
SENT = "SENT"
CANCELLED = "CANCELLED"
UNKNOWN = "UNKNOWN"
SUPPRESSED = "SUPPRESSED"   # V1 publication disabled (PUBLISH_MODE=V2_PREVIEW)

# delivery states
D_PENDING = "PENDING"
D_SENDING = "SENDING"
D_SENT = "SENT"
D_FAILED = "FAILED"        # Telegram definitely did not accept it
D_BLOCKED = "BLOCKED"      # recipient blocked the bot
D_LATE = "LATE"            # skipped: not enough time left at send time
D_UNKNOWN = "UNKNOWN"      # outcome not known (timeout / crash)

REASON_NO_TIME = "insufficient_time_at_send"
REASON_PAST_CUTOFF = "activation_cutoff_passed"
REASON_NO_RECIPIENTS = "no_recipients"
REASON_NOT_DELIVERED = "not_delivered"
REASON_SIGNAL_NOT_PENDING = "signal_not_pending"

# A SENDING row older than this is considered abandoned by a dead process.
STALE_SENDING_SECONDS = 15
# A QUEUED row younger than this is left to the process that created it.
QUEUED_GRACE_SECONDS = 10

_BAD_PAYLOAD_KEYS = ("token", "api_key", "secret", "password")


def _ts(value=None):
    stamp = pd.Timestamp(value) if value is not None else pd.Timestamp(
        st.utc_now())

    return stamp.tz_localize("UTC") if stamp.tzinfo is None \
        else stamp.tz_convert("UTC")


def _text(value=None):
    """Fixed-width UTC text, so string comparison in SQL is time order."""
    return _ts(value).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _json_default(value):
    if hasattr(value, "item"):
        return value.item()

    return str(value)


def encode_payload(prepared):
    safe = {k: v for k, v in dict(prepared).items()
            if not any(bad in str(k).lower() for bad in _BAD_PAYLOAD_KEYS)}

    return json.dumps(safe, ensure_ascii=False, default=_json_default)


def decode_payload(text):
    return json.loads(text)


# =========================================================
# ENQUEUE (inside the registration transaction)
# =========================================================

def enqueue_in_txn(conn, signal_id, market, prepared, deadline, not_after,
                   min_reaction_seconds=None, now=None):
    minimum = (config.M15_MIN_REACTION_MINUTES * 60
               if min_reaction_seconds is None else int(min_reaction_seconds))

    conn.execute(
        "INSERT INTO m15_outbox (signal_id, market, symbol, state, "
        "payload, deadline, not_after, min_reaction_seconds, queued_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (signal_id, str(market).upper(), prepared["symbol"], QUEUED,
         encode_payload(prepared), _text(deadline), _text(not_after),
         minimum, _text(now)),
    )


# =========================================================
# TIME RULES
# =========================================================

def late_reason(row, now=None):
    """None when sending is still allowed, otherwise the reason."""
    now = _ts(now)

    if (_ts(row["deadline"]) - now).total_seconds() \
            < row["min_reaction_seconds"]:
        return REASON_NO_TIME

    if now >= _ts(row["not_after"]):
        return REASON_PAST_CUTOFF

    return None


# =========================================================
# STATE HELPERS
# =========================================================

def get(signal_id, path=None):
    db.ensure_ready(path)

    with db.connection(path) as conn:
        row = conn.execute(
            "SELECT * FROM m15_outbox WHERE signal_id = ?", (signal_id,)
        ).fetchone()

    return dict(row) if row else None


def deliveries(signal_id, path=None):
    db.ensure_ready(path)

    with db.connection(path) as conn:
        rows = conn.execute(
            "SELECT * FROM m15_outbox_deliveries WHERE signal_id = ? "
            "ORDER BY id", (signal_id,)
        ).fetchall()

    return [dict(r) for r in rows]


def _signal_status(conn, signal_id):
    row = conn.execute(
        "SELECT status FROM tracked_signals WHERE id = ?", (signal_id,)
    ).fetchone()

    return row["status"] if row else None


def _cancel_in_txn(conn, signal_id, reason, now):
    """
    Cancel the notification and, if the signal is still PENDING_ENTRY, end
    it as EXPIRED (never a fill, never a loss) in the same transaction.
    """
    signal = conn.execute(
        "SELECT * FROM tracked_signals WHERE id = ?", (signal_id,)
    ).fetchone()
    status = signal["status"] if signal else None
    note = reason

    if signal is not None and status == "PENDING_ENTRY":
        st._expire_in_txn(conn, dict(signal), now,
                          f"notification_cancelled:{reason}")

    elif signal is not None:
        # Already ACTIVE/closed: it cannot be withdrawn any more.
        note = f"{reason};signal_already_{str(status).lower()}"
        logger.warning(
            "M15 signal %s could not be notified (%s) and is already %s",
            signal_id, reason, status)

    conn.execute(
        "UPDATE m15_outbox SET state = ?, reason = ?, updated_at = ? "
        "WHERE signal_id = ?", (CANCELLED, note, _text(now), signal_id))

    return note


# =========================================================
# CLAIM / DELIVER
# =========================================================

def claim(signal_id, subscribers, now=None, path=None):
    """
    QUEUED -> SENDING in one transaction (one process wins). Creates the
    delivery rows once. Returns (status, row): status is 'claimed',
    'cancelled' or 'not_queued'.
    """
    db.ensure_ready(path)
    now = _ts(now)

    with db.transaction(path) as conn:
        row = conn.execute(
            "SELECT * FROM m15_outbox WHERE signal_id = ?", (signal_id,)
        ).fetchone()

        if row is None or row["state"] != QUEUED:
            return "not_queued", dict(row) if row else None

        row = dict(row)
        reason = late_reason(row, now)

        if _signal_status(conn, signal_id) != "PENDING_ENTRY":
            reason = REASON_SIGNAL_NOT_PENDING

        if reason is None and not subscribers and not conn.execute(
                "SELECT 1 FROM m15_outbox_deliveries WHERE signal_id = ?",
                (signal_id,)).fetchone():
            reason = REASON_NO_RECIPIENTS

        if reason is not None:
            _cancel_in_txn(conn, signal_id, reason, now)
            row["state"], row["reason"] = CANCELLED, reason

            return "cancelled", row

        existing = conn.execute(
            "SELECT 1 FROM m15_outbox_deliveries WHERE signal_id = ?",
            (signal_id,)).fetchone()

        if not existing:
            for chat_id in subscribers:
                conn.execute(
                    "INSERT OR IGNORE INTO m15_outbox_deliveries "
                    "(signal_id, chat_id, state, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (signal_id, int(chat_id), D_PENDING, _text(now)))

        conn.execute(
            "UPDATE m15_outbox SET state = ?, attempts = attempts + 1, "
            "updated_at = ? WHERE signal_id = ?",
            (SENDING, _text(now), signal_id))
        row["state"] = SENDING

        return "claimed", row


def _begin_delivery(delivery_id, now, path=None):
    """
    PENDING -> SENDING, stored BEFORE the Telegram call. Refused (and the
    delivery ended as LATE) when the signal is no longer PENDING_ENTRY; the
    check and the update share one write transaction.
    """
    with db.transaction(path) as conn:
        item = conn.execute(
            "SELECT signal_id FROM m15_outbox_deliveries WHERE id = ?",
            (delivery_id,)).fetchone()

        if item is not None and _signal_status(
                conn, item["signal_id"]) != "PENDING_ENTRY":
            conn.execute(
                "UPDATE m15_outbox_deliveries SET state = ?, detail = ?, "
                "updated_at = ? WHERE id = ? AND state = ?",
                (D_LATE, REASON_SIGNAL_NOT_PENDING, _text(now),
                 delivery_id, D_PENDING))

            return False

        cursor = conn.execute(
            "UPDATE m15_outbox_deliveries SET state = ?, "
            "attempts = attempts + 1, updated_at = ? "
            "WHERE id = ? AND state = ?",
            (D_SENDING, _text(now), delivery_id, D_PENDING))

        return cursor.rowcount == 1


def _end_delivery(delivery_id, state, now, detail=None, path=None):
    with db.transaction(path) as conn:
        conn.execute(
            "UPDATE m15_outbox_deliveries SET state = ?, detail = ?, "
            "updated_at = ? WHERE id = ? AND state IN (?, ?)",
            (state, detail, _text(now), delivery_id, D_SENDING, D_PENDING))


def finalize(signal_id, now=None, path=None):
    """
    Decide the outbox state from the deliveries. Nothing is cancelled while
    any recipient may have received the message.
    """
    db.ensure_ready(path)
    now = _ts(now)

    with db.transaction(path) as conn:
        row = conn.execute(
            "SELECT * FROM m15_outbox WHERE signal_id = ?", (signal_id,)
        ).fetchone()

        if row is None or row["state"] not in (SENDING, QUEUED):
            return row["state"] if row else None

        counts = {r["state"]: r["n"] for r in conn.execute(
            "SELECT state, COUNT(*) AS n FROM m15_outbox_deliveries "
            "WHERE signal_id = ? GROUP BY state", (signal_id,))}

        if counts.get(D_PENDING) or counts.get(D_SENDING):
            return row["state"]            # still in progress

        if counts.get(D_SENT):
            conn.execute(
                "UPDATE m15_outbox SET state = ?, reason = NULL, "
                "sent_at = ?, updated_at = ? WHERE signal_id = ?",
                (SENT, _text(now), _text(now), signal_id))

            return SENT

        if counts.get(D_UNKNOWN):
            conn.execute(
                "UPDATE m15_outbox SET state = ?, reason = ?, "
                "updated_at = ? WHERE signal_id = ?",
                (UNKNOWN, "delivery_outcome_unknown", _text(now),
                 signal_id))

            return UNKNOWN

        reason = (REASON_NO_TIME if counts.get(D_LATE)
                  else REASON_NOT_DELIVERED)

        if conn.execute(
                "SELECT 1 FROM m15_outbox_deliveries WHERE signal_id = ? "
                "AND detail = ?",
                (signal_id, REASON_SIGNAL_NOT_PENDING)).fetchone():
            reason = REASON_SIGNAL_NOT_PENDING
        _cancel_in_txn(conn, signal_id, reason, now)

        return CANCELLED


async def deliver(signal_id, send_one, subscribers, render, now_fn=None,
                  pause=None, path=None):
    """
    Send one outbox row to every subscriber.

    send_one(chat_id, message, still_timely) is an async callable that
    returns one of D_SENT, D_FAILED, D_BLOCKED, D_LATE, D_UNKNOWN.
    still_timely() lets it re-check the time rules between retries.
    """
    import asyncio

    now_fn = now_fn or (lambda: pd.Timestamp(st.utc_now()))
    status, row = await asyncio.to_thread(
        claim, signal_id, subscribers, now_fn(), path)

    if status != "claimed":
        return {"status": status,
                "state": row["state"] if row else None,
                "reason": row.get("reason") if row else None}

    message = render(decode_payload(row["payload"]))
    pending = await asyncio.to_thread(deliveries, signal_id, path)

    for item in pending:
        if item["state"] != D_PENDING:
            continue

        now = now_fn()
        late = late_reason(row, now)

        if late is not None:
            await asyncio.to_thread(_end_delivery, item["id"], D_LATE,
                                    now, late, path)
            continue

        started = await asyncio.to_thread(_begin_delivery, item["id"],
                                          now, path)

        if not started:
            continue

        def still_timely(row=row):
            return late_reason(row, now_fn()) is None

        try:
            outcome = await send_one(item["chat_id"], message, still_timely)

        except Exception as exc:
            logger.warning("M15 delivery outcome unknown: %s",
                           type(exc).__name__)
            outcome = D_UNKNOWN

        if outcome not in (D_SENT, D_FAILED, D_BLOCKED, D_LATE, D_UNKNOWN):
            outcome = D_UNKNOWN

        await asyncio.to_thread(_end_delivery, item["id"], outcome,
                                now_fn(), None, path)

        if pause:
            await asyncio.sleep(pause)

    state = await asyncio.to_thread(finalize, signal_id, now_fn(), path)
    final = await asyncio.to_thread(get, signal_id, path)

    return {"status": "delivered", "state": state,
            "reason": final.get("reason") if final else None}


# =========================================================
# RECOVERY (after a crash or an abandoned send)
# =========================================================

def recover(now=None, stale_seconds=STALE_SENDING_SECONDS,
            queued_grace_seconds=QUEUED_GRACE_SECONDS, path=None):
    """
    Make the stored state consistent after an interrupted process.

      * delivery SENDING for longer than stale_seconds -> UNKNOWN (never
        resent: the Telegram call may have gone through);
      * outbox SENDING without any open delivery is finalised;
      * outbox SENDING that still has PENDING deliveries goes back to
        QUEUED so those (never started) deliveries can still be sent.

    Returns the signal ids that are QUEUED and old enough to be delivered
    by the caller (which re-checks the time rules when it sends).
    """
    db.ensure_ready(path)
    now = _ts(now)
    stale_before = _text(now - pd.Timedelta(seconds=stale_seconds))
    queued_before = _text(now - pd.Timedelta(seconds=queued_grace_seconds))

    with db.transaction(path) as conn:
        conn.execute(
            "UPDATE m15_outbox_deliveries SET state = ?, detail = ?, "
            "updated_at = ? WHERE state = ? AND updated_at <= ?",
            (D_UNKNOWN, "interrupted_while_sending", _text(now),
             D_SENDING, stale_before))

        sending = [r["signal_id"] for r in conn.execute(
            "SELECT signal_id FROM m15_outbox WHERE state = ? "
            "AND updated_at <= ?", (SENDING, stale_before))]

    for signal_id in sending:
        state = finalize(signal_id, now, path)

        if state == SENDING:
            with db.transaction(path) as conn:
                conn.execute(
                    "UPDATE m15_outbox SET state = ?, updated_at = ? "
                    "WHERE signal_id = ? AND state = ?",
                    (QUEUED, _text(now), signal_id, SENDING))

    with db.connection(path) as conn:
        return [r["signal_id"] for r in conn.execute(
            "SELECT signal_id FROM m15_outbox WHERE state = ? "
            "AND queued_at <= ? ORDER BY id", (QUEUED, queued_before))]


REASON_V1_DISABLED = "v1_publication_disabled"


def suppress(signal_id=None, now=None, path=None):
    """
    QUEUED -> SUPPRESSED: V1 does not notify. ONLY the notification row
    changes. The signal in tracked_signals is NOT touched (no expiry, no
    cancellation): it is still tracked like any paper signal, so the
    forward sample stays complete. Without a signal_id every QUEUED row is
    suppressed. Returns the number of rows changed.
    """
    db.ensure_ready(path)
    now = _ts(now)
    query = ("UPDATE m15_outbox SET state = ?, reason = ?, updated_at = ? "
             "WHERE state = ?")
    args = [SUPPRESSED, REASON_V1_DISABLED, _text(now), QUEUED]

    if signal_id is not None:
        query += " AND signal_id = ?"
        args.append(signal_id)

    with db.transaction(path) as conn:
        return conn.execute(query, args).rowcount


def counts(path=None):
    db.ensure_ready(path)

    with db.connection(path) as conn:
        rows = conn.execute(
            "SELECT state, COALESCE(reason, '') AS reason, COUNT(*) AS n "
            "FROM m15_outbox GROUP BY state, reason ORDER BY state, reason"
        ).fetchall()

    return [(r["state"], r["reason"], r["n"]) for r in rows]
