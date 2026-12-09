"""
Paper-signal registration, monitoring and performance statistics.

PAPER TRADING ONLY. Nothing in this module places orders.

Key behaviour
  * All database access goes through db.py. Every read-modify-write runs
    in a single BEGIN IMMEDIATE transaction, so scheduled jobs and manual
    commands cannot interleave check-then-insert logic.
  * Duplicate identification: the key is built from market, symbol,
    direction and the OPEN TIME OF THE CLOSED CANDLE the signal is based
    on (not the wall-clock time of the scan).
  * One open signal per market+symbol, plus a cooldown after the previous
    signal for that symbol closed.
  * Realized R uses a scale-out model: one third of the position at each
    of TP1, TP2 and TP3; the stop is not moved. A stop after TP1/TP2 is
    therefore NOT a full -1R loss.
"""

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from math import sqrt

import config
import db

logger = logging.getLogger(__name__)

# Kept for backwards compatibility (main.py logs it). The tracker itself
# resolves the path at call time through db.get_db_path().
DB_PATH = db.get_db_path()

ENTRY_VALIDITY_MINUTES = config.ENTRY_VALIDITY_MINUTES

OPEN_STATUSES = ("PENDING_ENTRY", "ACTIVE")
TERMINAL_EVENTS = ("STOP_LOSS", "TP3", "EXPIRED", "TIMEOUT")


class SignalRejected(Exception):
    """A new signal was refused by a lifecycle rule (not an error)."""

    def __init__(self, reason, detail=""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


# =========================================================
# TIME HELPERS
# =========================================================

def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    if value is None:
        return utc_now()

    if isinstance(value, datetime):
        result = value
    else:
        result = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)

    return result.astimezone(timezone.utc)


def time_string(value=None):
    return parse_time(value).isoformat()


def _try_parse(value):
    try:
        return parse_time(value)
    except (TypeError, ValueError):
        return None


# =========================================================
# INITIALISATION (compat wrappers around db.py)
# =========================================================

def get_connection():
    """Compatibility helper. Prefer db.transaction()/db.connection()."""
    db.ensure_ready()
    return db.connect()


def initialize_tracker():
    db.ensure_ready()
    logger.info("Signal tracker initialized")


# =========================================================
# VALIDATION AND KEYS
# =========================================================

def validate_signal(signal):
    required = [
        "symbol", "direction", "entry",
        "stop_loss", "tp1", "tp2", "tp3",
    ]

    missing = [
        field for field in required
        if signal.get(field) is None
    ]

    if missing:
        raise ValueError(
            "Missing signal fields: " + ", ".join(missing)
        )

    direction = str(signal["direction"]).upper()

    if direction not in ("LONG", "SHORT"):
        raise ValueError("Direction must be LONG or SHORT")

    values = {}

    for field in ("entry", "stop_loss", "tp1", "tp2", "tp3"):
        values[field] = float(signal[field])

        if values[field] <= 0:
            raise ValueError(f"{field} must be greater than zero")

    entry = values["entry"]
    stop = values["stop_loss"]
    tp1 = values["tp1"]
    tp2 = values["tp2"]
    tp3 = values["tp3"]

    if direction == "LONG":
        valid = stop < entry < tp1 < tp2 < tp3
    else:
        valid = stop > entry > tp1 > tp2 > tp3

    if not valid:
        raise ValueError(f"Invalid price levels for {direction}")

    return direction, values


def _floor_to_minutes(moment, minutes):
    moment = parse_time(moment)
    floored = moment.replace(second=0, microsecond=0)
    return floored - timedelta(minutes=floored.minute % minutes)


def make_signal_key(signal, market):
    """
    Stable duplicate identity: the same setup on the same closed candle
    always yields the same key, no matter when or how often it is scanned.
    """
    if signal.get("signal_key"):
        return str(signal["signal_key"])

    candle = (
        signal.get("signal_candle_time")
        or signal.get("entry_candle_open_time")
    )

    if candle:
        anchor = time_string(candle)
    else:
        # Fallback for callers without a candle time: 5-minute bucket.
        anchor = _floor_to_minutes(
            signal.get("time") or signal.get("signal_time"), 5
        ).isoformat()

    return "|".join([
        str(market).upper(),
        str(signal.get("symbol", "")).upper(),
        str(signal.get("direction", "")).upper(),
        anchor,
    ])


# =========================================================
# R-MULTIPLE MATHS
# =========================================================

def _risk_of(signal):
    risk = signal.get("risk_distance")

    if risk is None or float(risk) <= 0:
        risk = abs(
            float(signal["entry"]) - float(signal["stop_loss"])
        )

    risk = float(risk)

    return risk if risk > 0 else None


def calculate_r(signal, exit_price):
    """R multiple of the whole position exiting at exit_price."""
    risk = _risk_of(signal)

    if risk is None:
        return None

    entry = float(signal["entry"])
    exit_price = float(exit_price)

    if signal["direction"] == "LONG":
        return (exit_price - entry) / risk

    return (entry - exit_price) / risk


def scaled_r(signal):
    """
    Realized R under the scale-out model (equal thirds at TP1/TP2/TP3,
    stop not moved). Works from the stored hit flags and result, so it is
    also valid for historical rows. Returns None while the signal is not
    finished or cannot be priced.

      TP3 close                  : (2 + 3 + 4) / 3 =  3.00 R
      TP1 then stop              :  2/3 - 2/3     =  0.00 R
      TP1 + TP2 then stop        : (2 + 3)/3 - 1/3 = +1.33 R
      stop before any target     :                   -1.00 R
    """
    result = signal.get("result")

    if result not in ("TP3", "SL", "TIMEOUT"):
        return None

    flags = [
        bool(signal.get("tp1_hit")),
        bool(signal.get("tp2_hit")),
        bool(signal.get("tp3_hit")),
    ]

    if result == "TP3":
        flags = [True, True, True]

    # A later target implies the earlier ones were reached.
    for index in (2, 1):
        if flags[index]:
            flags[index - 1] = True

    legs = config.TP_LEG_COUNT
    total = 0.0
    hit = 0

    for flag, multiple in zip(flags, config.TP_MULTIPLES):
        if flag:
            total += multiple / legs
            hit += 1

    remaining = (legs - hit) / legs

    if remaining > 0:
        if result == "SL":
            total -= remaining

        else:
            exit_price = signal.get("exit_price")

            if exit_price is None:
                return None

            marked = calculate_r(signal, exit_price)

            if marked is None:
                return None

            total += remaining * marked

    return total


def fee_cost_r(signal, fee_rate=None):
    """Estimated round-trip fee cost in R (assumption, see config)."""
    fee_rate = config.CRYPTO_FEE_RATE if fee_rate is None else fee_rate
    risk = _risk_of(signal)

    if risk is None:
        return None

    return (2.0 * fee_rate * float(signal["entry"])) / risk


def wilson_interval(successes, total, z=1.96):
    """95% Wilson score interval, in percent. None if total is 0."""
    if total <= 0:
        return None

    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = (
        z * sqrt(p * (1 - p) / total + z * z / (4 * total * total))
        / denominator
    )

    return (
        round(max(0.0, centre - margin) * 100, 2),
        round(min(1.0, centre + margin) * 100, 2),
    )


# =========================================================
# EVENTS
# =========================================================

def insert_event(
    conn,
    signal_id,
    event_type,
    event_time,
    price=None,
    details=None,
):
    if isinstance(details, (dict, list)):
        details = json.dumps(details, ensure_ascii=False)

    info = {
        row[1]: row
        for row in conn.execute("PRAGMA table_info(signal_events)")
    }
    columns = ["signal_id", "event_type", "event_time", "price", "details"]
    values = [signal_id, event_type, time_string(event_time), price, details]

    # Databases created by an older version also have `event_price`.
    # Keep it in step with `price` so older readers see the same data.
    if "event_price" in info:
        legacy_price = price

        # row = (cid, name, type, notnull, dflt_value, pk)
        if legacy_price is None and info["event_price"][3] \
                and info["event_price"][4] is None:
            # NOT NULL without default: the event has no price (rare, e.g.
            # a timeout without a quote). 0.0 only satisfies the constraint.
            legacy_price = 0.0

        columns.append("event_price")
        values.append(legacy_price)

    cursor = conn.execute(
        f"INSERT OR IGNORE INTO signal_events ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(columns))})",
        values,
    )

    return cursor.rowcount > 0


def event_result(event_type, signal):
    return {
        "type": event_type,
        "signal": dict(signal),
    }


# =========================================================
# REGISTRATION RULES
# =========================================================

def _open_signal_id(conn, market, symbol):
    row = conn.execute(
        "SELECT id FROM tracked_signals "
        "WHERE market = ? AND symbol = ? "
        "AND status IN ('PENDING_ENTRY', 'ACTIVE') LIMIT 1",
        (market, symbol),
    ).fetchone()

    return row["id"] if row else None


def _cooldown_remaining(conn, market, symbol, now):
    """Minutes left in the post-close cooldown (0 if none)."""
    minutes = config.COOLDOWN_MINUTES.get(market, 0)

    if minutes <= 0:
        return 0.0

    rows = conn.execute(
        "SELECT exit_time FROM tracked_signals "
        "WHERE market = ? AND symbol = ? "
        "AND status IN ('CLOSED', 'EXPIRED') "
        "AND exit_time IS NOT NULL "
        "ORDER BY id DESC LIMIT 5",
        (market, symbol),
    ).fetchall()

    latest = None

    for row in rows:
        exit_time = _try_parse(row["exit_time"])

        if exit_time and (latest is None or exit_time > latest):
            latest = exit_time

    if latest is None:
        return 0.0

    remaining = (
        latest + timedelta(minutes=minutes) - now
    ).total_seconds() / 60.0

    return max(0.0, remaining)


def can_register(signal, market):
    """
    Cheap read-only pre-check used before fetching a quote. The
    authoritative check runs again inside register_signal_ex.
    Returns (ok, reason).
    """
    db.ensure_ready()

    market = str(market).upper()
    symbol = str(signal.get("symbol", "")).upper()
    key = make_signal_key(signal, market)

    with db.connection() as conn:
        if conn.execute(
            "SELECT 1 FROM tracked_signals WHERE signal_key = ?",
            (key,),
        ).fetchone():
            return False, "duplicate_key"

        if _open_signal_id(conn, market, symbol):
            return False, "open_signal_exists"

        if _cooldown_remaining(conn, market, symbol, utc_now()) > 0:
            return False, "cooldown"

    return True, ""


# =========================================================
# REGISTRATION
# =========================================================

def register_signal_ex(
    signal,
    market,
    execution_price=None,
    bid=None,
    ask=None,
    spread=None,
    slippage=None,
    entry_time=None,
    entry_mode=None,
    enforce_rules=True,
):
    """
    Register a paper signal atomically. Returns (signal_id, created).
    Raises SignalRejected when an open signal exists or the cooldown is
    active. An identical key returns the existing id with created=False.
    """
    db.ensure_ready()

    market = str(market).upper()

    if market not in ("CRYPTO", "FOREX"):
        raise ValueError("Invalid market")

    direction, values = validate_signal(signal)

    signal_time = parse_time(
        signal.get("time") or signal.get("signal_time")
    )

    validity = ENTRY_VALIDITY_MINUTES.get(market, 15)
    expires_at = signal_time + timedelta(minutes=validity)

    reference_entry = values["entry"]
    risk_distance = abs(reference_entry - values["stop_loss"])

    if risk_distance <= 0:
        raise ValueError("Invalid risk distance")

    quality_score = signal.get("quality_score")

    if quality_score is not None:
        quality_score = float(quality_score)

        if not 0 <= quality_score <= 100:
            raise ValueError("Invalid quality score")

    breakdown = signal.get("score_breakdown")

    if breakdown is not None and not isinstance(breakdown, str):
        breakdown = json.dumps(breakdown, ensure_ascii=False)

    bid = float(bid) if bid is not None else None
    ask = float(ask) if ask is not None else None

    if bid is not None and ask is not None and ask < bid:
        raise ValueError("Ask cannot be lower than bid")

    if spread is None and bid is not None and ask is not None:
        spread = ask - bid

    spread = float(spread) if spread is not None else None
    slippage = float(slippage) if slippage is not None else None

    cost_to_risk = signal.get("cost_to_risk")
    cost_to_risk = (
        float(cost_to_risk) if cost_to_risk is not None else None
    )

    tp1_r, tp2_r, tp3_r = config.TP_MULTIPLES

    # MARKET: crypto simulated bid/ask entry.
    # PAPER_REFERENCE: forex last closed 1m candle close.
    # LEGACY: pending-entry behaviour kept for old callers.
    if execution_price is not None:
        actual_entry = float(execution_price)
        mode = entry_mode or "MARKET"

        if actual_entry <= 0:
            raise ValueError("Invalid execution price")

        if mode not in ("MARKET", "PAPER_REFERENCE"):
            raise ValueError("Invalid entry mode")

        if direction == "LONG":
            stop = actual_entry - risk_distance
            tp1 = actual_entry + tp1_r * risk_distance
            tp2 = actual_entry + tp2_r * risk_distance
            tp3 = actual_entry + tp3_r * risk_distance
        else:
            stop = actual_entry + risk_distance
            tp1 = actual_entry - tp1_r * risk_distance
            tp2 = actual_entry - tp2_r * risk_distance
            tp3 = actual_entry - tp3_r * risk_distance

        status = "ACTIVE"
        actual_entry_time = time_string(entry_time)

        # For reference-price entries, store the signal candle's open
        # timestamp so that candle is never processed as post-entry.
        if mode == "PAPER_REFERENCE":
            last_candle_time = time_string(
                signal.get("entry_candle_open_time")
                or signal_time
            )
        else:
            last_candle_time = None

    else:
        actual_entry = reference_entry
        stop = values["stop_loss"]
        tp1 = values["tp1"]
        tp2 = values["tp2"]
        tp3 = values["tp3"]

        status = "PENDING_ENTRY"
        mode = "LEGACY"
        actual_entry_time = None
        last_candle_time = None

    key = make_signal_key(signal, market)
    symbol = str(signal["symbol"]).upper()

    candle_time = (
        signal.get("signal_candle_time")
        or signal.get("entry_candle_open_time")
    )
    candle_time = time_string(candle_time) if candle_time else None

    try:
        with db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM tracked_signals WHERE signal_key = ?",
                (key,),
            ).fetchone()

            if existing:
                return existing["id"], False

            if enforce_rules:
                open_id = _open_signal_id(conn, market, symbol)

                if open_id:
                    raise SignalRejected(
                        "open_signal_exists",
                        f"{symbol} already has open signal {open_id}",
                    )

                remaining = _cooldown_remaining(
                    conn, market, symbol, utc_now()
                )

                if remaining > 0:
                    raise SignalRejected(
                        "cooldown",
                        f"{symbol} cooldown, {remaining:.0f} min left",
                    )

            cursor = conn.execute("""
                INSERT INTO tracked_signals (
                    signal_key, symbol, market, direction,
                    entry, stop_loss, tp1, tp2, tp3,
                    signal_time, expires_at, entry_time,
                    status, created_at, quality_score,
                    score_breakdown, entry_mode,
                    entry_reference_price, entry_bid, entry_ask,
                    spread, slippage, risk_distance,
                    last_candle_time, schema_version,
                    signal_candle_time, cost_to_risk
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, ?, ?
                )
            """, (
                key,
                symbol,
                market,
                direction,
                actual_entry,
                stop,
                tp1,
                tp2,
                tp3,
                time_string(signal_time),
                time_string(expires_at),
                actual_entry_time,
                status,
                time_string(),
                quality_score,
                breakdown,
                mode,
                reference_entry,
                bid,
                ask,
                spread,
                slippage,
                risk_distance,
                last_candle_time,
                candle_time,
                cost_to_risk,
            ))

            signal_id = cursor.lastrowid

            if execution_price is not None:
                insert_event(
                    conn,
                    signal_id,
                    "ENTRY",
                    actual_entry_time,
                    actual_entry,
                    {
                        "entry_mode": mode,
                        "reference_price": reference_entry,
                        "bid": bid,
                        "ask": ask,
                        "spread": spread,
                        "slippage": slippage,
                        "note": (
                            "Simulated reference entry; spread and "
                            "slippage not included."
                            if mode == "PAPER_REFERENCE"
                            else "Simulated market-side entry."
                        ),
                    },
                )

            return signal_id, True

    except sqlite3.IntegrityError:
        # Lost a race against the database-level uniqueness guards.
        with db.connection() as conn:
            existing = conn.execute(
                "SELECT id FROM tracked_signals WHERE signal_key = ?",
                (key,),
            ).fetchone()

            if existing:
                return existing["id"], False

        raise SignalRejected(
            "open_signal_exists",
            f"{symbol} already has an open signal",
        ) from None


def register_signal(*args, **kwargs):
    """Backwards-compatible wrapper: returns only the signal id."""
    return register_signal_ex(*args, **kwargs)[0]


# =========================================================
# READS
# =========================================================

def get_open_signals(market=None):
    db.ensure_ready()

    query = """
        SELECT *
        FROM tracked_signals
        WHERE status IN ('PENDING_ENTRY', 'ACTIVE')
    """

    params = []

    if market:
        query += " AND market = ?"
        params.append(str(market).upper())

    query += " ORDER BY signal_time ASC"

    with db.connection() as conn:
        rows = conn.execute(query, params).fetchall()

    return [dict(row) for row in rows]


# =========================================================
# MONITORING
# =========================================================

def update_signal(
    signal_id,
    high=None,
    low=None,
    candle_time=None,
    event_type=None,
    price=None,
    details=None,
    **kwargs,
):
    """
    Apply one closed candle to one signal, atomically. Conservative rule:
    if stop and a target are touched in the same candle, the stop wins.
    """
    db.ensure_ready()

    events = []

    if candle_time is None:
        candle_time = utc_now()

    candle_time = parse_time(candle_time)

    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM tracked_signals WHERE id = ?",
            (signal_id,),
        ).fetchone()

        if row is None:
            return events

        signal = dict(row)
        status = signal["status"]

        if status in ("CLOSED", "EXPIRED"):
            return events

        previous_time = signal.get("last_candle_time")

        if previous_time and candle_time <= parse_time(previous_time):
            return events

        if status == "PENDING_ENTRY":
            expires_at = signal.get("expires_at")

            if expires_at and candle_time > parse_time(expires_at):
                inserted = insert_event(
                    conn, signal_id, "EXPIRED", candle_time
                )

                if inserted:
                    conn.execute("""
                        UPDATE tracked_signals
                        SET status = 'EXPIRED',
                            result = 'EXPIRED',
                            exit_time = ?,
                            last_candle_time = ?
                        WHERE id = ?
                    """, (
                        time_string(candle_time),
                        time_string(candle_time),
                        signal_id,
                    ))

                    signal.update({
                        "status": "EXPIRED",
                        "result": "EXPIRED",
                        "exit_time": time_string(candle_time),
                        "last_candle_time": time_string(candle_time),
                    })

                    events.append(event_result("EXPIRED", signal))

                return events

            if high is None or low is None:
                return events

            high = float(high)
            low = float(low)
            entry = float(signal["entry"])

            if signal["direction"] == "LONG":
                entry_reached = high >= entry
            else:
                entry_reached = low <= entry

            conn.execute("""
                UPDATE tracked_signals
                SET last_candle_time = ?
                WHERE id = ?
            """, (time_string(candle_time), signal_id))

            if not entry_reached:
                return events

            inserted = insert_event(
                conn, signal_id, "ENTRY", candle_time, entry
            )

            if not inserted:
                return events

            conn.execute("""
                UPDATE tracked_signals
                SET status = 'ACTIVE',
                    entry_time = ?,
                    last_candle_time = ?
                WHERE id = ?
            """, (
                time_string(candle_time),
                time_string(candle_time),
                signal_id,
            ))

            signal.update({
                "status": "ACTIVE",
                "entry_time": time_string(candle_time),
                "last_candle_time": time_string(candle_time),
            })

            events.append(event_result("ENTRY_REACHED", signal))
            return events

        if status != "ACTIVE":
            return events

        if high is None or low is None:
            return events

        high = float(high)
        low = float(low)

        direction = signal["direction"]
        stop = float(signal["stop_loss"])
        tp1 = float(signal["tp1"])
        tp2 = float(signal["tp2"])
        tp3 = float(signal["tp3"])

        if direction == "LONG":
            stop_hit = low <= stop
            tp1_hit_now = high >= tp1
            tp2_hit_now = high >= tp2
            tp3_hit_now = high >= tp3
        else:
            stop_hit = high >= stop
            tp1_hit_now = low <= tp1
            tp2_hit_now = low <= tp2
            tp3_hit_now = low <= tp3

        conn.execute("""
            UPDATE tracked_signals
            SET last_candle_time = ?
            WHERE id = ?
        """, (time_string(candle_time), signal_id))

        if stop_hit:
            inserted = insert_event(
                conn, signal_id, "SL", candle_time, stop
            )

            if inserted:
                closing = dict(
                    signal, result="SL", exit_price=stop
                )
                realized_r = scaled_r(closing)

                conn.execute("""
                    UPDATE tracked_signals
                    SET status = 'CLOSED',
                        result = 'SL',
                        exit_time = ?,
                        exit_price = ?,
                        realized_r = ?,
                        r_model = 2,
                        last_candle_time = ?
                    WHERE id = ?
                """, (
                    time_string(candle_time),
                    stop,
                    realized_r,
                    time_string(candle_time),
                    signal_id,
                ))

                signal.update({
                    "status": "CLOSED",
                    "result": "SL",
                    "exit_time": time_string(candle_time),
                    "exit_price": stop,
                    "realized_r": realized_r,
                    "r_model": 2,
                    "last_candle_time": time_string(candle_time),
                })

                events.append(event_result("STOP_LOSS", signal))

            return events

        if not signal["tp1_hit"] and tp1_hit_now:
            if insert_event(conn, signal_id, "TP1", candle_time, tp1):
                conn.execute(
                    "UPDATE tracked_signals SET tp1_hit = 1 "
                    "WHERE id = ?",
                    (signal_id,),
                )

                signal["tp1_hit"] = 1
                events.append(event_result("TP1", signal))

        if not signal["tp2_hit"] and tp2_hit_now:
            if insert_event(conn, signal_id, "TP2", candle_time, tp2):
                conn.execute(
                    "UPDATE tracked_signals "
                    "SET tp1_hit = 1, tp2_hit = 1 WHERE id = ?",
                    (signal_id,),
                )

                signal["tp1_hit"] = 1
                signal["tp2_hit"] = 1
                events.append(event_result("TP2", signal))

        if tp3_hit_now:
            if insert_event(conn, signal_id, "TP3", candle_time, tp3):
                closing = dict(
                    signal,
                    tp1_hit=1,
                    tp2_hit=1,
                    tp3_hit=1,
                    result="TP3",
                    exit_price=tp3,
                )
                realized_r = scaled_r(closing)

                conn.execute("""
                    UPDATE tracked_signals
                    SET tp1_hit = 1,
                        tp2_hit = 1,
                        tp3_hit = 1,
                        status = 'CLOSED',
                        result = 'TP3',
                        exit_time = ?,
                        exit_price = ?,
                        realized_r = ?,
                        r_model = 2,
                        last_candle_time = ?
                    WHERE id = ?
                """, (
                    time_string(candle_time),
                    tp3,
                    realized_r,
                    time_string(candle_time),
                    signal_id,
                ))

                signal.update({
                    "tp1_hit": 1,
                    "tp2_hit": 1,
                    "tp3_hit": 1,
                    "status": "CLOSED",
                    "result": "TP3",
                    "exit_time": time_string(candle_time),
                    "exit_price": tp3,
                    "realized_r": realized_r,
                    "r_model": 2,
                    "last_candle_time": time_string(candle_time),
                })

                events.append(event_result("TP3", signal))

        return events


def timeout_stale_signal(
    signal_id,
    mark_price=None,
    now=None,
    max_minutes=None,
):
    """
    Close an ACTIVE signal that has been open longer than the maximum
    holding time. Marked at mark_price (last closed candle close). The
    result is TIMEOUT: kept out of the TP3/SL win rate and reported on
    its own. Returns an event dict or None.
    """
    db.ensure_ready()

    now = parse_time(now)

    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM tracked_signals WHERE id = ?",
            (signal_id,),
        ).fetchone()

        if row is None:
            return None

        signal = dict(row)

        if signal["status"] != "ACTIVE":
            return None

        limit = (
            max_minutes
            if max_minutes is not None
            else config.MAX_HOLD_MINUTES.get(signal["market"], 720)
        )

        started = _try_parse(
            signal.get("entry_time") or signal.get("signal_time")
        )

        if (
            limit <= 0
            or started is None
            or now - started < timedelta(minutes=limit)
        ):
            return None

        if not insert_event(
            conn,
            signal_id,
            "TIMEOUT",
            now,
            mark_price,
            {"max_hold_minutes": limit},
        ):
            return None

        mark_price = (
            float(mark_price) if mark_price is not None else None
        )

        closing = dict(
            signal, result="TIMEOUT", exit_price=mark_price
        )
        realized_r = (
            scaled_r(closing) if mark_price is not None else None
        )

        conn.execute("""
            UPDATE tracked_signals
            SET status = 'CLOSED',
                result = 'TIMEOUT',
                exit_time = ?,
                exit_price = ?,
                realized_r = ?,
                r_model = 2,
                last_candle_time = ?
            WHERE id = ?
        """, (
            time_string(now),
            mark_price,
            realized_r,
            time_string(now),
            signal_id,
        ))

        signal.update({
            "status": "CLOSED",
            "result": "TIMEOUT",
            "exit_time": time_string(now),
            "exit_price": mark_price,
            "realized_r": realized_r,
            "r_model": 2,
        })

        return event_result("TIMEOUT", signal)


# =========================================================
# PERFORMANCE
# =========================================================

SCORE_BANDS = ("0-59", "60-69", "70-79", "80-89", "90-100")


def _band_for(score):
    if score < 60:
        return "0-59"
    if score < 70:
        return "60-69"
    if score < 80:
        return "70-79"
    if score < 90:
        return "80-89"
    return "90-100"


def get_performance(market=None):
    """
    Descriptive statistics only. Nothing here is evidence of future
    profitability. `win_rate` keeps its historical meaning (TP3 versus
    stop-loss). R figures use the scale-out model and are derived from the
    stored hit flags, so legacy rows are not rewritten.
    """
    db.ensure_ready()

    query = "SELECT * FROM tracked_signals"
    params = []

    if market:
        query += " WHERE market = ?"
        params.append(str(market).upper())

    with db.connection() as conn:
        rows = conn.execute(query, params).fetchall()

    signals = [dict(row) for row in rows]

    closed = [s for s in signals if s["status"] == "CLOSED"]

    tp3_wins = sum(1 for s in closed if s["result"] == "TP3")
    stop_losses = sum(1 for s in closed if s["result"] == "SL")
    timeouts = sum(1 for s in closed if s["result"] == "TIMEOUT")

    expired = sum(1 for s in signals if s["status"] == "EXPIRED")

    open_count = sum(
        1 for s in signals if s["status"] in OPEN_STATUSES
    )

    decided = tp3_wins + stop_losses

    win_rate = (
        round(tp3_wins / decided * 100, 2) if decided else 0.0
    )

    # R statistics (scale-out model).
    r_values = []
    net_values = []
    stopped_after_target = 0

    for signal in closed:
        r = scaled_r(signal)

        if r is None:
            continue

        r_values.append(r)

        if signal["result"] == "SL" and (
            signal.get("tp1_hit") or signal.get("tp2_hit")
        ):
            stopped_after_target += 1

        if signal["market"] == "CRYPTO":
            cost = fee_cost_r(signal)

            if cost is not None:
                net_values.append(r - cost)

    r_wins = sum(1 for r in r_values if r > 0)

    avg_r = (
        round(sum(r_values) / len(r_values), 3) if r_values else None
    )
    avg_r_net = (
        round(sum(net_values) / len(net_values), 3)
        if net_values else None
    )

    score_bands = {
        label: {
            "closed": 0,
            "tp3": 0,
            "sl": 0,
            "stop_loss": 0,
            "win_rate": 0.0,
            "n_decided": 0,
            "meaningful": False,
            "win_rate_ci": None,
        }
        for label in SCORE_BANDS
    }

    for signal in closed:
        score = signal.get("quality_score")

        if score is None:
            continue

        band = score_bands[_band_for(float(score))]

        band["closed"] += 1

        if signal["result"] == "TP3":
            band["tp3"] += 1
        elif signal["result"] == "SL":
            band["sl"] += 1
            band["stop_loss"] += 1

    for stats in score_bands.values():
        total = stats["tp3"] + stats["sl"]

        stats["n_decided"] = total
        stats["win_rate"] = (
            round(stats["tp3"] / total * 100, 2) if total else 0.0
        )
        stats["meaningful"] = total >= config.MIN_SAMPLE_SIZE
        stats["win_rate_ci"] = wilson_interval(stats["tp3"], total)

    return {
        "closed": len(closed),
        "tp3": tp3_wins,
        "sl": stop_losses,
        "stop_loss": stop_losses,
        "timeout": timeouts,
        "expired": expired,
        "open": open_count,
        "win_rate": win_rate,
        "n_decided": decided,
        "win_rate_ci": wilson_interval(tp3_wins, decided),
        "sample_ok": decided >= config.MIN_SAMPLE_SIZE,
        "avg_r": avg_r,
        "avg_r_net_est": avg_r_net,
        "net_est_n": len(net_values),
        "r_wins": r_wins,
        "r_n": len(r_values),
        "stopped_after_target": stopped_after_target,
        "score_bands": score_bands,
    }
