"""
V1-E1 PREVIEW publication (MarketScope TEST only, PAPER ONLY).

WHAT THE SIGNAL IS (and is not): the signal comes from the V1 generator
(strategy M15_ONLY_V1). V2, as validated so far, is NOT a signal generator:
the only pre-registered candidate (C1) is the E1 cost filter applied to V1
signals. So a preview message is "a V1 signal that passed the pre-registered
filter E1", named V1-E1 PREVIEW, and says so in its text and in the database (v2_preview.source). It is
never presented as a V2 signal. An authentic V2 generator is
a separate piece of work (docs/V2_PREVIEW_SWITCH.md, section 1).

Active only when config.PUBLISH_MODE == "V1E1_PREVIEW". Then:

  * V1 still generates, registers and tracks its paper signals (the forward
    sample for the final test is untouched) but sends NOTHING to Telegram.
  * A signal is sent to Telegram only if the V2 gate allows it:
      - Crypto, one of the validated symbols (BTC/ETH/SOL);
      - E1 cost filter: fee-only cost/risk <= 0.25 (the pre-registered C1);
      - valid geometry (stop 1R, TP 2R/3R/4R), validity <= 15 min;
      - fresh (<= 120 s old) and not expired;
      - the daily cap is not reached (V2_PREVIEW_MAX_PER_DAY, default 4);
      - the kill switch is off (V2_PREVIEW_STAND_DOWN or /v1e1preview off);
      - the full message fits in one Telegram message;
      - the validation status is not FAIL (it is INCONCLUSIVE: this is a
        PREVIEW, labelled as such, not a validated strategy).
  * Follow-ups (fill, stop, TP) go ONLY to chats that really received the
    signal: preview deliveries confirmed SENT, plus, for signals that V1
    had already delivered BEFORE the switch, the chats whose V1 delivery is
    SENT. The latter are labelled as follow-ups of a V1 signal sent before
    the switch. New V1 signals are SUPPRESSED, never SENT, so they never
    get a follow-up. This is read-only (SELECT on the V1 outbox).
  * Every decision, sent or silent, is stored with ALL its reasons in the
    v2_preview table, once per signal (a restart never decides twice).
  * The text is the V1 message, unchanged, with a label (and the source
    line) on top.
    No order, no trading, no Premium card (the card image cannot carry the
    label).

This module opens the database only through db.transaction and never
changes the forward-sample tables.
"""

import json
import logging

import pandas as pd

import config
import db
from notifications_15m import format_m15_signal
from research_v2 import telegram_v2 as v2

logger = logging.getLogger("MarketScope.V2Preview")

SOURCE = "V1:M15_ONLY_V1+E1<=0.25"
LABEL = ("🧪 <b>V1-E1 PREVIEW – PAPER ONLY</b>\n"
         "Source: V1 signal (M15_ONLY_V1) + pre-registered filter E1 "
         "(cost/risk ≤ 0.25). Not a V2 signal.")
LABEL_PLAIN = "V1-E1 PREVIEW – PAPER ONLY"
MAX_MESSAGE_LENGTH = 4096
PREVIEW_MARKET = "CRYPTO"
SEND = "SEND"
SILENT = "SILENT"
DUPLICATE = "DUPLICATE"

D_PENDING = "PENDING"
D_SENDING = "SENDING"
D_SENT = "SENT"
D_FAILED = "FAILED"
D_BLOCKED = "BLOCKED"
D_UNKNOWN = "UNKNOWN"


def active():
    return config.PUBLISH_MODE == "V1E1_PREVIEW"


def policy(stand_down=False):
    return v2.Policy(
        validation_status="INCONCLUSIVE",
        max_signal_age_seconds=120,
        max_per_day=max(0, int(config.V2_PREVIEW_MAX_PER_DAY)),
        stand_down=bool(stand_down),
        preview=True,
    )


def _utc(value):
    stamp = pd.Timestamp(value)

    return stamp.tz_localize("UTC") if stamp.tzinfo is None \
        else stamp.tz_convert("UTC")


def v2_signal(prepared):
    """V2Signal from a registered V1 payload (fee-only cost/risk, as E1)."""
    entry = float(prepared["entry"])
    risk = float(prepared["risk_distance"])

    return v2.V2Signal(
        symbol=str(prepared["symbol"]).upper(),
        direction=str(prepared["direction"]).upper(),
        entry=entry,
        stop_loss=float(prepared["stop_loss"]),
        tp1=float(prepared["tp1"]),
        tp2=float(prepared["tp2"]),
        tp3=float(prepared["tp3"]),
        created_utc=_utc(prepared["time"]).isoformat(),
        valid_until_utc=_utc(prepared["valid_until"]).isoformat(),
        fee_cost_to_risk=(2.0 * float(config.CRYPTO_FEE_RATE) * entry / risk
                          if risk > 0 else None),
    )


def preview_text(prepared, market):
    return LABEL + "\n" + str(format_m15_signal(prepared, market))


# ---------------------------------------------------------------------
# kill switch
# ---------------------------------------------------------------------

def stand_down_active(path=None):
    """Environment switch OR the stored one. Unreadable state = ON."""
    if config.V2_PREVIEW_STAND_DOWN:
        return True

    try:
        db.ensure_ready(path)

        with db.connection(path) as conn:
            row = conn.execute(
                "SELECT value FROM v2_preview_control "
                "WHERE key = 'stand_down'").fetchone()

        return bool(row and row["value"] == "1")

    except Exception:
        logger.exception("V2 preview stand-down state unreadable: ON")

        return True


def set_stand_down(on, now=None, path=None):
    db.ensure_ready(path)
    stamp = _utc(now if now is not None else pd.Timestamp.now(tz="UTC"))

    with db.transaction(path) as conn:
        conn.execute(
            "INSERT INTO v2_preview_control (key, value, updated_at) "
            "VALUES ('stand_down', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            ("1" if on else "0", stamp.isoformat()))

    return bool(on)


# ---------------------------------------------------------------------
# decision (once per signal) and deliveries (at most once per chat)
# ---------------------------------------------------------------------

def decide(signal_id, prepared, market, now=None, path=None):
    """
    Decide and STORE in one transaction. Returns a dict:
    decision SEND | SILENT | DUPLICATE, reasons (list), text (only SEND).
    """
    db.ensure_ready(path)
    now = _utc(now if now is not None else pd.Timestamp.now(tz="UTC"))
    day = now.strftime("%Y-%m-%d")
    stand_down = stand_down_active(path)
    reasons = []
    text = None
    signal = None

    try:
        symbol = str(prepared.get("symbol", "")).upper()

        if str(market).upper() != PREVIEW_MARKET:
            reasons.append("market %s is not covered by V2 preview"
                           % str(market).upper())

        if symbol not in config.CRYPTO_SYMBOLS:
            reasons.append("symbol %s is not a validated V2 symbol" % symbol)

        signal = v2_signal(prepared)

    except Exception as exc:
        symbol = str(prepared.get("symbol", "?")).upper()
        reasons.append("signal unreadable (%s)" % type(exc).__name__)

    with db.transaction(path) as conn:
        existing = conn.execute(
            "SELECT decision FROM v2_preview WHERE signal_id = ?",
            (signal_id,)).fetchone()

        if existing is not None:
            return {"decision": DUPLICATE, "reasons": [],
                    "stored": existing["decision"], "text": None}

        if signal is not None:
            today = conn.execute(
                "SELECT COUNT(*) AS n FROM v2_preview "
                "WHERE day = ? AND decision = ?", (day, SEND)).fetchone()["n"]
            verdict = v2.gate(signal, now, int(today), policy(stand_down))
            reasons += list(verdict.reasons)

            if not reasons:
                text = preview_text(prepared, market)

                if len(text) > MAX_MESSAGE_LENGTH:
                    reasons.append("message exceeds the Telegram limit")
                    text = None

        decision = SILENT if reasons else SEND
        conn.execute(
            "INSERT INTO v2_preview (signal_id, symbol, day, decision, "
            "reasons, decided_at, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (signal_id, symbol, day, decision, json.dumps(reasons),
             now.isoformat(), SOURCE))

    return {"decision": decision, "reasons": reasons, "text": text}


def sent_chats(signal_id, path=None):
    """
    Chats whose delivery of this preview is CONFIRMED as SENT (Telegram
    accepted it). PENDING, SENDING, UNKNOWN, FAILED and BLOCKED do not
    count: a follow-up must never reach a chat that did not get the signal.
    """
    try:
        db.ensure_ready(path)

        with db.connection(path) as conn:
            return [r["chat_id"] for r in conn.execute(
                "SELECT d.chat_id FROM v2_preview_deliveries d "
                "JOIN v2_preview p ON p.signal_id = d.signal_id "
                "WHERE d.signal_id = ? AND d.state = ? AND p.decision = ? "
                "ORDER BY d.id", (signal_id, D_SENT, SEND))]

    except Exception:
        logger.exception("V2 preview sent chats unreadable: none")

        return []


def was_sent(signal_id, path=None):
    """True only when at least one delivery is confirmed SENT."""
    return bool(sent_chats(signal_id, path))


LEGACY_LABEL = "🧪 <b>V1-E1 PREVIEW – PAPER ONLY</b>" + (
    "\nFollow-up of a V1 signal that was sent before the switch to "
    "V1-E1 PREVIEW. Not a V1-E1 preview signal.")


def legacy_sent_chats(signal_id, path=None):
    """
    Chats whose ORIGINAL V1 delivery of this signal is confirmed SENT
    (m15_outbox_deliveries). Read-only. A suppressed or never-sent V1
    signal has no SENT delivery, so it has no chats here. PENDING, SENDING,
    UNKNOWN, FAILED and BLOCKED do not count.
    """
    try:
        db.ensure_ready(path)

        with db.connection(path) as conn:
            return [r["chat_id"] for r in conn.execute(
                "SELECT d.chat_id FROM m15_outbox_deliveries d "
                "JOIN m15_outbox o ON o.signal_id = d.signal_id "
                "WHERE d.signal_id = ? AND d.state = 'SENT' "
                "AND o.state != 'SUPPRESSED' ORDER BY d.id",
                (signal_id,))]

    except Exception:
        logger.exception("V1 sent chats unreadable: none")

        return []


def legacy_event_text(event, formatted):
    """Follow-up of a V1 signal delivered before the switch, labelled."""
    return LEGACY_LABEL + "\n" + str(formatted)


def followup_targets(signal_id, path=None):
    """
    {chat_id: kind} with kind "preview" or "legacy". A chat that has both
    (should not happen) is treated as "preview".
    """
    targets = {c: "legacy" for c in legacy_sent_chats(signal_id, path)}
    targets.update({c: "preview" for c in sent_chats(signal_id, path)})

    return targets


def claim_deliveries(signal_id, chat_ids, now=None, path=None):
    """PENDING rows once per (signal, chat); returns the chats to send to."""
    db.ensure_ready(path)
    stamp = _utc(now if now is not None else pd.Timestamp.now(tz="UTC"))

    with db.transaction(path) as conn:
        for chat_id in chat_ids:
            conn.execute(
                "INSERT OR IGNORE INTO v2_preview_deliveries "
                "(signal_id, chat_id, state, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (signal_id, int(chat_id), D_PENDING, stamp.isoformat()))

        return [r["chat_id"] for r in conn.execute(
            "SELECT chat_id FROM v2_preview_deliveries "
            "WHERE signal_id = ? AND state = ? ORDER BY id",
            (signal_id, D_PENDING))]


def begin_delivery(signal_id, chat_id, path=None):
    """PENDING -> SENDING BEFORE the Telegram call; False = not ours."""
    with db.transaction(path) as conn:
        return conn.execute(
            "UPDATE v2_preview_deliveries SET state = ?, updated_at = ? "
            "WHERE signal_id = ? AND chat_id = ? AND state = ?",
            (D_SENDING, pd.Timestamp.now(tz="UTC").isoformat(), signal_id,
             int(chat_id), D_PENDING)).rowcount == 1


def end_delivery(signal_id, chat_id, state, path=None):
    with db.transaction(path) as conn:
        conn.execute(
            "UPDATE v2_preview_deliveries SET state = ?, updated_at = ? "
            "WHERE signal_id = ? AND chat_id = ? AND state = ?",
            (state, pd.Timestamp.now(tz="UTC").isoformat(), signal_id,
             int(chat_id), D_SENDING))


def event_text(event, formatted):
    """A V1 follow-up (fill, stop, TP...) of a PREVIEWED signal, labelled."""
    return LABEL + "\n" + str(formatted)


def summary(path=None):
    """Counts only (no outcome of any signal)."""
    db.ensure_ready(path)

    with db.connection(path) as conn:
        rows = conn.execute(
            "SELECT decision, COUNT(*) AS n FROM v2_preview "
            "GROUP BY decision").fetchall()

    return {r["decision"]: r["n"] for r in rows}
