
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

DB_PATH = Path(__file__).resolve().parent / "signals.db"


def get_connection():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_tracker():
    with get_connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry REAL NOT NULL,
                stop_loss REAL NOT NULL,
                tp1 REAL NOT NULL,
                tp2 REAL NOT NULL,
                tp3 REAL NOT NULL,
                signal_time TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                tp1_hit INTEGER DEFAULT 0,
                tp2_hit INTEGER DEFAULT 0,
                tp3_hit INTEGER DEFAULT 0,
                exit_time TEXT,
                exit_price REAL,
                result TEXT,
                created_at TEXT NOT NULL
            )
        """)


def register_signal(signal, market="CRYPTO"):
    required = [
        "symbol",
        "direction",
        "entry",
        "stop_loss",
        "tp1",
        "tp2",
        "tp3",
    ]

    for field in required:
        if field not in signal or signal[field] is None:
            raise ValueError(f"Missing signal field: {field}")

    direction = str(signal["direction"]).upper()

    if direction not in ("LONG", "SHORT"):
        raise ValueError("Direction must be LONG or SHORT")

    entry = float(signal["entry"])
    stop = float(signal["stop_loss"])
    tp1 = float(signal["tp1"])
    tp2 = float(signal["tp2"])
    tp3 = float(signal["tp3"])

    if min(entry, stop, tp1, tp2, tp3) <= 0:
        raise ValueError("Prices must be positive")

    if direction == "LONG":
        if not (stop < entry < tp1 < tp2 < tp3):
            raise ValueError("Invalid LONG price levels")
    else:
        if not (stop > entry > tp1 > tp2 > tp3):
            raise ValueError("Invalid SHORT price levels")

    now = datetime.now(timezone.utc).isoformat()

    signal_time = signal.get("time") or now

    with get_connection() as db:
        cursor = db.execute("""
            INSERT INTO signals (
                symbol, market, direction,
                entry, stop_loss, tp1, tp2, tp3,
                signal_time, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
        """, (
            signal["symbol"],
            market.upper(),
            direction,
            entry,
            stop,
            tp1,
            tp2,
            tp3,
            str(signal_time),
            now,
        ))

        return cursor.lastrowid


def get_open_signals(market=None):
    with get_connection() as db:
        if market:
            rows = db.execute("""
                SELECT * FROM signals
                WHERE status = 'OPEN' AND market = ?
                ORDER BY id
            """, (market.upper(),)).fetchall()
        else:
            rows = db.execute("""
                SELECT * FROM signals
                WHERE status = 'OPEN'
                ORDER BY id
            """).fetchall()

    return [dict(row) for row in rows]


def update_signal(signal_id, high, low, candle_time=None):
    high = float(high)
    low = float(low)

    if high < low:
        raise ValueError("Candle high cannot be below low")

    with get_connection() as db:
        row = db.execute("""
            SELECT * FROM signals
            WHERE id = ? AND status = 'OPEN'
        """, (signal_id,)).fetchone()

        if row is None:
            return None

        signal = dict(row)
        direction = signal["direction"]

        if direction == "LONG":
            stop_hit = low <= signal["stop_loss"]
            targets = [
                high >= signal["tp1"],
                high >= signal["tp2"],
                high >= signal["tp3"],
            ]
        else:
            stop_hit = high >= signal["stop_loss"]
            targets = [
                low <= signal["tp1"],
                low <= signal["tp2"],
                low <= signal["tp3"],
            ]

        # Conservative handling when stop and target occur
        # within the same candle: assume stop was hit first.
        if stop_hit:
            result = "STOP_LOSS"
            status = "CLOSED"
            exit_price = signal["stop_loss"]
        else:
            tp1_hit = bool(signal["tp1_hit"] or targets[0])
            tp2_hit = bool(signal["tp2_hit"] or targets[1])
            tp3_hit = bool(signal["tp3_hit"] or targets[2])

            db.execute("""
                UPDATE signals
                SET tp1_hit = ?, tp2_hit = ?, tp3_hit = ?
                WHERE id = ?
            """, (
                int(tp1_hit),
                int(tp2_hit),
                int(tp3_hit),
                signal_id,
            ))

            if tp3_hit:
                result = "TP3"
                status = "CLOSED"
                exit_price = signal["tp3"]
            else:
                return {
                    "id": signal_id,
                    "status": "OPEN",
                    "tp1_hit": tp1_hit,
                    "tp2_hit": tp2_hit,
                    "tp3_hit": tp3_hit,
                }

        now = candle_time or datetime.now(timezone.utc).isoformat()

        db.execute("""
            UPDATE signals
            SET status = ?,
                result = ?,
                exit_price = ?,
                exit_time = ?
            WHERE id = ?
        """, (
            status,
            result,
            exit_price,
            str(now),
            signal_id,
        ))

        return {
            "id": signal_id,
            "status": status,
            "result": result,
            "exit_price": exit_price,
        }


def get_performance(market=None):
    with get_connection() as db:
        if market:
            rows = db.execute("""
                SELECT * FROM signals
                WHERE status = 'CLOSED' AND market = ?
            """, (market.upper(),)).fetchall()
        else:
            rows = db.execute("""
                SELECT * FROM signals
                WHERE status = 'CLOSED'
            """).fetchall()

    closed = [dict(row) for row in rows]

    total = len(closed)
    wins = sum(
        1 for row in closed
        if row["result"] in ("TP1", "TP2", "TP3")
    )
    losses = sum(
        1 for row in closed
        if row["result"] == "STOP_LOSS"
    )

    return {
        "total_closed": total,
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / total * 100, 2) if total else 0,
        "open_signals": len(get_open_signals(market)),
    }


initialize_tracker()
