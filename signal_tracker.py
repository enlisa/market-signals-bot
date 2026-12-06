
import os
import sqlite3
from pathlib import Path
from datetime import datetime, timezone, timedelta

DB_PATH = Path(
    os.getenv(
        "DATABASE_PATH",
        str(Path(__file__).resolve().parent / "signals.db")
    )
)

ENTRY_VALIDITY_MINUTES = {
    "CRYPTO": 15,
    "FOREX": 15,
}


def now_utc():
    return datetime.now(timezone.utc)


def parse_time(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_connection():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def initialize_tracker():
    with get_connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS tracked_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_key TEXT UNIQUE NOT NULL,
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry REAL NOT NULL,
                stop_loss REAL NOT NULL,
                tp1 REAL NOT NULL,
                tp2 REAL NOT NULL,
                tp3 REAL NOT NULL,
                signal_time TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                entry_time TEXT,
                status TEXT NOT NULL DEFAULT 'PENDING_ENTRY',
                tp1_hit INTEGER NOT NULL DEFAULT 0,
                tp2_hit INTEGER NOT NULL DEFAULT 0,
                tp3_hit INTEGER NOT NULL DEFAULT 0,
                last_candle_time TEXT,
                exit_time TEXT,
                exit_price REAL,
                result TEXT,
                created_at TEXT NOT NULL
            )
        """)

        columns = {
            row["name"]
            for row in db.execute(
                "PRAGMA table_info(tracked_signals)"
            ).fetchall()
        }

        if "last_candle_time" not in columns:
            db.execute("""
                ALTER TABLE tracked_signals
                ADD COLUMN last_candle_time TEXT
            """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS signal_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                event_time TEXT NOT NULL,
                event_price REAL,
                UNIQUE(signal_id, event_type),
                FOREIGN KEY(signal_id)
                    REFERENCES tracked_signals(id)
            )
        """)


def register_signal(signal, market="CRYPTO"):
    market = market.upper()

    if market not in ENTRY_VALIDITY_MINUTES:
        raise ValueError("Unsupported market")

    required = [
        "symbol", "direction", "entry",
        "stop_loss", "tp1", "tp2", "tp3"
    ]

    for field in required:
        if signal.get(field) is None:
            raise ValueError(f"Missing signal field: {field}")

    direction = str(signal["direction"]).upper()

    if direction not in ("LONG", "SHORT"):
        raise ValueError("Invalid direction")

    entry = float(signal["entry"])
    stop = float(signal["stop_loss"])
    tp1 = float(signal["tp1"])
    tp2 = float(signal["tp2"])
    tp3 = float(signal["tp3"])

    if min(entry, stop, tp1, tp2, tp3) <= 0:
        raise ValueError("Prices must be positive")

    if direction == "LONG":
        valid = stop < entry < tp1 < tp2 < tp3
    else:
        valid = stop > entry > tp1 > tp2 > tp3

    if not valid:
        raise ValueError("Invalid price levels")

    signal_time = parse_time(
        signal.get("time") or now_utc().isoformat()
    )

    expires_at = signal_time + timedelta(
        minutes=ENTRY_VALIDITY_MINUTES[market]
    )

    signal_key = (
        f"{market}:{signal['symbol']}:{direction}:"
        f"{signal_time.isoformat()}:{entry}"
    )

    with get_connection() as db:
        existing = db.execute("""
            SELECT id FROM tracked_signals
            WHERE signal_key = ?
        """, (signal_key,)).fetchone()

        if existing:
            return existing["id"]

        cursor = db.execute("""
            INSERT INTO tracked_signals (
                signal_key, symbol, market, direction,
                entry, stop_loss, tp1, tp2, tp3,
                signal_time, expires_at, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    'PENDING_ENTRY', ?)
        """, (
            signal_key,
            signal["symbol"],
            market,
            direction,
            entry,
            stop,
            tp1,
            tp2,
            tp3,
            signal_time.isoformat(),
            expires_at.isoformat(),
            now_utc().isoformat(),
        ))

        return cursor.lastrowid


def get_open_signals(market=None):
    with get_connection() as db:
        if market:
            rows = db.execute("""
                SELECT * FROM tracked_signals
                WHERE status IN ('PENDING_ENTRY', 'ACTIVE')
                AND market = ?
                ORDER BY id
            """, (market.upper(),)).fetchall()
        else:
            rows = db.execute("""
                SELECT * FROM tracked_signals
                WHERE status IN ('PENDING_ENTRY', 'ACTIVE')
                ORDER BY id
            """).fetchall()

    return [dict(row) for row in rows]


def save_event(db, signal_id, event_type, event_time, price=None):
    cursor = db.execute("""
        INSERT OR IGNORE INTO signal_events (
            signal_id, event_type, event_time, event_price
        )
        VALUES (?, ?, ?, ?)
    """, (
        signal_id,
        event_type,
        event_time.isoformat(),
        price,
    ))

    return cursor.rowcount == 1


def update_signal(signal_id, high, low, candle_time):
    high = float(high)
    low = float(low)
    candle_time = parse_time(candle_time)

    if high < low:
        raise ValueError("Invalid candle high/low")

    events = []

    with get_connection() as db:
        row = db.execute("""
            SELECT * FROM tracked_signals
            WHERE id = ?
        """, (signal_id,)).fetchone()

        if row is None:
            return events

        signal = dict(row)

        if signal["status"] not in ("PENDING_ENTRY", "ACTIVE"):
            return events

        signal_time = parse_time(signal["signal_time"])
        expires_at = parse_time(signal["expires_at"])

        if candle_time <= signal_time:
            return events

        previous_candle = signal.get("last_candle_time")

        if previous_candle:
            if candle_time <= parse_time(previous_candle):
                return events

        direction = signal["direction"]

        # Entry has not been reached yet.
        if signal["status"] == "PENDING_ENTRY":

            if candle_time >= expires_at:
                db.execute("""
                    UPDATE tracked_signals
                    SET status = 'EXPIRED',
                        result = 'ENTRY_NOT_REACHED',
                        exit_time = ?,
                        last_candle_time = ?
                    WHERE id = ?
                """, (
                    candle_time.isoformat(),
                    candle_time.isoformat(),
                    signal_id,
                ))

                if save_event(
                    db, signal_id, "EXPIRED",
                    candle_time
                ):
                    events.append({
                        "type": "EXPIRED",
                        "signal": signal,
                    })

                return events

            if direction == "LONG":
                entry_reached = high >= signal["entry"]
            else:
                entry_reached = low <= signal["entry"]

            db.execute("""
                UPDATE tracked_signals
                SET last_candle_time = ?
                WHERE id = ?
            """, (candle_time.isoformat(), signal_id))

            if not entry_reached:
                return events

            db.execute("""
                UPDATE tracked_signals
                SET status = 'ACTIVE',
                    entry_time = ?
                WHERE id = ?
            """, (candle_time.isoformat(), signal_id))

            if save_event(
                db, signal_id, "ENTRY_REACHED",
                candle_time, signal["entry"]
            ):
                events.append({
                    "type": "ENTRY_REACHED",
                    "signal": signal,
                })

            # Do not evaluate TP/SL in the entry candle.
            return events

        # Signal is active.
        if direction == "LONG":
            stop_hit = low <= signal["stop_loss"]
            target_checks = [
                high >= signal["tp1"],
                high >= signal["tp2"],
                high >= signal["tp3"],
            ]
        else:
            stop_hit = high >= signal["stop_loss"]
            target_checks = [
                low <= signal["tp1"],
                low <= signal["tp2"],
                low <= signal["tp3"],
            ]

        db.execute("""
            UPDATE tracked_signals
            SET last_candle_time = ?
            WHERE id = ?
        """, (candle_time.isoformat(), signal_id))

        # Conservative assumption if SL and target
        # occur inside the same candle.
        if stop_hit:
            db.execute("""
                UPDATE tracked_signals
                SET status = 'CLOSED',
                    result = 'STOP_LOSS',
                    exit_price = ?,
                    exit_time = ?
                WHERE id = ?
            """, (
                signal["stop_loss"],
                candle_time.isoformat(),
                signal_id,
            ))

            if save_event(
                db, signal_id, "STOP_LOSS",
                candle_time, signal["stop_loss"]
            ):
                events.append({
                    "type": "STOP_LOSS",
                    "signal": signal,
                })

            return events

        for index, target_hit in enumerate(
            target_checks, start=1
        ):
            column = f"tp{index}_hit"

            if target_hit and not signal[column]:
                target_price = signal[f"tp{index}"]

                db.execute(f"""
                    UPDATE tracked_signals
                    SET {column} = 1
                    WHERE id = ?
                """, (signal_id,))

                if save_event(
                    db,
                    signal_id,
                    f"TP{index}",
                    candle_time,
                    target_price,
                ):
                    events.append({
                        "type": f"TP{index}",
                        "signal": signal,
                    })

                signal[column] = 1

        if signal["tp3_hit"]:
            db.execute("""
                UPDATE tracked_signals
                SET status = 'CLOSED',
                    result = 'TP3',
                    exit_price = ?,
                    exit_time = ?
                WHERE id = ?
            """, (
                signal["tp3"],
                candle_time.isoformat(),
                signal_id,
            ))

        return events


def get_performance(market=None):
    with get_connection() as db:
        if market:
            market_filter = "AND market = ?"
            params = (market.upper(),)
        else:
            market_filter = ""
            params = ()

        closed = db.execute(f"""
            SELECT * FROM tracked_signals
            WHERE status = 'CLOSED' {market_filter}
        """, params).fetchall()

        expired = db.execute(f"""
            SELECT COUNT(*) AS total
            FROM tracked_signals
            WHERE status = 'EXPIRED' {market_filter}
        """, params).fetchone()["total"]

        opened = db.execute(f"""
            SELECT COUNT(*) AS total
            FROM tracked_signals
            WHERE status IN ('PENDING_ENTRY', 'ACTIVE')
            {market_filter}
        """, params).fetchone()["total"]

    rows = [dict(row) for row in closed]

    wins = sum(1 for row in rows if row["result"] == "TP3")
    losses = sum(1 for row in rows if row["result"] == "STOP_LOSS")

    return {
        "closed": len(rows),
        "tp3": wins,
        "stop_loss": losses,
        "expired": expired,
        "open": opened,
        "win_rate": round(
            wins / len(rows) * 100, 2
        ) if rows else 0,
    }


initialize_tracker()
