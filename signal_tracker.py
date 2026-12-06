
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
                exit_time TEXT,
                exit_price REAL,
                result TEXT,
                created_at TEXT NOT NULL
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
        existing = db.execute(
            "SELECT id FROM tracked_signals WHERE signal_key = ?",
            (signal_key,)
        ).fetchone()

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

        # Never evaluate candles from before the signal.
        if candle_time <= signal_time:
            return events

        direction = signal["direction"]

        # Waiting for entry.
        if signal["status"] == "PENDING_ENTRY":

            if candle_time >= expires_at:
                db.execute("""
                    UPDATE tracked_signals
                    SET status = 'EXPIRED',
                        result = 'ENTRY_NOT_REACHED',
                        exit_time = ?
                    WHERE id = ?
                """, (candle_time.isoformat(), signal_id))

                events.append({
                    "type": "EXPIRED",
                    "signal": signal,
                })
                return events

            if direction == "LONG":
                entry_reached = high >= signal["entry"]
            else:
                entry_reached = low <= signal["entry"]

            if not entry_reached:
                return events

            db.execute("""
                UPDATE tracked_signals
                SET status = 'ACTIVE',
                    entry_time = ?
                WHERE id = ?
            """, (candle_time.isoformat(), signal_id))

            events.append({
                "type": "ENTRY_REACHED",
                "signal": signal,
            })

            # Do not evaluate TP/SL in the same candle:
            # OHLC data cannot establish the intrabar sequence.
            return events

        # Active signal: evaluate stop and targets.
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

        # Conservative rule when stop and target overlap.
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

            events.append({
                "type": "STOP_LOSS",
                "signal": signal,
            })
            return events

        for index, target in enumerate(target_checks, start=1):
            column = f"tp{index}_hit"

            if target and not signal[column]:
                db.execute(f"""
                    UPDATE tracked_signals
                    SET {column} = 1
                    WHERE id = ?
                """, (signal_id,))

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
        query = """
            SELECT * FROM tracked_signals
            WHERE status = 'CLOSED'
        """
        params = ()

        if market:
            query += " AND market = ?"
            params = (market.upper(),)

        closed = db.execute(query, params).fetchall()

        open_count = db.execute("""
            SELECT COUNT(*) AS total
            FROM tracked_signals
            WHERE status IN ('PENDING_ENTRY', 'ACTIVE')
        """).fetchone()["total"]

        expired = db.execute("""
            SELECT COUNT(*) AS total
            FROM tracked_signals
            WHERE status = 'EXPIRED'
        """).fetchone()["total"]

    if market:
        with get_connection() as db:
            open_count = db.execute("""
                SELECT COUNT(*) AS total
                FROM tracked_signals
                WHERE status IN ('PENDING_ENTRY', 'ACTIVE')
                AND market = ?
            """, (market.upper(),)).fetchone()["total"]

            expired = db.execute("""
                SELECT COUNT(*) AS total
                FROM tracked_signals
                WHERE status = 'EXPIRED'
                AND market = ?
            """, (market.upper(),)).fetchone()["total"]

    rows = [dict(row) for row in closed]

    wins = sum(1 for row in rows if row["result"] == "TP3")
    losses = sum(1 for row in rows if row["result"] == "STOP_LOSS")

    return {
        "closed": len(rows),
        "tp3": wins,
        "stop_loss": losses,
        "expired": expired,
        "open": open_count,
        "win_rate": round(
            wins / len(rows) * 100, 2
        ) if rows else 0,
    }


initialize_tracker()
