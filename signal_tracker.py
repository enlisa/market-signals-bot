
import json
import logging
import os
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

DB_PATH = Path(os.getenv("DATABASE_PATH", "signals.db"))

ENTRY_VALIDITY_MINUTES = {
    "CRYPTO": 15,
    "FOREX": 15,
}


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


# =========================================================
# DATABASE
# =========================================================

def get_connection():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(
        str(DB_PATH),
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")

    return connection


def get_columns(connection, table):
    rows = connection.execute(
        f"PRAGMA table_info({table})"
    ).fetchall()

    return {row["name"] for row in rows}


def add_column(connection, table, column, definition):
    if column not in get_columns(connection, table):
        connection.execute(
            f"ALTER TABLE {table} ADD COLUMN "
            f"{column} {definition}"
        )


def initialize_tracker():
    with get_connection() as db:

        db.execute("""
            CREATE TABLE IF NOT EXISTS tracked_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_key TEXT UNIQUE,
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry REAL NOT NULL,
                stop_loss REAL NOT NULL,
                tp1 REAL NOT NULL,
                tp2 REAL NOT NULL,
                tp3 REAL NOT NULL,
                signal_time TEXT NOT NULL,
                expires_at TEXT,
                entry_time TEXT,
                status TEXT NOT NULL DEFAULT 'PENDING_ENTRY',
                tp1_hit INTEGER NOT NULL DEFAULT 0,
                tp2_hit INTEGER NOT NULL DEFAULT 0,
                tp3_hit INTEGER NOT NULL DEFAULT 0,
                last_candle_time TEXT,
                exit_time TEXT,
                exit_price REAL,
                result TEXT,
                created_at TEXT NOT NULL,
                quality_score REAL,
                score_breakdown TEXT
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS signal_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                event_time TEXT NOT NULL,
                price REAL,
                details TEXT,
                UNIQUE(signal_id, event_type),
                FOREIGN KEY(signal_id)
                    REFERENCES tracked_signals(id)
            )
        """)

        # Safe additive migrations.
        migrations = {
            "last_candle_time": "TEXT",
            "quality_score": "REAL",
            "score_breakdown": "TEXT",
            "entry_time": "TEXT",
            "entry_mode": "TEXT DEFAULT 'LEGACY'",
            "entry_reference_price": "REAL",
            "entry_bid": "REAL",
            "entry_ask": "REAL",
            "spread": "REAL",
            "slippage": "REAL",
            "risk_distance": "REAL",
            "realized_r": "REAL",
            "schema_version": "INTEGER DEFAULT 2",
        }

        for column, definition in migrations.items():
            add_column(
                db,
                "tracked_signals",
                column,
                definition,
            )

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_signals_status
            ON tracked_signals(status)
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_signals_market
            ON tracked_signals(market)
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_signals_symbol
            ON tracked_signals(symbol)
        """)

    logger.info("Signal tracker initialized")


# =========================================================
# SIGNAL VALIDATION
# =========================================================

def validate_signal(signal):
    required = [
        "symbol",
        "direction",
        "entry",
        "stop_loss",
        "tp1",
        "tp2",
        "tp3",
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

    for field in (
        "entry",
        "stop_loss",
        "tp1",
        "tp2",
        "tp3",
    ):
        values[field] = float(signal[field])

        if values[field] <= 0:
            raise ValueError(
                f"{field} must be greater than zero"
            )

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
        raise ValueError(
            f"Invalid price levels for {direction}"
        )

    return direction, values


def make_signal_key(signal, market):
    if signal.get("signal_key"):
        return str(signal["signal_key"])

    return "|".join([
        str(market).upper(),
        str(signal.get("symbol", "")).upper(),
        str(signal.get("direction", "")).upper(),
        str(signal.get("time") or signal.get("signal_time") or ""),
        str(signal.get("entry", "")),
    ])


# =========================================================
# SIGNAL REGISTRATION
# =========================================================

def register_signal(
    signal,
    market,
    execution_price=None,
    bid=None,
    ask=None,
    spread=None,
    slippage=None,
    entry_time=None,
):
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
    risk_distance = abs(
        reference_entry - values["stop_loss"]
    )

    if risk_distance <= 0:
        raise ValueError("Invalid risk distance")

    quality_score = signal.get("quality_score")

    if quality_score is not None:
        quality_score = float(quality_score)

        if not 0 <= quality_score <= 100:
            raise ValueError("Invalid quality score")

    breakdown = signal.get("score_breakdown")

    if breakdown is not None and not isinstance(breakdown, str):
        breakdown = json.dumps(
            breakdown,
            ensure_ascii=False,
        )

    bid = float(bid) if bid is not None else None
    ask = float(ask) if ask is not None else None

    if bid is not None and ask is not None and ask < bid:
        raise ValueError("Ask cannot be lower than bid")

    if spread is None and bid is not None and ask is not None:
        spread = ask - bid

    spread = float(spread) if spread is not None else None
    slippage = float(slippage) if slippage is not None else None

    if execution_price is not None:
        actual_entry = float(execution_price)

        if actual_entry <= 0:
            raise ValueError("Invalid execution price")

        if direction == "LONG":
            stop = actual_entry - risk_distance
            tp1 = actual_entry + 2 * risk_distance
            tp2 = actual_entry + 3 * risk_distance
            tp3 = actual_entry + 4 * risk_distance
        else:
            stop = actual_entry + risk_distance
            tp1 = actual_entry - 2 * risk_distance
            tp2 = actual_entry - 3 * risk_distance
            tp3 = actual_entry - 4 * risk_distance

        status = "ACTIVE"
        mode = "MARKET"
        actual_entry_time = time_string(entry_time)
    else:
        actual_entry = reference_entry
        stop = values["stop_loss"]
        tp1 = values["tp1"]
        tp2 = values["tp2"]
        tp3 = values["tp3"]

        status = "PENDING_ENTRY"
        mode = "LEGACY"
        actual_entry_time = None

    key = make_signal_key(signal, market)

    with get_connection() as db:

        existing = db.execute(
            """
            SELECT id FROM tracked_signals
            WHERE signal_key = ?
            """,
            (key,),
        ).fetchone()

        if existing:
            return existing["id"]

        cursor = db.execute("""
            INSERT INTO tracked_signals (
                signal_key,
                symbol,
                market,
                direction,
                entry,
                stop_loss,
                tp1,
                tp2,
                tp3,
                signal_time,
                expires_at,
                entry_time,
                status,
                created_at,
                quality_score,
                score_breakdown,
                entry_mode,
                entry_reference_price,
                entry_bid,
                entry_ask,
                spread,
                slippage,
                risk_distance,
                schema_version
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2
            )
        """, (
            key,
            str(signal["symbol"]).upper(),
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
        ))

        signal_id = cursor.lastrowid

        if execution_price is not None:
            db.execute("""
                INSERT OR IGNORE INTO signal_events (
                    signal_id,
                    event_type,
                    event_time,
                    price,
                    details
                )
                VALUES (?, 'ENTRY', ?, ?, ?)
            """, (
                signal_id,
                actual_entry_time,
                actual_entry,
                json.dumps({
                    "entry_mode": "MARKET",
                    "reference_price": reference_entry,
                    "bid": bid,
                    "ask": ask,
                    "spread": spread,
                    "slippage": slippage,
                }),
            ))

        return signal_id


# =========================================================
# OPEN SIGNALS
# =========================================================

def get_open_signals(market=None):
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

    with get_connection() as db:
        rows = db.execute(query, params).fetchall()

    return [dict(row) for row in rows]


# =========================================================
# EVENT HELPERS
# =========================================================

def insert_event(
    db,
    signal_id,
    event_type,
    event_time,
    price=None,
    details=None,
):
    if isinstance(details, (dict, list)):
        details = json.dumps(
            details,
            ensure_ascii=False,
        )

    cursor = db.execute("""
        INSERT OR IGNORE INTO signal_events (
            signal_id,
            event_type,
            event_time,
            price,
            details
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        signal_id,
        event_type,
        time_string(event_time),
        price,
        details,
    ))

    return cursor.rowcount > 0


def event_result(event_type, signal):
    return {
        "type": event_type,
        "signal": dict(signal),
    }


def calculate_r(signal, exit_price):
    risk = signal.get("risk_distance")

    if risk is None or float(risk) <= 0:
        risk = abs(
            float(signal["entry"]) -
            float(signal["stop_loss"])
        )

    risk = float(risk)

    if risk <= 0:
        return None

    entry = float(signal["entry"])
    exit_price = float(exit_price)

    if signal["direction"] == "LONG":
        return (exit_price - entry) / risk

    return (entry - exit_price) / risk


# =========================================================
# CANDLE-BASED SIGNAL TRACKING
# Compatible with main.py:
# update_signal(signal_id, high, low, candle_time)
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
    Process one fully closed candle.

    Returns a list of event dictionaries:
        {"type": "ENTRY_REACHED", "signal": {...}}
        {"type": "TP1", "signal": {...}}
        {"type": "TP2", "signal": {...}}
        {"type": "TP3", "signal": {...}}
        {"type": "STOP_LOSS", "signal": {...}}
        {"type": "EXPIRED", "signal": {...}}

    The high/low interface is maintained for compatibility
    with the current main.py.
    """

    events = []

    if candle_time is None:
        candle_time = utc_now()

    candle_time = parse_time(candle_time)

    with get_connection() as db:

        row = db.execute(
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

        if previous_time:
            if candle_time <= parse_time(previous_time):
                return events

        # -------------------------------------------------
        # Expire pending entry
        # -------------------------------------------------

        if status == "PENDING_ENTRY":

            expires_at = signal.get("expires_at")

            if expires_at and candle_time > parse_time(expires_at):
                inserted = insert_event(
                    db,
                    signal_id,
                    "EXPIRED",
                    candle_time,
                    None,
                )

                if inserted:
                    db.execute("""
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

                    events.append(
                        event_result("EXPIRED", signal)
                    )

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

            db.execute("""
                UPDATE tracked_signals
                SET last_candle_time = ?
                WHERE id = ?
            """, (
                time_string(candle_time),
                signal_id,
            ))

            if not entry_reached:
                return events

            inserted = insert_event(
                db,
                signal_id,
                "ENTRY",
                candle_time,
                entry,
            )

            if not inserted:
                return events

            db.execute("""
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

            events.append(
                event_result("ENTRY_REACHED", signal)
            )

            # Do not evaluate TP/SL on the entry candle.
            return events

        # -------------------------------------------------
        # Active signal
        # -------------------------------------------------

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

        db.execute("""
            UPDATE tracked_signals
            SET last_candle_time = ?
            WHERE id = ?
        """, (
            time_string(candle_time),
            signal_id,
        ))

        # Conservative assumption:
        # if SL and any TP are touched in the same candle,
        # SL is considered first.
        if stop_hit:

            inserted = insert_event(
                db,
                signal_id,
                "SL",
                candle_time,
                stop,
            )

            if inserted:
                realized_r = calculate_r(signal, stop)

                db.execute("""
                    UPDATE tracked_signals
                    SET status = 'CLOSED',
                        result = 'SL',
                        exit_time = ?,
                        exit_price = ?,
                        realized_r = ?,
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
                    "last_candle_time": time_string(candle_time),
                })

                events.append(
                    event_result("STOP_LOSS", signal)
                )

            return events

        # -------------------------------------------------
        # TP1 milestone
        # -------------------------------------------------

        if not signal["tp1_hit"] and tp1_hit_now:

            inserted = insert_event(
                db,
                signal_id,
                "TP1",
                candle_time,
                tp1,
            )

            if inserted:
                db.execute("""
                    UPDATE tracked_signals
                    SET tp1_hit = 1
                    WHERE id = ?
                """, (signal_id,))

                signal["tp1_hit"] = 1

                events.append(
                    event_result("TP1", signal)
                )

        # -------------------------------------------------
        # TP2 milestone
        # -------------------------------------------------

        if not signal["tp2_hit"] and tp2_hit_now:

            inserted = insert_event(
                db,
                signal_id,
                "TP2",
                candle_time,
                tp2,
            )

            if inserted:
                db.execute("""
                    UPDATE tracked_signals
                    SET tp1_hit = 1,
                        tp2_hit = 1
                    WHERE id = ?
                """, (signal_id,))

                signal["tp1_hit"] = 1
                signal["tp2_hit"] = 1

                events.append(
                    event_result("TP2", signal)
                )

        # -------------------------------------------------
        # TP3 final close
        # -------------------------------------------------

        if tp3_hit_now:

            inserted = insert_event(
                db,
                signal_id,
                "TP3",
                candle_time,
                tp3,
            )

            if inserted:
                realized_r = calculate_r(signal, tp3)

                db.execute("""
                    UPDATE tracked_signals
                    SET tp1_hit = 1,
                        tp2_hit = 1,
                        tp3_hit = 1,
                        status = 'CLOSED',
                        result = 'TP3',
                        exit_time = ?,
                        exit_price = ?,
                        realized_r = ?,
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
                    "last_candle_time": time_string(candle_time),
                })

                events.append(
                    event_result("TP3", signal)
                )

        return events


# =========================================================
# PERFORMANCE
# =========================================================

def get_performance(market=None):

    query = "SELECT * FROM tracked_signals"
    params = []

    if market:
        query += " WHERE market = ?"
        params.append(str(market).upper())

    with get_connection() as db:
        rows = db.execute(query, params).fetchall()

    signals = [dict(row) for row in rows]

    closed = [
        signal for signal in signals
        if signal["status"] == "CLOSED"
    ]

    tp3_wins = sum(
        1 for signal in closed
        if signal["result"] == "TP3"
    )

    stop_losses = sum(
        1 for signal in closed
        if signal["result"] == "SL"
    )

    expired = sum(
        1 for signal in signals
        if signal["status"] == "EXPIRED"
    )

    open_count = sum(
        1 for signal in signals
        if signal["status"] in (
            "PENDING_ENTRY",
            "ACTIVE",
        )
    )

    denominator = tp3_wins + stop_losses

    win_rate = (
        round(tp3_wins / denominator * 100, 2)
        if denominator else 0.0
    )

    score_bands = {
        "0-59": {
            "closed": 0,
            "tp3": 0,
            "sl": 0,
            "stop_loss": 0,
            "win_rate": 0.0,
        },
        "60-69": {
            "closed": 0,
            "tp3": 0,
            "sl": 0,
            "stop_loss": 0,
            "win_rate": 0.0,
        },
        "70-79": {
            "closed": 0,
            "tp3": 0,
            "sl": 0,
            "stop_loss": 0,
            "win_rate": 0.0,
        },
        "80-89": {
            "closed": 0,
            "tp3": 0,
            "sl": 0,
            "stop_loss": 0,
            "win_rate": 0.0,
        },
        "90-100": {
            "closed": 0,
            "tp3": 0,
            "sl": 0,
            "stop_loss": 0,
            "win_rate": 0.0,
        },
    }

    for signal in closed:

        score = signal.get("quality_score")

        if score is None:
            continue

        score = float(score)

        if score < 60:
            band = "0-59"
        elif score < 70:
            band = "60-69"
        elif score < 80:
            band = "70-79"
        elif score < 90:
            band = "80-89"
        else:
            band = "90-100"

        score_bands[band]["closed"] += 1

        if signal["result"] == "TP3":
            score_bands[band]["tp3"] += 1

        elif signal["result"] == "SL":
            score_bands[band]["sl"] += 1
            score_bands[band]["stop_loss"] += 1

    for stats in score_bands.values():

        total = stats["tp3"] + stats["sl"]

        stats["win_rate"] = (
            round(stats["tp3"] / total * 100, 2)
            if total else 0.0
        )

    return {
        "closed": len(closed),
        "tp3": tp3_wins,
        "sl": stop_losses,
        "stop_loss": stop_losses,
        "expired": expired,
        "open": open_count,
        "win_rate": win_rate,
        "score_bands": score_bands,
    }


# =========================================================
# INITIALIZATION
# =========================================================

initialize_tracker()
