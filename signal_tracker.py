
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

DB_PATH = os.getenv("DATABASE_PATH", "signals.db")

ENTRY_VALIDITY_MINUTES = {
    "CRYPTO": 15,
    "FOREX": 15,
}


def utc_now():
    return datetime.now(timezone.utc)


def to_datetime(value):
    """Convert supported timestamp values to timezone-aware UTC datetime."""
    if value is None:
        return utc_now()

    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)

    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    raise ValueError(f"Unsupported datetime value: {type(value)}")


def timestamp(value=None):
    return to_datetime(value).isoformat()


def get_connection():
    directory = os.path.dirname(DB_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)

    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _columns(connection, table_name):
    rows = connection.execute(
        f"PRAGMA table_info({table_name})"
    ).fetchall()
    return {row["name"] for row in rows}


def _add_column(connection, table_name, column_name, definition):
    existing = _columns(connection, table_name)
    if column_name not in existing:
        connection.execute(
            f"ALTER TABLE {table_name} ADD COLUMN "
            f"{column_name} {definition}"
        )


def initialize_tracker():
    """Create tables and safely migrate existing databases."""
    with get_connection() as connection:
        connection.execute("""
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

        connection.execute("""
            CREATE TABLE IF NOT EXISTS signal_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                event_time TEXT NOT NULL,
                price REAL,
                details TEXT,
                UNIQUE(signal_id, event_type),
                FOREIGN KEY(signal_id) REFERENCES tracked_signals(id)
            )
        """)

        # Safe additive migrations: existing rows and history are preserved.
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
            _add_column(
                connection,
                "tracked_signals",
                column,
                definition,
            )

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_signals_status
            ON tracked_signals(status)
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_signals_market
            ON tracked_signals(market)
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_signals_symbol
            ON tracked_signals(symbol)
        """)

    logger.info("Signal tracker initialized")


def _signal_key(signal, market):
    supplied_key = signal.get("signal_key")
    if supplied_key:
        return str(supplied_key)

    signal_time = signal.get("time") or signal.get("signal_time")
    entry = signal.get("entry")

    return "|".join([
        str(market).upper(),
        str(signal.get("symbol", "")).upper(),
        str(signal.get("direction", "")).upper(),
        str(signal_time or ""),
        str(entry or ""),
    ])


def _validate_signal(signal):
    required = (
        "symbol",
        "direction",
        "entry",
        "stop_loss",
        "tp1",
        "tp2",
        "tp3",
    )

    missing = [key for key in required if signal.get(key) is None]
    if missing:
        raise ValueError(
            "Missing signal fields: " + ", ".join(missing)
        )

    direction = str(signal["direction"]).upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("Direction must be LONG or SHORT")

    values = {}
    for key in ("entry", "stop_loss", "tp1", "tp2", "tp3"):
        value = float(signal[key])
        if value <= 0:
            raise ValueError(f"{key} must be greater than zero")
        values[key] = value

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
            "Invalid price ordering for "
            f"{direction}: check entry, stop loss and targets"
        )

    return direction, values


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
    """
    Register a signal.

    If execution_price is supplied, the signal is treated as a Market Entry
    and becomes ACTIVE immediately.

    Without execution_price, it remains PENDING_ENTRY for compatibility
    with the previous main.py implementation.
    """
    market = str(market).upper()
    if market not in ("CRYPTO", "FOREX"):
        raise ValueError("market must be CRYPTO or FOREX")

    direction, prices = _validate_signal(signal)

    signal_time = to_datetime(
        signal.get("time") or signal.get("signal_time")
    )
    validity = ENTRY_VALIDITY_MINUTES.get(market, 15)
    expires_at = signal_time + timedelta(minutes=validity)

    quality_score = signal.get("quality_score")
    if quality_score is not None:
        quality_score = float(quality_score)
        if not 0 <= quality_score <= 100:
            raise ValueError("quality_score must be between 0 and 100")

    breakdown = signal.get("score_breakdown")
    if breakdown is not None and not isinstance(breakdown, str):
        breakdown = json.dumps(breakdown, ensure_ascii=False)

    reference_price = prices["entry"]
    actual_entry = (
        float(execution_price)
        if execution_price is not None
        else None
    )

    if actual_entry is not None and actual_entry <= 0:
        raise ValueError("execution_price must be greater than zero")

    if bid is not None:
        bid = float(bid)
    if ask is not None:
        ask = float(ask)

    if bid is not None and ask is not None and ask < bid:
        raise ValueError("ask cannot be lower than bid")

    if spread is None and bid is not None and ask is not None:
        spread = ask - bid

    spread = float(spread) if spread is not None else None
    slippage = float(slippage) if slippage is not None else None

    # Preserve the original ATR-derived risk distance when the executable
    # price differs from the reference candle close.
    original_risk = abs(reference_price - prices["stop_loss"])

    if actual_entry is not None:
        risk_distance = original_risk
        if risk_distance <= 0:
            raise ValueError("Risk distance must be positive")

        if direction == "LONG":
            stop_loss = actual_entry - risk_distance
            tp1 = actual_entry + 2 * risk_distance
            tp2 = actual_entry + 3 * risk_distance
            tp3 = actual_entry + 4 * risk_distance
        else:
            stop_loss = actual_entry + risk_distance
            tp1 = actual_entry - 2 * risk_distance
            tp2 = actual_entry - 3 * risk_distance
            tp3 = actual_entry - 4 * risk_distance

        entry_value = actual_entry
        status = "ACTIVE"
        actual_entry_time = timestamp(entry_time)
        entry_mode = "MARKET"
    else:
        risk_distance = original_risk
        stop_loss = prices["stop_loss"]
        tp1 = prices["tp1"]
        tp2 = prices["tp2"]
        tp3 = prices["tp3"]
        entry_value = reference_price
        status = "PENDING_ENTRY"
        actual_entry_time = None
        entry_mode = "LEGACY"

    key = _signal_key(signal, market)

    with get_connection() as connection:
        existing = connection.execute(
            "SELECT id FROM tracked_signals WHERE signal_key = ?",
            (key,),
        ).fetchone()

        if existing:
            return existing["id"]

        cursor = connection.execute("""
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
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, 2)
        """, (
            key,
            str(signal["symbol"]).upper(),
            market,
            direction,
            entry_value,
            stop_loss,
            tp1,
            tp2,
            tp3,
            timestamp(signal_time),
            timestamp(expires_at),
            actual_entry_time,
            status,
            timestamp(),
            quality_score,
            breakdown,
            entry_mode,
            reference_price,
            bid,
            ask,
            spread,
            slippage,
            risk_distance,
        ))

        signal_id = cursor.lastrowid

        if actual_entry is not None:
            connection.execute("""
                INSERT OR IGNORE INTO signal_events (
                    signal_id, event_type, event_time, price, details
                )
                VALUES (?, 'ENTRY', ?, ?, ?)
            """, (
                signal_id,
                actual_entry_time,
                actual_entry,
                json.dumps({
                    "entry_mode": "MARKET",
                    "reference_price": reference_price,
                    "bid": bid,
                    "ask": ask,
                    "spread": spread,
                    "slippage": slippage,
                }),
            ))

        return signal_id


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

    with get_connection() as connection:
        rows = connection.execute(query, params).fetchall()

    return [dict(row) for row in rows]


def _insert_event(
    connection,
    signal_id,
    event_type,
    event_time,
    price=None,
    details=None,
):
    cursor = connection.execute("""
        INSERT OR IGNORE INTO signal_events (
            signal_id, event_type, event_time, price, details
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        signal_id,
        event_type,
        timestamp(event_time),
        price,
        json.dumps(details, ensure_ascii=False)
        if isinstance(details, (dict, list))
        else details,
    ))
    return cursor.rowcount > 0


def update_signal(
    signal_id,
    event_type,
    price=None,
    candle_time=None,
    details=None,
    **kwargs,
):
    """
    Update a tracked signal.

    Supported event types:
    ENTRY, EXPIRED, TP1, TP2, TP3, SL.

    The function remains compatible with the positional calling style
    used by the earlier tracker.
    """
    event = str(event_type).upper()
    event_time = to_datetime(
        candle_time or kwargs.get("event_time")
    )

    if price is not None:
        price = float(price)

    allowed = {"ENTRY", "EXPIRED", "TP1", "TP2", "TP3", "SL"}
    if event not in allowed:
        logger.warning("Unknown signal event: %s", event)
        return False

    with get_connection() as connection:
        row = connection.execute(
            "SELECT * FROM tracked_signals WHERE id = ?",
            (signal_id,),
        ).fetchone()

        if row is None:
            logger.warning("Signal %s not found", signal_id)
            return False

        signal = dict(row)
        status = signal["status"]

        if status in ("CLOSED", "EXPIRED"):
            return False

        # A legacy pending signal can still be activated by the old
        # candle-based entry logic. New Market Entry signals are ACTIVE
        # immediately during registration.
        if event == "ENTRY":
            if status != "PENDING_ENTRY":
                return False

            inserted = _insert_event(
                connection,
                signal_id,
                "ENTRY",
                event_time,
                price,
                details,
            )
            if not inserted:
                return False

            connection.execute("""
                UPDATE tracked_signals
                SET status = 'ACTIVE',
                    entry_time = ?,
                    last_candle_time = ?
                WHERE id = ?
            """, (
                timestamp(event_time),
                timestamp(event_time),
                signal_id,
            ))
            return True

        if event == "EXPIRED":
            if status != "PENDING_ENTRY":
                return False

            inserted = _insert_event(
                connection,
                signal_id,
                "EXPIRED",
                event_time,
                price,
                details,
            )
            if not inserted:
                return False

            connection.execute("""
                UPDATE tracked_signals
                SET status = 'EXPIRED',
                    exit_time = ?,
                    exit_price = ?,
                    result = 'EXPIRED',
                    last_candle_time = ?
                WHERE id = ?
            """, (
                timestamp(event_time),
                price,
                timestamp(event_time),
                signal_id,
            ))
            return True

        if status != "ACTIVE":
            return False

        inserted = _insert_event(
            connection,
            signal_id,
            event,
            event_time,
            price,
            details,
        )
        if not inserted:
            return False

        last_candle_time = timestamp(event_time)

        if event in ("TP1", "TP2", "TP3"):
            column = event.lower() + "_hit"

            if event == "TP3":
                risk = float(signal.get("risk_distance") or 0)
                entry = float(signal["entry"])
                exit_price = (
                    price if price is not None else float(signal["tp3"])
                )

                if risk <= 0:
                    risk = abs(entry - float(signal["stop_loss"]))

                if risk > 0:
                    if signal["direction"] == "LONG":
                        realized_r = (exit_price - entry) / risk
                    else:
                        realized_r = (entry - exit_price) / risk
                else:
                    realized_r = None

                connection.execute("""
                    UPDATE tracked_signals
                    SET tp1_hit = 1,
                        tp2_hit = 1,
                        tp3_hit = 1,
                        status = 'CLOSED',
                        exit_time = ?,
                        exit_price = ?,
                        result = 'TP3',
                        realized_r = ?,
                        last_candle_time = ?
                    WHERE id = ?
                """, (
                    timestamp(event_time),
                    exit_price,
                    realized_r,
                    last_candle_time,
                    signal_id,
                ))
            else:
                connection.execute(f"""
                    UPDATE tracked_signals
                    SET {column} = 1,
                        last_candle_time = ?
                    WHERE id = ?
                """, (last_candle_time, signal_id))

            return True

        if event == "SL":
            entry = float(signal["entry"])
            stop = float(signal["stop_loss"])
            risk = float(signal.get("risk_distance") or abs(entry - stop))
            exit_price = (
                price if price is not None else stop
            )

            if risk > 0:
                if signal["direction"] == "LONG":
                    realized_r = (exit_price - entry) / risk
                else:
                    realized_r = (entry - exit_price) / risk
            else:
                realized_r = None

            connection.execute("""
                UPDATE tracked_signals
                SET status = 'CLOSED',
                    exit_time = ?,
                    exit_price = ?,
                    result = 'SL',
                    realized_r = ?,
                    last_candle_time = ?
                WHERE id = ?
            """, (
                timestamp(event_time),
                exit_price,
                realized_r,
                last_candle_time,
                signal_id,
            ))
            return True

    return False


def get_performance(market=None):
    """
    Return aggregate performance in the format used by main.py.

    Win rate is TP3 / (TP3 + SL). Expired and open signals are excluded.
    """
    with get_connection() as connection:
        query = "SELECT * FROM tracked_signals"
        params = []

        if market:
            query += " WHERE market = ?"
            params.append(str(market).upper())

        rows = connection.execute(query, params).fetchall()

    signals = [dict(row) for row in rows]

    closed = [s for s in signals if s["status"] == "CLOSED"]
    tp3_wins = sum(1 for s in closed if s["result"] == "TP3")
    stop_losses = sum(1 for s in closed if s["result"] == "SL")
    expired = sum(1 for s in signals if s["status"] == "EXPIRED")
    open_count = sum(
        1 for s in signals
        if s["status"] in ("PENDING_ENTRY", "ACTIVE")
    )

    denominator = tp3_wins + stop_losses
    win_rate = (
        tp3_wins / denominator * 100
        if denominator else 0.0
    )

    score_bands = {
        "0-59": {"closed": 0, "tp3": 0, "sl": 0, "win_rate": 0.0},
        "60-69": {"closed": 0, "tp3": 0, "sl": 0, "win_rate": 0.0},
        "70-79": {"closed": 0, "tp3": 0, "sl": 0, "win_rate": 0.0},
        "80-89": {"closed": 0, "tp3": 0, "sl": 0, "win_rate": 0.0},
        "90-100": {"closed": 0, "tp3": 0, "sl": 0, "win_rate": 0.0},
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

    for stats in score_bands.values():
        total = stats["tp3"] + stats["sl"]
        stats["win_rate"] = (
            stats["tp3"] / total * 100
            if total else 0.0
        )

    return {
        "closed": len(closed),
        "tp3": tp3_wins,
        "sl": stop_losses,
        "expired": expired,
        "open": open_count,
        "win_rate": win_rate,
        "score_bands": score_bands,
    }


# Initialize safely when the module is imported.
initialize_tracker()
