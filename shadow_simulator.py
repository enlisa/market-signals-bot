"""
Shadow outcome simulator (research only).

For every candidate in `shadow_candidates` it replays the CLOSED 1m
candles that came STRICTLY AFTER the candidate's candle and records the
first valid outcome in the additive table `shadow_outcomes`.

It never touches `tracked_signals`, `signal_events` or any historical row,
sends nothing to Telegram and changes no public decision.

Rules (identical to the live tracker where one exists)
  * Entry: the recorded reference price, filled at the close of the
    signal candle (entry time = signal candle open + 1 minute), like the
    live MARKET / PAPER_REFERENCE modes. Candles that open at or before
    the signal candle are never used.
  * Only candles that were fully closed at `now` are used, and none after
    the holding deadline (signal_time + 1 min + MAX_HOLD_MINUTES).
  * Same candle touches the stop and a target: the STOP wins; targets of
    that candle are not counted (signal_tracker.update_signal).
  * Stop is never moved. R uses signal_tracker.scaled_r (equal thirds at
    TP1/TP2/TP3, remaining thirds marked at the exit price on TIMEOUT).
  * Timeout: the position is marked at the last closed candle's close.

Outcome classes
  TP3            all three targets reached                      +3.00 R
  STOP_LOSS      stop hit before any target                     -1.00 R
  BREAK_EVEN     TP1 reached, then the stop                      0.00 R
  PARTIAL_TP1    TP1 reached, then TIMEOUT                      marked
  PARTIAL_TP2    TP1 and TP2 reached, then stop or TIMEOUT      marked
  TIMEOUT        holding period ended with no target            marked
  INSUFFICIENT_DATA  a candle gap (not an expected forex weekend closure)
                 or missing data at the deadline: unknown, no R is given
  AMBIGUOUS      invalid candle data (NaN, high < low, duplicate
                 timestamps) at or before the decisive point: no R

Gross R and estimated net R are separate. net_r_est = gross_r - cost_r,
where cost_r comes from the candidate's stored cost model (ESTIMATE unless
stated otherwise). Neither is given when the outcome is unknown.

A finished outcome is immutable: a stop, TP3 or TIMEOUT cannot change when
later candles arrive, so it is stored once (INSERT OR IGNORE on a UNIQUE
candidate id). Candidates still running are simply re-simulated from
scratch on the next run, which makes restarts and duplicate jobs safe.
"""

import json
import logging
import math
from datetime import datetime, timezone

import pandas as pd

import config
import db
import signal_tracker

logger = logging.getLogger(__name__)

SIMULATOR_VERSION = 1

TP3 = "TP3"
STOP_LOSS = "STOP_LOSS"
BREAK_EVEN = "BREAK_EVEN"
PARTIAL_TP1 = "PARTIAL_TP1"
PARTIAL_TP2 = "PARTIAL_TP2"
TIMEOUT = "TIMEOUT"
INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
AMBIGUOUS = "AMBIGUOUS"

OUTCOMES = (
    TP3, STOP_LOSS, BREAK_EVEN, PARTIAL_TP1, PARTIAL_TP2, TIMEOUT,
    INSUFFICIENT_DATA, AMBIGUOUS,
)
# Outcomes that carry an R value.
PRICED = (TP3, STOP_LOSS, BREAK_EVEN, PARTIAL_TP1, PARTIAL_TP2, TIMEOUT)

ONE_MINUTE = pd.Timedelta(minutes=1)

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS shadow_outcomes (
        candidate_id INTEGER PRIMARY KEY,
        simulated_at TEXT NOT NULL,
        outcome TEXT NOT NULL,
        gross_r REAL,
        net_r_est REAL,
        cost_r REAL,
        cost_basis TEXT,
        entry_time TEXT,
        exit_time TEXT,
        exit_price REAL,
        exit_reason TEXT,
        tp1_time TEXT,
        tp2_time TEXT,
        tp3_time TEXT,
        stop_time TEXT,
        candles_used INTEGER,
        same_candle_conflict INTEGER NOT NULL DEFAULT 0,
        details TEXT,
        simulator_version INTEGER NOT NULL,
        execution_model TEXT,
        FOREIGN KEY(candidate_id) REFERENCES shadow_candidates(id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_shadow_outcome "
    "ON shadow_outcomes(outcome)",
)


def ensure_tables(conn):
    import shadow_ledger

    shadow_ledger.ensure_table(conn)

    for statement in _DDL:
        conn.execute(statement)

    # Additive column for tables created by the first simulator version.
    columns = {r[1] for r in conn.execute(
        "PRAGMA table_info(shadow_outcomes)")}

    if "execution_model" not in columns:
        conn.execute(
            "ALTER TABLE shadow_outcomes ADD COLUMN execution_model TEXT"
        )


# ---------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------

def _ts(value):
    stamp = pd.Timestamp(value)

    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")

    return stamp.tz_convert("UTC")


def _iso(stamp):
    return None if stamp is None else _ts(stamp).isoformat()


def forex_closed(stamp):
    """
    Approximate weekly forex closure (UTC): Friday 21:55 to Sunday 22:05.
    The real close moves with daylight saving time; this is deliberately a
    little wide. Holidays are NOT modelled (a holiday gap is therefore
    reported as INSUFFICIENT_DATA, the conservative choice).
    """
    stamp = _ts(stamp)
    minutes = stamp.hour * 60 + stamp.minute
    day = stamp.weekday()

    if day == 4:
        return minutes >= 21 * 60 + 55

    if day == 5:
        return True

    if day == 6:
        return minutes < 22 * 60 + 5

    return False


def expected_gap(market, first_missing, last_missing):
    """True when every missing minute is inside a forex weekend closure."""
    if str(market).upper() != "FOREX":
        return False

    if last_missing - first_missing > pd.Timedelta(hours=50):
        return False

    return forex_closed(first_missing) and forex_closed(last_missing)


# ---------------------------------------------------------------------
# Pure simulation
# ---------------------------------------------------------------------

def _classify(result, flags):
    tp1, tp2 = flags[0], flags[1]

    if result == "TP3":
        return TP3

    if result == "SL":
        if tp2:
            return PARTIAL_TP2

        return BREAK_EVEN if tp1 else STOP_LOSS

    # TIMEOUT
    if tp2:
        return PARTIAL_TP2

    return PARTIAL_TP1 if tp1 else TIMEOUT


def _cost(candidate):
    costs = candidate.get("costs")

    if isinstance(costs, str):
        try:
            costs = json.loads(costs)
        except ValueError:
            costs = None

    if not isinstance(costs, dict) or costs.get("cost_r") is None:
        return None, None

    basis = costs.get("basis") or {}
    estimated = any(v == "ESTIMATE" for v in basis.values())
    return float(costs["cost_r"]), "ESTIMATE" if estimated else "MEASURED"


def _finish(candidate, outcome, final, **extra):
    """Assemble the result dict; R fields only for priced outcomes."""
    result = {
        "final": final,
        "outcome": outcome,
        "gross_r": None,
        "net_r_est": None,
        "cost_r": None,
        "cost_basis": None,
        "entry_time": extra.pop("entry_time", None),
        "exit_time": None,
        "exit_price": None,
        "exit_reason": None,
        "tp1_time": None,
        "tp2_time": None,
        "tp3_time": None,
        "stop_time": None,
        "candles_used": 0,
        "same_candle_conflict": False,
        "details": {},
    }
    result.update(extra)
    return result


def _simulate(candidate, candles, now=None):
    """
    Simulate ONE candidate. `candles` is a DataFrame of 1m candles with
    open_time, open, high, low, close (anything else is ignored). Returns a
    dict; `final` is False while the position is still running or the data
    for the decisive period has not arrived yet.
    """
    now = _ts(now or datetime.now(timezone.utc))
    market = str(candidate["market"]).upper()
    direction = str(candidate["direction"]).upper()
    entry = float(candidate["entry"])
    stop = float(candidate["stop_loss"])
    levels = [float(candidate[k]) for k in ("tp1", "tp2", "tp3")]
    risk = float(candidate.get("risk_distance") or abs(entry - stop))
    signal_time = _ts(candidate["signal_time"])
    entry_time = signal_time + ONE_MINUTE
    hold = config.MAX_HOLD_MINUTES.get(market, 720)
    deadline = entry_time + pd.Timedelta(minutes=hold)
    cutoff = min(now, deadline)
    long = direction == "LONG"

    base = {"entry_time": _iso(entry_time)}

    if (
        direction not in ("LONG", "SHORT") or risk <= 0
        or any(not math.isfinite(v) for v in [entry, stop, risk, *levels])
        or (long and not stop < entry < levels[0] < levels[1] < levels[2])
        or (not long and not stop > entry > levels[0] > levels[1] > levels[2])
    ):
        return _finish(
            candidate, AMBIGUOUS, True, **base,
            details={"reason": "invalid_candidate_levels"},
        )

    if candles is None or len(candles) == 0:
        data = pd.DataFrame({
            "open_time": pd.to_datetime([], utc=True),
            "open": [], "high": [], "low": [], "close": [],
        })
    else:
        data = candles[
            ["open_time", "open", "high", "low", "close"]
        ].copy()
        data["open_time"] = pd.to_datetime(data["open_time"], utc=True)

    # Strictly after the candidate's own candle; closed at `now`; and not
    # beyond the holding deadline. Nothing else is ever read.
    data = data[
        (data["open_time"] > signal_time)
        & (data["open_time"] + ONE_MINUTE <= cutoff)
    ].sort_values("open_time")

    flags = [False, False, False]
    times = {"tp1_time": None, "tp2_time": None, "tp3_time": None}
    expected = entry_time
    used = 0
    last_close = None
    last_close_time = None
    seen = set()

    for row in data.itertuples(index=False):
        opened = row.open_time

        if opened in seen:
            return _finish(
                candidate, AMBIGUOUS, True, **base, candles_used=used,
                details={"reason": "duplicate_candle",
                         "at": _iso(opened)},
            )

        seen.add(opened)

        if opened > expected and not expected_gap(
            market, expected, opened - ONE_MINUTE
        ):
            return _finish(
                candidate, INSUFFICIENT_DATA, True, **base,
                candles_used=used,
                details={
                    "reason": "candle_gap",
                    "missing_from": _iso(expected),
                    "next_candle": _iso(opened),
                },
            )

        values = [row.open, row.high, row.low, row.close]

        try:
            values = [float(v) for v in values]
        except (TypeError, ValueError):
            values = [float("nan")]

        _o, high, low, close = (values + [float("nan")] * 4)[:4]

        if (
            any(not math.isfinite(v) for v in values)
            or high < low or low <= 0
        ):
            return _finish(
                candidate, AMBIGUOUS, True, **base, candles_used=used,
                details={"reason": "invalid_candle", "at": _iso(opened)},
            )

        used += 1
        closed_at = opened + ONE_MINUTE
        expected = closed_at
        last_close, last_close_time = close, closed_at

        stop_hit = low <= stop if long else high >= stop
        hit_now = [
            (high >= level) if long else (low <= level)
            for level in levels
        ]

        if stop_hit:
            conflict = any(
                hit and not already
                for hit, already in zip(hit_now, flags)
            )
            record = {
                "direction": direction, "entry": entry,
                "stop_loss": stop, "risk_distance": risk,
                "tp1_hit": flags[0], "tp2_hit": flags[1],
                "tp3_hit": False, "result": "SL", "exit_price": stop,
            }
            gross = signal_tracker.scaled_r(record)
            return _priced(
                candidate, _classify("SL", flags), gross, base,
                exit_time=closed_at, exit_price=stop, reason="STOP",
                times=times, stop_time=opened, used=used,
                conflict=conflict,
            )

        for index in (0, 1):
            if not flags[index] and hit_now[index]:
                flags[index] = True
                times[f"tp{index + 1}_time"] = _iso(opened)

        if hit_now[2]:
            flags = [True, True, True]
            times["tp3_time"] = _iso(opened)

            for key in ("tp1_time", "tp2_time"):
                times[key] = times[key] or _iso(opened)

            record = {
                "direction": direction, "entry": entry,
                "stop_loss": stop, "risk_distance": risk,
                "tp1_hit": True, "tp2_hit": True, "tp3_hit": True,
                "result": "TP3", "exit_price": levels[2],
            }
            return _priced(
                candidate, TP3, signal_tracker.scaled_r(record), base,
                exit_time=closed_at, exit_price=levels[2], reason="TP3",
                times=times, used=used,
            )

    # No stop and no TP3 inside the usable window.
    if now < deadline:
        return _finish(
            candidate, "PENDING", False, **base, candles_used=used,
            details={"waiting_until": _iso(deadline)},
        )

    # The holding period is over: the candles must reach the deadline.
    reached = last_close_time is not None and (
        last_close_time >= deadline
        or expected_gap(market, expected, deadline - ONE_MINUTE)
    )

    if last_close is None or not reached:
        return _finish(
            candidate, INSUFFICIENT_DATA, True, **base, candles_used=used,
            details={
                "reason": "data_ends_before_deadline",
                "last_candle_close": _iso(last_close_time),
                "deadline": _iso(deadline),
            },
        )

    record = {
        "direction": direction, "entry": entry, "stop_loss": stop,
        "risk_distance": risk, "tp1_hit": flags[0], "tp2_hit": flags[1],
        "tp3_hit": False, "result": "TIMEOUT", "exit_price": last_close,
    }
    return _priced(
        candidate, _classify("TIMEOUT", flags),
        signal_tracker.scaled_r(record), base,
        exit_time=last_close_time, exit_price=last_close,
        reason="TIMEOUT", times=times, used=used,
    )


def _priced(
    candidate, outcome, gross, base, exit_time, exit_price, reason,
    times, used, stop_time=None, conflict=False,
):
    cost_r, basis = _cost(candidate)
    gross = None if gross is None else round(float(gross), 4)
    net = (
        None if gross is None or cost_r is None
        else round(gross - cost_r, 4)
    )
    return _finish(
        candidate, outcome, True, **base,
        gross_r=gross, net_r_est=net, cost_r=cost_r, cost_basis=basis,
        exit_time=_iso(exit_time), exit_price=float(exit_price),
        exit_reason=reason, stop_time=_iso(stop_time),
        candles_used=used, same_candle_conflict=bool(conflict),
        **times,
    )


# ---------------------------------------------------------------------
# Execution models
# ---------------------------------------------------------------------
#
# REFERENCE  fill at the recorded reference price, stored cost model.
# MODEL      market specific, and recomputes the cost:
#   CRYPTO   the live bot buys at the ASK and sells at the BID. The fill is
#            the reference price +/- half the spread (LONG up, SHORT down)
#            and the same risk distance is kept, so stop and targets shift
#            with the fill (main.prepare_crypto_market_entry). Half the
#            spread is therefore already inside the fill; the cost model
#            charges only the other half (no double counting). The spread
#            is MEASURED when the candidate carries entry_bid / entry_ask,
#            otherwise an ESTIMATE from config.
#   FOREX    no reliable bid/ask exists in the data, so the reference price
#            is used (labelled REFERENCE_PRICE) and the full spread,
#            slippage and commission are charged as ESTIMATEs.

EXECUTION_MODELS = ("REFERENCE", "MODEL")


def _apply_model(candidate):
    import cost_model

    market = str(candidate["market"]).upper()
    entry = float(candidate["entry"])
    direction = str(candidate["direction"]).upper()
    risk = float(
        candidate.get("risk_distance")
        or abs(entry - float(candidate["stop_loss"]))
    )
    info = {"model": None, "basis": None, "entry_reference": entry,
            "entry_fill": entry, "shift": 0.0, "label": None}

    if market == "CRYPTO":
        bid, ask = candidate.get("entry_bid"), candidate.get("entry_ask")
        measured = (
            bid is not None and ask is not None
            and float(ask) > float(bid) > 0
        )
        spread = (
            float(ask) - float(bid) if measured
            else entry * config.SHADOW_CRYPTO_SPREAD_RATE
        )
        half = spread / 2
        sign = 1 if direction == "LONG" else -1
        fill = entry + sign * half
        shift = fill - entry
        moved = dict(candidate)
        moved["entry"] = fill

        for key in ("stop_loss", "tp1", "tp2", "tp3"):
            moved[key] = float(candidate[key]) + shift

        info.update(
            model="CRYPTO_BID_ASK",
            basis="MEASURED" if measured else "ESTIMATE",
            entry_fill=fill, shift=shift,
            label=(
                "fill at ask (LONG) / bid (SHORT), spread "
                + ("measured" if measured else "ESTIMATED")
            ),
        )
        costs = cost_model.crypto_cost(
            fill, risk,
            spread_price=spread if measured else None,
            entry_includes_half_spread=True,
        )
    else:
        moved = dict(candidate)
        info.update(
            model="FOREX_REFERENCE_PRICE", basis="ESTIMATE",
            label="reference price (no reliable bid/ask); spread, "
                  "slippage and commission are ESTIMATES",
        )
        costs = cost_model.forex_cost(candidate["symbol"], risk)

    moved["costs"] = costs
    return moved, info, costs


def simulate_candidate(candidate, candles, now=None, execution="REFERENCE"):
    """
    Simulate one candidate. See the module docstring for the rules and the
    block above for the `execution` models.
    """
    if execution not in EXECUTION_MODELS:
        raise ValueError(f"Unknown execution model: {execution}")

    if execution == "REFERENCE":
        result = _simulate(candidate, candles, now)
        result["execution"] = {
            "model": "REFERENCE", "basis": "ESTIMATE",
            "label": "fill at the recorded reference price",
        }
        return result

    try:
        moved, info, costs = _apply_model(candidate)
    except (KeyError, TypeError, ValueError):
        result = _simulate(candidate, candles, now)
        result["execution"] = {"model": "INVALID_INPUT"}
        return result

    result = _simulate(moved, candles, now)
    result["execution"] = info
    result["cost_components"] = {
        k: costs.get(k) for k in
        ("fee_r", "spread_r", "slippage_r", "commission_r", "cost_r",
         "basis", "total_cost_price", "risk_distance")
        if k in costs
    }
    return result


# ---------------------------------------------------------------------
# Persistence and jobs
# ---------------------------------------------------------------------

def store(candidate_id, result, simulated_at=None):
    """Store a FINAL outcome once. Returns True when a row was written."""
    if not result["final"]:
        return False

    stamp = (simulated_at or datetime.now(timezone.utc)).isoformat()

    with db.transaction() as conn:
        ensure_tables(conn)
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO shadow_outcomes (
                candidate_id, simulated_at, outcome, gross_r, net_r_est,
                cost_r, cost_basis, entry_time, exit_time, exit_price,
                exit_reason, tp1_time, tp2_time, tp3_time, stop_time,
                candles_used, same_candle_conflict, details,
                simulator_version, execution_model
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                candidate_id, stamp, result["outcome"], result["gross_r"],
                result["net_r_est"], result["cost_r"],
                result["cost_basis"], result["entry_time"],
                result["exit_time"], result["exit_price"],
                result["exit_reason"], result["tp1_time"],
                result["tp2_time"], result["tp3_time"],
                result["stop_time"], result["candles_used"],
                1 if result["same_candle_conflict"] else 0,
                json.dumps(
                    {**result["details"],
                     "execution": result.get("execution"),
                     "cost_components": result.get("cost_components")},
                    sort_keys=True, default=str,
                ),
                SIMULATOR_VERSION,
                (result.get("execution") or {}).get("model"),
            ),
        )
        return cursor.rowcount == 1


def pending_candidates(limit=200, market=None):
    db.ensure_ready()

    with db.transaction() as conn:
        ensure_tables(conn)
        sql = (
            "SELECT c.* FROM shadow_candidates c "
            "LEFT JOIN shadow_outcomes o ON o.candidate_id = c.id "
            "WHERE o.candidate_id IS NULL"
        )
        params = []

        if market:
            sql += " AND c.market = ?"
            params.append(str(market).upper())

        sql += " ORDER BY c.id LIMIT ?"
        params.append(int(limit))
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def run_pending(provider, now=None, limit=200, market=None,
                execution="REFERENCE"):
    """
    Simulate every candidate that has no stored outcome.

    `provider(market, symbol, start, end)` returns closed 1m candles in
    [start, end). One failing candidate never stops the others; it stays
    pending and is retried next run. Safe to run twice at once or after a
    restart (outcomes are immutable and unique per candidate).
    """
    now = _ts(now or datetime.now(timezone.utc))
    summary = {"examined": 0, "finalized": 0, "pending": 0,
               "duplicates": 0, "errors": 0}

    for candidate in pending_candidates(limit, market):
        summary["examined"] += 1

        try:
            start = _ts(candidate["signal_time"]) + ONE_MINUTE
            hold = config.MAX_HOLD_MINUTES.get(
                str(candidate["market"]).upper(), 720
            )
            end = min(now, start + pd.Timedelta(minutes=hold))
            candles = provider(
                candidate["market"], candidate["symbol"], start, end
            )
            result = simulate_candidate(
                candidate, candles, now, execution
            )

            if not result["final"]:
                summary["pending"] += 1
            elif store(candidate["id"], result):
                summary["finalized"] += 1
            else:
                summary["duplicates"] += 1
        except Exception:
            summary["errors"] += 1
            logger.exception(
                "Shadow simulation failed for candidate %s (kept pending)",
                candidate.get("id"),
            )

    return summary


def live_provider(market, symbol, start, end):
    """
    Closed 1m candles from the existing integrations (read-only HTTP).
    LIMIT: Binance returns at most the last ~1000 minutes and Twelve Data
    at most 5000, so only recent candidates can be simulated this way.
    Older candidates become INSUFFICIENT_DATA rather than guessed.
    """
    if str(market).upper() == "CRYPTO":
        from market_data import get_market_data

        frame = get_market_data(symbol=symbol, interval="1m", limit=1000)
    else:
        from forex_data import get_forex_data

        frame = get_forex_data(symbol=symbol, interval="1min")

    frame = frame.copy()
    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True)
    return frame[
        (frame["open_time"] >= start) & (frame["open_time"] < end)
    ]


def list_outcomes(limit=100):
    db.ensure_ready()

    with db.transaction() as conn:
        ensure_tables(conn)
        rows = conn.execute(
            "SELECT * FROM shadow_outcomes ORDER BY candidate_id LIMIT ?",
            (int(limit),),
        ).fetchall()

    return [dict(r) for r in rows]
