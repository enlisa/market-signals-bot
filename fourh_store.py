"""
Persistence, lifecycle and reporting for the 4H PAPER strategy.

Everything lives in its OWN tables (`fourh_signals`, `fourh_scan_log`),
created lazily with CREATE TABLE IF NOT EXISTS. The existing
`tracked_signals` / `signal_events` tables, their migrations, dashboards
and the Quality Score bands are never read or written here, so 4H results
can never mix with the 1m/5m/15m history.

PAPER ONLY. Nothing here places an order.
"""

import json
import logging
import math

import pandas as pd

import config
import db
import fourh_strategy as strat

logger = logging.getLogger("MarketScope.FourH")

SCHEMA = """
CREATE TABLE IF NOT EXISTS fourh_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_key TEXT NOT NULL UNIQUE,
    strategy TEXT NOT NULL,
    market TEXT NOT NULL,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    entry REAL NOT NULL,
    stop_loss REAL NOT NULL,
    tp1 REAL NOT NULL,
    tp2 REAL NOT NULL,
    risk_distance REAL NOT NULL,
    atr REAL,
    estimated_cost_r REAL,
    conditions TEXT,
    signal_candle_open TEXT NOT NULL,
    signal_candle_close TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    tp1_hit INTEGER NOT NULL DEFAULT 0,
    candles_held INTEGER NOT NULL DEFAULT 0,
    last_candle_open TEXT,
    result TEXT,
    exit_price REAL,
    exit_time TEXT,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    gross_r REAL,
    cost_r REAL,
    net_r REAL
);
CREATE INDEX IF NOT EXISTS idx_fourh_market_symbol
    ON fourh_signals(market, symbol);
CREATE UNIQUE INDEX IF NOT EXISTS idx_fourh_one_active
    ON fourh_signals(market, symbol) WHERE status = 'ACTIVE';
CREATE TABLE IF NOT EXISTS fourh_scan_log (
    market TEXT NOT NULL,
    candle_open TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    signals INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (market, candle_open)
);
"""


class Rejected(Exception):
    """A 4H signal was refused by a duplicate or limit rule."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _now():
    return pd.Timestamp.now(tz="UTC")


def _iso(value):
    stamp = pd.Timestamp(value)

    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")

    return stamp.tz_convert("UTC").isoformat()


def ensure_tables(conn):
    # One statement at a time: executescript() would COMMIT the caller's
    # open transaction.
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def make_key(signal):
    return "|".join([
        strat.STRATEGY_NAME,
        signal["market"],
        signal["symbol"],
        signal["direction"],
        _iso(signal["signal_candle_open"]),
    ])


# =========================================================
# SCAN LOG (one evaluation per closed 4H candle and market)
# =========================================================

def already_scanned(market, candle_open):
    db.ensure_ready()

    with db.connection() as conn:
        ensure_tables(conn)

        return conn.execute(
            "SELECT 1 FROM fourh_scan_log "
            "WHERE market = ? AND candle_open = ?",
            (market, _iso(candle_open)),
        ).fetchone() is not None


def mark_scanned(market, candle_open, signals):
    db.ensure_ready()

    with db.transaction() as conn:
        ensure_tables(conn)
        conn.execute(
            "INSERT OR REPLACE INTO fourh_scan_log "
            "(market, candle_open, scanned_at, signals) "
            "VALUES (?, ?, ?, ?)",
            (market, _iso(candle_open), _iso(_now()), int(signals)),
        )


# =========================================================
# REGISTRATION
# =========================================================

def register(signal, now=None):
    """
    Store a new ACTIVE 4H paper signal. Returns (id, created).
    Raises Rejected for: open_signal_exists, max_open_reached, cooldown,
    opposite_lockout. An identical key returns (existing_id, False).
    """
    db.ensure_ready()

    market = signal["market"]
    symbol = signal["symbol"]
    key = make_key(signal)
    now = pd.Timestamp(now) if now is not None else _now()

    with db.transaction() as conn:
        ensure_tables(conn)

        existing = conn.execute(
            "SELECT id FROM fourh_signals WHERE signal_key = ?", (key,)
        ).fetchone()

        if existing:
            return existing["id"], False

        if conn.execute(
            "SELECT 1 FROM fourh_signals "
            "WHERE market = ? AND symbol = ? AND status = 'ACTIVE'",
            (market, symbol),
        ).fetchone():
            raise Rejected("open_signal_exists")

        open_count = conn.execute(
            "SELECT COUNT(*) FROM fourh_signals "
            "WHERE market = ? AND status = 'ACTIVE'",
            (market,),
        ).fetchone()[0]

        if open_count >= config.FOURH_MAX_OPEN_PER_MARKET:
            raise Rejected("max_open_reached")

        last = conn.execute(
            "SELECT direction, exit_time FROM fourh_signals "
            "WHERE market = ? AND symbol = ? AND status = 'CLOSED' "
            "AND exit_time IS NOT NULL ORDER BY exit_time DESC LIMIT 1",
            (market, symbol),
        ).fetchone()

        if last:
            same = last["direction"] == signal["direction"]
            candles = config.FOURH_COOLDOWN_CANDLES * (1 if same else 2)

            if now < strat.cooldown_until(last["exit_time"], candles):
                raise Rejected("cooldown" if same else "opposite_lockout")

        cursor = conn.execute(
            """
            INSERT INTO fourh_signals (
                signal_key, strategy, market, symbol, direction,
                entry, stop_loss, tp1, tp2, risk_distance, atr,
                estimated_cost_r, conditions, signal_candle_open,
                signal_candle_close, created_at, last_candle_open
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key, strat.STRATEGY_NAME, market, symbol,
                signal["direction"], signal["entry"],
                signal["stop_loss"], signal["tp1"], signal["tp2"],
                signal["risk_distance"], signal.get("atr"),
                signal.get("estimated_cost_r"),
                json.dumps(signal.get("conditions") or {}),
                _iso(signal["signal_candle_open"]),
                _iso(signal["signal_candle_close"]),
                _iso(now),
                _iso(signal["signal_candle_open"]),
            ),
        )

        return cursor.lastrowid, True


# =========================================================
# MONITORING (closed candles only)
# =========================================================

def get_active(market=None):
    db.ensure_ready()

    with db.connection() as conn:
        ensure_tables(conn)
        query = "SELECT * FROM fourh_signals WHERE status = 'ACTIVE'"
        params = ()

        if market:
            query += " AND market = ?"
            params = (market,)

        return [dict(r) for r in conn.execute(query, params)]


def apply_candles(signal, candles, now=None):
    """
    Apply every fully closed candle after the signal's last processed
    candle, in order, and persist the result. Returns a list of event
    dicts ("TP1" and/or "CLOSE").
    """
    now = pd.Timestamp(now) if now is not None else _now()
    frame = strat.closed_only(candles, now, "4h")

    if frame is None or frame.empty:
        return []

    last_seen = pd.Timestamp(signal["last_candle_open"])
    opens = pd.to_datetime(frame["open_time"], utc=True)
    frame = frame.loc[opens > last_seen].sort_values("open_time")

    events = []
    state = dict(signal)

    for _, candle in frame.iterrows():
        outcome = strat.advance(state, candle)
        candle_open = _iso(candle["open_time"])
        state["last_candle_open"] = candle_open
        state["candles_held"] = outcome["candles_held"]
        state["tp1_hit"] = int(outcome["tp1_hit"])

        if outcome["event"] == "TP1":
            events.append({
                "type": "TP1", "signal": dict(state),
                "price": state["tp1"],
            })

        if outcome["event"] == "CLOSE":
            gross, cost, net = strat.final_r(state, outcome)
            state.update(
                status="CLOSED",
                result=outcome["result"],
                exit_price=outcome["exit_price"],
                exit_time=_iso(
                    pd.Timestamp(candle["open_time"])
                    + pd.Timedelta(hours=4)
                ),
                ambiguous=int(outcome["ambiguous"]),
                gross_r=gross, cost_r=cost, net_r=net,
            )
            events.append({
                "type": outcome["result"], "signal": dict(state),
                "price": outcome["exit_price"],
            })
            break

    db.ensure_ready()

    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE fourh_signals SET
                status = ?, tp1_hit = ?, candles_held = ?,
                last_candle_open = ?, result = ?, exit_price = ?,
                exit_time = ?, ambiguous = ?, gross_r = ?,
                cost_r = ?, net_r = ?
            WHERE id = ? AND status = 'ACTIVE'
            """,
            (
                state["status"], state["tp1_hit"],
                state["candles_held"], state["last_candle_open"],
                state.get("result"), state.get("exit_price"),
                state.get("exit_time"), state.get("ambiguous", 0),
                state.get("gross_r"), state.get("cost_r"),
                state.get("net_r"), signal["id"],
            ),
        )

    return events


# =========================================================
# PERFORMANCE (4H only)
# =========================================================

def wilson_interval(successes, total, z=1.96):
    if total <= 0:
        return None

    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = (
        z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
        / denominator
    )

    return max(0.0, centre - margin), min(1.0, centre + margin)


def _stats(rows):
    closed = [r for r in rows if r["status"] == "CLOSED"]
    active = [r for r in rows if r["status"] == "ACTIVE"]
    nets = [float(r["net_r"]) for r in closed if r["net_r"] is not None]
    grosses = [float(r["gross_r"]) for r in closed
               if r["gross_r"] is not None]
    costs = [float(r["cost_r"]) for r in closed
             if r["cost_r"] is not None]

    wins = sum(1 for n in nets if n > 0)
    profit = sum(n for n in nets if n > 0)
    loss = -sum(n for n in nets if n < 0)

    equity, peak, drawdown = 0.0, 0.0, 0.0

    for r in sorted(closed, key=lambda x: x["exit_time"] or ""):
        if r["net_r"] is None:
            continue

        equity += float(r["net_r"])
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)

    results = {}

    for r in closed:
        results[r["result"]] = results.get(r["result"], 0) + 1

    n = len(nets)
    meaningful = n >= config.MIN_SAMPLE_SIZE

    return {
        "published": len(rows),
        "active": len(active),
        "closed": len(closed),
        "results": results,
        "ambiguous": sum(1 for r in closed if r["ambiguous"]),
        "gross_r": sum(grosses),
        "cost_r": sum(costs),
        "net_r": sum(nets),
        "avg_net_r": (sum(nets) / n) if n else None,
        "win_rate": (wins / n) if (n and meaningful) else None,
        "win_rate_ci": (
            wilson_interval(wins, n) if meaningful else None
        ),
        "profit_factor": (profit / loss) if (loss > 0 and meaningful)
        else None,
        "max_drawdown_r": drawdown,
        "sample_meaningful": meaningful,
    }


def get_performance(market=None):
    """4H-only performance. Never touches tracked_signals."""
    db.ensure_ready()

    with db.connection() as conn:
        ensure_tables(conn)
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM fourh_signals ORDER BY id"
        )]

    if market:
        return _stats([r for r in rows if r["market"] == market])

    return {
        "CRYPTO": _stats([r for r in rows if r["market"] == "CRYPTO"]),
        "FOREX": _stats([r for r in rows if r["market"] == "FOREX"]),
        "ALL": _stats(rows),
    }
