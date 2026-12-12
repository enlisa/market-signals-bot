"""
Shadow Signal Ledger (internal research only).

Records every VALID candidate (one that passed the entry gate) BEFORE the
public score threshold rejects it, together with context from the research
engines. It is write-only research data:

  * nothing here is ever sent to Telegram;
  * nothing here changes a public signal decision;
  * any failure is swallowed (logged) so scanning is never affected;
  * the table is additive and created lazily with CREATE TABLE IF NOT
    EXISTS (no schema migration, older code ignores it), exactly like
    `user_activity`.

SL/TP are computed with the SAME formulas and constants as the live
engines (ATR_MULTIPLIER, TP1_R..TP3_R). The score is the live legacy score.
"""

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import config
import db
import cost_model
import entry_quality
import exposure_filter
import market_regime
import market_structure
import sqlite_readonly

logger = logging.getLogger(__name__)

TABLE = "shadow_candidates"

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS shadow_candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_key TEXT NOT NULL UNIQUE,
        recorded_at TEXT NOT NULL,
        signal_time TEXT NOT NULL,
        market TEXT NOT NULL,
        symbol TEXT NOT NULL,
        direction TEXT NOT NULL,
        entry REAL NOT NULL,
        stop_loss REAL NOT NULL,
        tp1 REAL NOT NULL,
        tp2 REAL NOT NULL,
        tp3 REAL NOT NULL,
        risk_distance REAL NOT NULL,
        legacy_score REAL,
        score_breakdown TEXT,
        score_passed INTEGER NOT NULL,
        rejection_reason TEXT,
        regime TEXT,
        regime_detail TEXT,
        structure TEXT,
        entry_quality TEXT,
        exposure TEXT,
        costs TEXT,
        strategy_version TEXT NOT NULL,
        module_version INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_shadow_time "
    "ON shadow_candidates(signal_time)",
    "CREATE INDEX IF NOT EXISTS idx_shadow_symbol "
    "ON shadow_candidates(market, symbol)",
)

# Recent closes per (market, symbol), kept only in memory, used to MEASURE
# correlation between candidates seen in the same scan window.
_CLOSES = {}
_CLOSES_KEEP = 200


def clear_cache():
    """Forget the in-process candle cache (what a restart does)."""
    _CLOSES.clear()


def _now():
    return datetime.now(timezone.utc)


def _json(value):
    return json.dumps(value, default=str, sort_keys=True)


def ensure_table(conn):
    # One statement at a time: executescript would COMMIT inside a
    # transaction.
    for statement in _DDL:
        conn.execute(statement)


def make_candidate_key(market, symbol, direction, candle_time):
    return "|".join((
        "SHADOW", str(market).upper(), str(symbol).upper(),
        str(direction).upper(), str(candle_time),
    ))


def build_levels(direction, price, atr):
    """SL/TP with the live formulas (signal_engine.py:500-512)."""
    risk = float(atr) * config.ATR_MULTIPLIER
    sign = 1 if str(direction).upper() == "LONG" else -1
    return {
        "risk_distance": risk,
        "stop_loss": price - sign * risk,
        "tp1": price + sign * risk * config.TP1_R,
        "tp2": price + sign * risk * config.TP2_R,
        "tp3": price + sign * risk * config.TP3_R,
    }


def _remember_closes(market, symbol, frame):
    try:
        _CLOSES[(str(market).upper(), str(symbol))] = (
            frame[["open_time", "close"]].tail(_CLOSES_KEEP).copy()
        )
    except Exception:
        pass


def _recent_peers(conn, market, symbol, now):
    since = (
        now - timedelta(minutes=config.CORRELATION_WINDOW_MINUTES)
    ).isoformat()
    rows = conn.execute(
        "SELECT symbol, direction FROM shadow_candidates "
        "WHERE market = ? AND symbol <> ? AND recorded_at >= ? "
        "GROUP BY symbol, direction",
        (str(market).upper(), str(symbol), since),
    ).fetchall()
    return [dict(row) for row in rows]


def _exposure_context(conn, market, symbol, direction, now):
    me = {"symbol": symbol, "direction": direction}
    mine = _CLOSES.get((str(market).upper(), str(symbol)))
    peers = []

    for peer in _recent_peers(conn, market, symbol, now):
        theirs = _CLOSES.get((str(market).upper(), peer["symbol"]))
        peers.append(
            exposure_filter.assess_pair(me, peer, mine, theirs)
        )

    correlated = [p for p in peers if p["status"] == "CORRELATED"]
    return {
        "threshold": config.CORRELATION_THRESHOLD,
        "peers": peers,
        "correlated_with": [p["symbol"] for p in correlated],
        "independent": not correlated,
        "mode": "SHADOW_ONLY_NOTHING_BLOCKED",
    }


def build_record(
    market, symbol, direction, price, atr, quality, frames,
    candle_time, min_score, spread_price=None, now=None,
):
    """Pure construction of one ledger row (no database access)."""
    now = now or _now()
    levels = build_levels(direction, float(price), float(atr))
    score = quality.get("score")
    passed = score is not None and score >= min_score
    reason = (
        None if passed
        else f"SCORE_BELOW_THRESHOLD ({score} < {min_score})"
    )

    regime = market_regime.classify_regime(frames.get("15m"))
    structure = market_structure.analyze_structure(frames.get("15m"))
    entry = entry_quality.assess_entry(frames.get("1m"), direction)
    kwargs = {}

    if str(market).upper() == "CRYPTO" and spread_price is not None:
        kwargs["spread_price"] = spread_price

    costs = cost_model.candidate_cost(
        market, symbol, price, levels["risk_distance"], **kwargs
    )

    return {
        "candidate_key": make_candidate_key(
            market, symbol, direction, candle_time
        ),
        "recorded_at": now.isoformat(),
        "signal_time": str(candle_time),
        "market": str(market).upper(),
        "symbol": symbol,
        "direction": str(direction).upper(),
        "entry": float(price),
        "legacy_score": score,
        "score_breakdown": quality.get("score_breakdown"),
        "score_passed": 1 if passed else 0,
        "rejection_reason": reason,
        "regime": regime["regime"],
        "regime_detail": {**regime, "timeframe": "15m"},
        "structure": {**structure, "timeframe": "15m"},
        "entry_quality": {**entry, "timeframe": "1m"},
        "costs": costs,
        "strategy_version": config.SHADOW_STRATEGY_VERSION,
        "module_version": config.SHADOW_MODULE_VERSION,
        **levels,
    }


def insert(record, exposure_fn=None):
    """Insert one row. Returns True when a NEW row was written."""
    db.ensure_ready()
    now = datetime.fromisoformat(record["recorded_at"])

    with db.transaction() as conn:
        ensure_table(conn)
        context = (
            exposure_fn(conn, now) if exposure_fn
            else record.get("exposure")
        )
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO shadow_candidates (
                candidate_key, recorded_at, signal_time, market, symbol,
                direction, entry, stop_loss, tp1, tp2, tp3,
                risk_distance, legacy_score, score_breakdown,
                score_passed, rejection_reason, regime, regime_detail,
                structure, entry_quality, exposure, costs,
                strategy_version, module_version
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                record["candidate_key"], record["recorded_at"],
                record["signal_time"], record["market"], record["symbol"],
                record["direction"], record["entry"],
                record["stop_loss"], record["tp1"], record["tp2"],
                record["tp3"], record["risk_distance"],
                record["legacy_score"],
                _json(record["score_breakdown"]),
                record["score_passed"], record["rejection_reason"],
                record["regime"], _json(record["regime_detail"]),
                _json(record["structure"]),
                _json(record["entry_quality"]),
                _json(context), _json(record["costs"]),
                record["strategy_version"], record["module_version"],
            ),
        )
        return cursor.rowcount == 1


def observe_candidate(
    market, symbol, direction, price, atr, quality, frames,
    candle_time, min_score=None, spread_price=None,
):
    """
    Engine hook. NEVER raises and NEVER alters the caller's result.
    Returns True when a new row was recorded, otherwise False.
    """
    if not config.SHADOW_ENABLED:
        return False

    try:
        min_score = config.MIN_SCORE if min_score is None else min_score
        record = build_record(
            market, symbol, direction, price, atr, quality, frames,
            candle_time, min_score, spread_price,
        )

        if frames.get("5m") is not None:
            _remember_closes(market, symbol, frames["5m"])

        return insert(
            record,
            lambda conn, now: _exposure_context(
                conn, market, symbol, direction, now
            ),
        )
    except Exception:
        logger.exception("Shadow ledger failed (ignored)")
        return False


# ---------------------------------------------------------------------
# Read-only verification: how many rows does the ledger hold?
# ---------------------------------------------------------------------

REPORT_INTERVAL_SECONDS = 3600
_report_lock = threading.Lock()
_report_state = {"count": None, "logged_at": None, "seen": False}


def count_rows(path=None):
    """
    Number of rows in shadow_candidates, or None when the database cannot be
    read. STRICTLY READ-ONLY: SQLite URI mode=ro (percent-encoded path, the
    opened file verified) plus query_only. It never creates the table, never
    migrates and never touches a row; the database file stays byte-identical.
    As with any SQLite connection to a WAL database, SQLite may create its own
    empty -wal/-shm sidecar files while it is open. A missing table counts
    as 0.
    """
    try:
        target = Path(path) if path else db.get_db_path()

        if not target.exists():
            return None

        conn = sqlite3.connect(
            sqlite_readonly.readonly_uri(target), uri=True, timeout=5)

        try:
            conn.execute("PRAGMA query_only=ON")
            sqlite_readonly.verify_opened(conn, target)
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (TABLE,),
            ).fetchone()

            if not exists:
                return 0

            return int(conn.execute(
                f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])
        finally:
            conn.close()
    except Exception:
        return None


def report_row_count(log=None, clock=time.monotonic,
                     interval=REPORT_INTERVAL_SECONDS):
    """
    Log ONE line with the ledger row count: only a number, never any
    candidate data. Written when the count changes and at least once per
    interval. Does nothing (and reads nothing) when the ledger is disabled.
    Never raises. Returns True when a line was logged.
    """
    if not config.SHADOW_ENABLED:
        return False

    try:
        log = log or logger
        count = count_rows()
        now = clock()

        with _report_lock:
            state = _report_state
            changed = (not state["seen"]) or count != state["count"]
            due = (
                state["logged_at"] is None
                or now - state["logged_at"] >= interval
            )

            if not (changed or due):
                return False

            state.update(count=count, logged_at=now, seen=True)

        log.info(
            "Shadow ledger rows: %s (read-only count of shadow_candidates; "
            "logged when it changes, at least hourly)",
            "unavailable" if count is None else count,
        )
        return True
    except Exception:
        return False


def reset_report_state():
    with _report_lock:
        _report_state.update(count=None, logged_at=None, seen=False)


# ---------------------------------------------------------------------
# Read side (internal use and tests only; no Telegram command)
# ---------------------------------------------------------------------

_JSON_COLUMNS = (
    "score_breakdown", "regime_detail", "structure",
    "entry_quality", "exposure", "costs",
)


def list_recent(limit=50):
    db.ensure_ready()

    with db.transaction() as conn:
        ensure_table(conn)
        rows = conn.execute(
            "SELECT * FROM shadow_candidates ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()

    result = []

    for row in rows:
        item = dict(row)

        for column in _JSON_COLUMNS:
            if item.get(column):
                item[column] = json.loads(item[column])

        result.append(item)

    return result


def count():
    db.ensure_ready()

    with db.transaction() as conn:
        ensure_table(conn)
        return conn.execute(
            "SELECT COUNT(*) FROM shadow_candidates"
        ).fetchone()[0]
