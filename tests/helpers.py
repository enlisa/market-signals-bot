import os
import sqlite3

import numpy as np
import pandas as pd


def make_1m(n=15000, seed=0, drift=0.00002, vol=0.0004, base=100.0,
            end=None, volume=100.0):
    """Synthetic closed 1m OHLCV candles ending one minute ago."""
    rng = np.random.default_rng(seed)
    # TEST_CLOCK_SHIFT_MIN moves the data back in time so the suite can be
    # run at every minute-of-quarter-hour alignment (default 0).
    shift = int(os.environ.get("TEST_CLOCK_SHIFT_MIN", "0"))
    # TEST_PINNED_NOW (set once per test by conftest) keeps the candle clock
    # identical across repeated calls inside one test; without it a test that
    # builds the same data twice could straddle a minute boundary and fail
    # intermittently.
    pinned = os.environ.get("TEST_PINNED_NOW")
    now = pd.Timestamp(pinned) if pinned else pd.Timestamp.now(tz="UTC")
    end = end or (now.floor("min") - pd.Timedelta(minutes=1 + shift))
    idx = pd.date_range(end=end, periods=n, freq="1min")
    returns = rng.normal(drift, vol, n)
    close = base * np.exp(np.cumsum(returns))
    open_ = np.concatenate(([base], close[:-1]))
    spread = np.abs(rng.normal(0, vol / 2, n)) * close
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    vols = volume * (1 + np.abs(rng.normal(0, 0.5, n)))
    return pd.DataFrame({
        "open_time": idx, "open": open_, "high": high,
        "low": low, "close": close, "volume": vols,
    })


def resample(df, minutes):
    d = df.copy()
    d["bucket"] = d["open_time"].dt.floor(f"{minutes}min")
    g = d.groupby("bucket", sort=True).agg(
        open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"),
        volume=("volume", "sum"), n=("open", "count"),
    ).reset_index().rename(columns={"bucket": "open_time"})
    g = g[g["n"] == minutes].drop(columns="n")
    return g.reset_index(drop=True)


def frame_for(interval, base_1m):
    minutes = {"1m": 1, "5m": 5, "15m": 15}[interval]
    return base_1m.copy() if minutes == 1 else resample(base_1m, minutes)


def sample_signal(symbol="BTCUSDT", direction="LONG", entry=100.0,
                  risk=1.0, candle="2026-12-08T10:00:00+00:00",
                  score=85):
    sign = 1 if direction == "LONG" else -1
    return {
        "symbol": symbol, "direction": direction, "entry": entry,
        "stop_loss": entry - sign * risk,
        "tp1": entry + sign * 2 * risk,
        "tp2": entry + sign * 3 * risk,
        "tp3": entry + sign * 4 * risk,
        "signal_candle_time": candle,
        "time": "2026-12-08T10:00:30+00:00",
        "quality_score": score,
        "score_breakdown": {"trend": 25},
    }


# ---------------------------------------------------------------
# LEGACY DATABASE FIXTURES (layout inferred from the production error)
# ---------------------------------------------------------------

LEGACY_TRACKED = """
CREATE TABLE tracked_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_key TEXT UNIQUE,
    symbol TEXT NOT NULL, market TEXT NOT NULL, direction TEXT NOT NULL,
    entry REAL NOT NULL, stop_loss REAL NOT NULL,
    tp1 REAL NOT NULL, tp2 REAL NOT NULL, tp3 REAL NOT NULL,
    signal_time TEXT NOT NULL, expires_at TEXT, entry_time TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING_ENTRY',
    tp1_hit INTEGER NOT NULL DEFAULT 0, tp2_hit INTEGER NOT NULL DEFAULT 0,
    tp3_hit INTEGER NOT NULL DEFAULT 0, last_candle_time TEXT,
    exit_time TEXT, exit_price REAL, result TEXT,
    created_at TEXT NOT NULL, quality_score REAL, score_breakdown TEXT
)
"""

LEGACY_EVENTS = """
CREATE TABLE signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER NOT NULL, event_type TEXT NOT NULL,
    event_time TEXT NOT NULL,
    UNIQUE(signal_id, event_type)
)
"""

SUBSCRIBERS = """
CREATE TABLE subscribers (
    chat_id INTEGER PRIMARY KEY, created_at TEXT NOT NULL
)
"""


def build_legacy_db(path, events_sql=LEGACY_EVENTS, with_open=False,
                    event_prices=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute(LEGACY_TRACKED)
    con.execute(events_sql)
    con.execute(SUBSCRIBERS)
    rows = [
        ("k1", "BTCUSDT", "CRYPTO", "LONG", 100, 99, 102, 103, 104,
         "2026-12-01T10:00:00+00:00", "2026-12-01T10:15:00+00:00",
         "2026-12-01T10:00:01+00:00", "CLOSED", 1, 1, 1, None,
         "2026-12-01T11:00:00+00:00", 104, "TP3",
         "2026-12-01T10:00:00+00:00", 85, '{"trend": 25}'),
        ("k2", "ETHUSDT", "CRYPTO", "SHORT", 50, 51, 48, 47, 46,
         "2026-12-02T10:00:00+00:00", "2026-12-02T10:15:00+00:00",
         "2026-12-02T10:00:01+00:00", "CLOSED", 1, 0, 0, None,
         "2026-12-02T10:30:00+00:00", 51, "SL",
         "2026-12-02T10:00:00+00:00", 82, None),
        ("k3", "EUR/USD", "FOREX", "LONG", 1.1, 1.09, 1.12, 1.13, 1.14,
         "2026-12-03T10:00:00+00:00", "2026-12-03T10:15:00+00:00",
         None, "EXPIRED", 0, 0, 0, None,
         "2026-12-03T10:20:00+00:00", None, "EXPIRED",
         "2026-12-03T10:00:00+00:00", 81, None),
    ]
    if with_open:
        rows.append(
            ("k4", "SOLUSDT", "CRYPTO", "LONG", 10, 9, 12, 13, 14,
             "2026-12-08T09:00:00+00:00", "2026-12-08T09:15:00+00:00",
             "2026-12-08T09:00:01+00:00", "ACTIVE", 0, 0, 0, None,
             None, None, None,
             "2026-12-08T09:00:00+00:00", 90, None))
    con.executemany(
        "INSERT INTO tracked_signals (signal_key, symbol, market, "
        "direction, entry, stop_loss, tp1, tp2, tp3, signal_time, "
        "expires_at, entry_time, status, tp1_hit, tp2_hit, tp3_hit, "
        "last_candle_time, exit_time, exit_price, result, created_at, "
        "quality_score, score_breakdown) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    events = [(1, "ENTRY", "2026-12-01T10:00:01+00:00"),
              (1, "TP3", "2026-12-01T11:00:00+00:00"),
              (2, "ENTRY", "2026-12-02T10:00:01+00:00"),
              (2, "SL", "2026-12-02T10:30:00+00:00")]
    if event_prices is None:
        con.executemany(
            "INSERT INTO signal_events (signal_id, event_type, event_time) "
            "VALUES (?,?,?)", events)
    else:
        # Older production layout: the price lives in `event_price`.
        con.executemany(
            "INSERT INTO signal_events "
            "(signal_id, event_type, event_time, event_price) "
            "VALUES (?,?,?,?)",
            [e + (p,) for e, p in zip(events, event_prices)])
    con.executemany("INSERT INTO subscribers VALUES (?,?)",
                    [(111, "2026-11-01 10:00:00"),
                     (222, "2026-11-02 10:00:00")])
    con.commit()
    con.close()


def dump_all(path):
    """Full content of every table, for before/after comparison."""
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    out = {}
    for (name,) in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        out[name] = [dict(r) for r in con.execute(
            f"SELECT * FROM {name} ORDER BY 1")]
    con.close()
    return out


# The layout reported by the Railway error: signal_events carries
# `event_price` (older name of `price`).
EVENT_PRICE_EVENTS = """
CREATE TABLE signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER NOT NULL, event_type TEXT NOT NULL,
    event_time TEXT NOT NULL, event_price REAL,
    UNIQUE(signal_id, event_type)
)
"""
EVENT_PRICE_NOT_NULL_EVENTS = EVENT_PRICE_EVENTS.replace(
    "event_price REAL,", "event_price REAL NOT NULL,")
EVENT_PRICES = [100.0, 104.0, 50.0, 51.0]
