"""
Historical shadow validation: a MANUAL, READ-ONLY command for a LOCAL COPY.

    python shadow_validate.py --db COPY_OF_signals.db \\
        --candles-dir ./candles --out-dir ./report [--backfill]

Inputs
  --db           a SQLite backup/export supplied by the user. Never the live
                 Railway database. It is opened with mode=ro, no migration is
                 run, and its SHA-256 and sidecar files are checked before
                 and after to prove nothing changed.
  --candles-dir  1m candles, one CSV per instrument, named
                 <MARKET>_<SYMBOL>.csv with "/" removed, for example
                 CRYPTO_BTCUSDT.csv and FOREX_EURUSD.csv. Columns:
                 open_time (ISO-8601, or epoch seconds/milliseconds), open,
                 high, low, close, optional volume. CLOSED candles only.

It does three things, none of which touch Telegram or the scanning jobs:
  1. checks the database (integrity, schema, event_price preserved);
  2. replays every historical closed signal with the shadow simulator and
     lists EVERY discrepancy against the stored outcome (nothing is
     adjusted or rewritten);
  3. with --backfill, replays the live engines over the candles into a
     scratch database to rebuild the candidates the public score rejected,
     simulates them and writes the baseline / filtered comparison, with
     Crypto and Forex reported separately.
"""

import argparse
import csv
import hashlib
import json
import math
import shutil
import sqlite3
import sys
from pathlib import Path

import pandas as pd

import config
import cost_model
import shadow_report
import shadow_simulator as sim
import sqlite_readonly
import signal_tracker

ONE_MINUTE = pd.Timedelta(minutes=1)

# Tolerances (documented, not tuned)
R_TOLERANCE = 0.01
ENTRY_TIME_TOLERANCE_MIN = 2.0
EXIT_TIME_TOLERANCE_MIN = 5.0
ENTRY_PRICE_TOLERANCE_R = 0.5
NET_R_TOLERANCE = 0.05

REQUIRED_TABLES = ("tracked_signals", "signal_events")
COMPARABLE_RESULTS = {
    "SL": "SL", "STOP_LOSS": "SL", "TP3": "TP3", "TIMEOUT": "TIMEOUT",
}
LEGACY_NAMES = ("STOP_LOSS",)


class ValidationError(Exception):
    """Unsafe or unusable input; nothing was analysed."""


# ---------------------------------------------------------------------
# Safe, read-only database access
# ---------------------------------------------------------------------

def sha256_file(path):
    digest = hashlib.sha256()

    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)

    return digest.hexdigest()


def sidecars(path):
    path = Path(path)
    return sorted(
        p.name for p in path.parent.iterdir()
        if p.name.startswith(path.name) and p.name != path.name
    )


def open_readonly(path):
    """
    Open `path` read-only. Returns (connection, mode). The URI mode=ro is
    tried first; a WAL database without its -shm/-wal files cannot be read
    that way, so a second attempt uses immutable=1 (still read-only, no
    locks, no sidecar files). Writing is impossible in both modes and
    `query_only` is switched on as a third guard.
    """
    path = Path(path).resolve()

    if not path.is_file():
        raise ValidationError(f"database file not found: {path}")

    last = None
    wal = path.with_name(path.name + "-wal")
    pending_wal = wal.exists() and wal.stat().st_size > 0
    # immutable=1 reads the main file only and creates NO -wal/-shm files,
    # so the folder stays exactly as supplied. It would ignore committed
    # but un-checkpointed WAL frames, so when a non-empty -wal file sits
    # next to the database mode=ro is used instead (SQLite may then create
    # a -shm file; the caller reports it).
    order = (("ro", "mode=ro"), ("immutable", "immutable=1")) \
        if pending_wal else (("immutable", "immutable=1"), ("ro", "mode=ro"))

    for mode, query in order:
        try:
            # The path is percent-encoded: '#', '?', '%' ... in a folder
            # name must not change which file SQLite opens.
            conn = sqlite3.connect(
                sqlite_readonly.readonly_uri(path, query), uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            sqlite_readonly.verify_opened(conn, path)
            return conn, mode
        except sqlite_readonly.OpenedDatabaseMismatch:
            # Never fall back to the other mode: the encoding itself is
            # wrong, so nothing opened here can be trusted.
            raise ValidationError(
                "the opened database differs from the requested file") \
                from None
        except sqlite3.Error as error:
            last = error

    raise ValidationError(f"cannot open the database read-only: {last}")


def check_database(conn):
    """Integrity, tables and event_price facts. Reads only."""
    try:
        integrity = [
            r[0] for r in conn.execute("PRAGMA integrity_check")]
    except sqlite3.DatabaseError as error:
        raise ValidationError(f"not a readable SQLite database: {error}")

    if integrity != ["ok"]:
        raise ValidationError(
            f"integrity_check failed: {integrity[:3]}"
        )

    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    except sqlite3.DatabaseError as error:
        raise ValidationError(f"not a readable SQLite database: {error}")

    missing = [t for t in REQUIRED_TABLES if t not in tables]

    if missing:
        raise ValidationError(f"required tables missing: {missing}")

    counts = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in sorted(tables) if not t.startswith("sqlite_")
    }
    columns = {r[1] for r in conn.execute(
        "PRAGMA table_info(signal_events)")}
    event_price = {
        "column_present": "event_price" in columns,
        "price_column_present": "price" in columns,
        "non_null": None, "differs_from_price": None,
    }

    if "event_price" in columns:
        event_price["non_null"] = conn.execute(
            "SELECT COUNT(*) FROM signal_events "
            "WHERE event_price IS NOT NULL").fetchone()[0]

        if "price" in columns:
            event_price["differs_from_price"] = conn.execute(
                "SELECT COUNT(*) FROM signal_events WHERE event_price "
                "IS NOT NULL AND price IS NOT NULL "
                "AND ABS(event_price - price) > 1e-9").fetchone()[0]

    return {
        "integrity_check": "ok", "tables": counts,
        "event_price": event_price,
        "has_shadow_candidates": "shadow_candidates" in tables,
        "has_shadow_outcomes": "shadow_outcomes" in tables,
    }


# ---------------------------------------------------------------------
# Candle files
# ---------------------------------------------------------------------

def norm(symbol):
    return str(symbol).upper().replace("/", "").replace("-", "")


class CandleStore:
    """1m candles from a directory of CSV files (never from the network)."""

    def __init__(self, directory):
        self.frames = {}
        self.problems = []
        directory = Path(directory) if directory else None

        if directory is None or not directory.is_dir():
            return

        for path in sorted(directory.glob("*.csv")):
            market, _, symbol = path.stem.partition("_")

            if market.upper() not in ("CRYPTO", "FOREX") or not symbol:
                self.problems.append(f"{path.name}: unrecognised name")
                continue

            try:
                self.frames[(market.upper(), norm(symbol))] = \
                    self._read(path)
            except Exception as error:
                self.problems.append(f"{path.name}: {error}")

    @staticmethod
    def _read(path):
        frame = pd.read_csv(path)
        needed = {"open_time", "open", "high", "low", "close"}

        if not needed <= set(frame.columns):
            raise ValueError(f"missing columns {sorted(needed - set(frame))}")

        times = frame["open_time"]

        if pd.api.types.is_numeric_dtype(times):
            unit = "ms" if float(times.abs().max()) > 1e11 else "s"
            frame["open_time"] = pd.to_datetime(times, unit=unit, utc=True)
        else:
            frame["open_time"] = pd.to_datetime(times, utc=True)

        for column in ("open", "high", "low", "close"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")

        frame = frame.dropna(subset=["open", "high", "low", "close"])
        return (
            frame.drop_duplicates("open_time").sort_values("open_time")
            .reset_index(drop=True)
        )

    def has(self, market, symbol):
        return (str(market).upper(), norm(symbol)) in self.frames

    def provider(self, market, symbol, start, end):
        frame = self.frames.get((str(market).upper(), norm(symbol)))

        if frame is None:
            return None

        return frame[
            (frame["open_time"] >= start) & (frame["open_time"] < end)
        ].copy()

    def last_close(self, market, symbol):
        frame = self.frames.get((str(market).upper(), norm(symbol)))

        if frame is None or frame.empty:
            return None

        return frame["open_time"].iloc[-1] + ONE_MINUTE

    def coverage(self):
        out = {}

        for (market, symbol), frame in sorted(self.frames.items()):
            gaps = int(
                (frame["open_time"].diff().dropna() > ONE_MINUTE).sum()
            )
            out[f"{market}:{symbol}"] = {
                "rows": int(len(frame)),
                "first": frame["open_time"].iloc[0].isoformat(),
                "last": frame["open_time"].iloc[-1].isoformat(),
                "gaps": gaps,
            }

        return out


# ---------------------------------------------------------------------
# Historical signal replay and discrepancy report
# ---------------------------------------------------------------------

def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None

    return number if math.isfinite(number) else None


def stored_class(row):
    """Outcome class of a stored closed row, and whether the name is old."""
    result = row.get("result")
    mapped = COMPARABLE_RESULTS.get(result)

    if row.get("status") != "CLOSED" or mapped is None:
        return None, False

    flags = [bool(row.get("tp1_hit")), bool(row.get("tp2_hit")),
             bool(row.get("tp3_hit"))]

    if mapped == "TP3":
        flags = [True, True, True]

    if flags[2]:
        flags[1] = True

    if flags[1]:
        flags[0] = True

    return sim._classify(mapped, flags), result in LEGACY_NAMES


def anchor_time(row):
    """
    Candle after which the live tracker started looking (documented):
    PAPER_REFERENCE rows use the reference candle, everything else the
    minute of the stored entry time (live skips the entry minute).
    """
    mode = str(row.get("entry_mode") or "LEGACY").upper()

    if mode == "PAPER_REFERENCE" and row.get("signal_candle_time"):
        return pd.Timestamp(row["signal_candle_time"]).tz_convert("UTC")

    when = row.get("entry_time") or row.get("signal_time")
    return pd.Timestamp(when).tz_convert("UTC").floor("min")


def candidate_from_row(row):
    entry = float(row["entry"])
    stop = float(row["stop_loss"])
    risk = _num(row.get("risk_distance")) or abs(entry - stop)
    return {
        "id": row["id"], "market": row["market"], "symbol": row["symbol"],
        "direction": row["direction"], "entry": entry, "stop_loss": stop,
        "tp1": float(row["tp1"]), "tp2": float(row["tp2"]),
        "tp3": float(row["tp3"]), "risk_distance": risk,
        "signal_time": anchor_time(row).isoformat(), "costs": None,
    }


def _issue(row, code, severity, stored=None, simulated=None, detail=""):
    return {
        "signal_id": row["id"], "market": row["market"],
        "symbol": row["symbol"], "entry_mode": row.get("entry_mode"),
        "code": code, "severity": severity,
        "stored": stored, "simulated": simulated, "detail": detail,
    }


def geometry_issues(row):
    entry, stop = float(row["entry"]), float(row["stop_loss"])
    risk = abs(entry - stop)
    sign = 1 if row["direction"] == "LONG" else -1
    issues = []
    tolerance = max(1e-6 * entry, 2e-6)
    stored_risk = _num(row.get("risk_distance"))

    if stored_risk is not None and abs(stored_risk - risk) > tolerance:
        issues.append(_issue(
            row, "RISK_DISTANCE", "ERROR", stored_risk, risk,
            "risk_distance differs from |entry - stop_loss|"))

    for name, multiple in zip(("tp1", "tp2", "tp3"), config.TP_MULTIPLES):
        expected = entry + sign * multiple * risk

        if abs(float(row[name]) - expected) > tolerance + 1e-9 * risk:
            issues.append(_issue(
                row, "LEVEL_GEOMETRY", "ERROR", float(row[name]), expected,
                f"{name} is not entry {'+' if sign > 0 else '-'} "
                f"{multiple}R"))

    if not (
        (sign > 0 and stop < entry) or (sign < 0 and stop > entry)
    ):
        issues.append(_issue(
            row, "LEVEL_GEOMETRY", "ERROR", stop, entry,
            "stop is on the wrong side of the entry"))

    return issues


def event_issues(row, events):
    issues = []
    kinds = {e["event_type"] for e in events}
    cls, _ = stored_class(row)

    if cls is not None:
        wanted = {"TP3": "TP3", "TIMEOUT": "TIMEOUT"}.get(
            COMPARABLE_RESULTS[row["result"]], None)
        stop_like = COMPARABLE_RESULTS[row["result"]] == "SL"

        if stop_like and not kinds & {"SL", "STOP_LOSS"}:
            issues.append(_issue(row, "EVENT_MISSING", "WARN",
                                 sorted(kinds), "SL",
                                 "closed by stop but no stop event"))

        if wanted and wanted not in kinds:
            issues.append(_issue(row, "EVENT_MISSING", "WARN",
                                 sorted(kinds), wanted,
                                 "closed result has no matching event"))

    for event in events:
        old, new = _num(event.get("event_price")), _num(event.get("price"))

        if old is not None and new is not None and abs(old - new) > 1e-9:
            issues.append(_issue(
                row, "EVENT_PRICE", "ERROR", old, new,
                f"event {event['event_type']}: event_price != price"))

    return issues


def model_cost(row):
    """Estimated round-trip cost in R for a stored row, with its basis."""
    entry = float(row["entry"])
    risk = _num(row.get("risk_distance")) or abs(
        entry - float(row["stop_loss"]))

    if str(row["market"]).upper() == "CRYPTO":
        spread = _num(row.get("spread"))
        return cost_model.crypto_cost(
            entry, risk,
            spread_price=spread if spread and spread > 0 else None,
            entry_includes_half_spread=(
                str(row.get("entry_mode")).upper() == "MARKET"
                and spread is not None and spread > 0
            ),
        )

    return cost_model.forex_cost(row["symbol"], risk)


def validate_signal(row, store, events):
    """All checks for one stored signal. Returns (issues, record)."""
    issues = geometry_issues(row) + event_issues(row, events)
    cls, legacy_name = stored_class(row)
    record = {"signal_id": row["id"], "market": row["market"],
              "comparable": False, "replayed": False}

    if legacy_name:
        issues.append(_issue(
            row, "LEGACY_RESULT_NAME", "INFO", row["result"], "SL",
            "old result name compared as SL; the stored value is not "
            "changed"))

    if cls is None:
        return issues, record

    record["comparable"] = True
    stored_r = _num(row.get("realized_r"))
    flag_r = signal_tracker.scaled_r({
        **row, "result": COMPARABLE_RESULTS[row["result"]]})

    if stored_r is None:
        issues.append(_issue(row, "R_MISSING", "INFO", None, flag_r,
                             "closed row has no realized_r"))
    elif flag_r is not None and abs(stored_r - flag_r) > R_TOLERANCE:
        issues.append(_issue(
            row, "R_INTERNAL", "ERROR", stored_r, round(flag_r, 4),
            "realized_r differs from scaled_r of the stored hit flags"))

    if not store.has(row["market"], row["symbol"]):
        issues.append(_issue(row, "NO_CANDLES", "COVERAGE", None, None,
                             "no candle file for this instrument"))
        return issues, record

    candidate = candidate_from_row(row)
    now = store.last_close(row["market"], row["symbol"])
    candles = store.provider(
        row["market"], row["symbol"],
        pd.Timestamp(candidate["signal_time"]) + ONE_MINUTE,
        now + ONE_MINUTE,
    )
    result = sim.simulate_candidate(candidate, candles, now, "REFERENCE")
    record["replayed"] = True
    record["sim_outcome"] = result["outcome"]
    record["stored_outcome"] = cls

    if not result["final"] or result["outcome"] in (
        sim.INSUFFICIENT_DATA, sim.AMBIGUOUS
    ):
        issues.append(_issue(
            row, "SEQUENCE", "COVERAGE", cls, result["outcome"],
            f"candle data not usable: {result['details']}"))
        return issues, record

    record["compared"] = True

    if result["same_candle_conflict"]:
        issues.append(_issue(
            row, "SAME_CANDLE_SL_TP", "INFO", cls, result["outcome"],
            "stop and target touched in one candle; the stop wins"))

    if result["outcome"] != cls:
        issues.append(_issue(
            row, "OUTCOME", "ERROR", cls, result["outcome"],
            "stored classification differs from the replay"))

    gross = result["gross_r"]

    if stored_r is not None and gross is not None \
            and abs(stored_r - gross) > R_TOLERANCE:
        issues.append(_issue(
            row, "GROSS_R", "ERROR", stored_r, gross,
            "stored realized_r differs from the replayed gross R"))

    entry_time = result["entry_time"]
    stored_entry = row.get("entry_time") or row.get("signal_time")
    delta = abs(
        (pd.Timestamp(entry_time) - pd.Timestamp(stored_entry))
        .total_seconds()) / 60

    if delta > ENTRY_TIME_TOLERANCE_MIN:
        issues.append(_issue(
            row, "ENTRY_TIME", "WARN", str(stored_entry), entry_time,
            f"{delta:.1f} min apart"))

    reference = store.provider(
        row["market"], row["symbol"],
        pd.Timestamp(candidate["signal_time"]),
        pd.Timestamp(candidate["signal_time"]) + ONE_MINUTE,
    )

    if reference is not None and len(reference):
        close = float(reference["close"].iloc[0])
        gap_r = abs(float(row["entry"]) - close) / candidate["risk_distance"]
        record["entry_vs_close_r"] = round(gap_r, 4)

        if gap_r > ENTRY_PRICE_TOLERANCE_R:
            issues.append(_issue(
                row, "ENTRY_PRICE", "WARN", float(row["entry"]), close,
                f"entry is {gap_r:.2f}R from the reference candle close"))

    if row.get("exit_time") and result["exit_time"]:
        exit_delta = abs(
            (pd.Timestamp(row["exit_time"]) - pd.Timestamp(
                result["exit_time"])).total_seconds()) / 60

        if exit_delta > EXIT_TIME_TOLERANCE_MIN:
            issues.append(_issue(
                row, "EXIT_TIME", "WARN", row["exit_time"],
                result["exit_time"], f"{exit_delta:.1f} min apart"))

    stored_exit = _num(row.get("exit_price"))

    if stored_exit is not None and result["exit_price"] is not None and \
            abs(stored_exit - result["exit_price"]) > max(
                1e-6 * stored_exit, 2e-6):
        issues.append(_issue(
            row, "EXIT_PRICE", "WARN", stored_exit, result["exit_price"],
            "exit price differs"))

    cost = model_cost(row)
    stored_cost = _num(row.get("cost_to_risk"))
    record["model_cost_r"] = cost["cost_r"]

    if gross is not None:
        record["gross_r"] = gross
        record["net_r_est"] = round(gross - cost["cost_r"], 4)

    if stored_cost is not None and abs(
        stored_cost - cost["cost_r"]
    ) > NET_R_TOLERANCE:
        issues.append(_issue(
            row, "NET_R_MODEL", "INFO", stored_cost, cost["cost_r"],
            "stored cost_to_risk (fees + spread) differs from the shadow "
            "cost model; both are estimates and neither is changed"))

    return issues, record


def validate_signals(conn, store, market=None):
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM tracked_signals ORDER BY id")]

    if market:
        rows = [r for r in rows if str(r["market"]).upper() == market]

    events = {}

    for event in conn.execute(
        "SELECT * FROM signal_events ORDER BY signal_id, id"
    ):
        events.setdefault(event["signal_id"], []).append(dict(event))

    issues, records = [], []

    for row in rows:
        found, record = validate_signal(
            row, store, events.get(row["id"], []))
        issues.extend(found)
        records.append(record)

    by_code, by_severity = {}, {}

    for issue in issues:
        by_code[issue["code"]] = by_code.get(issue["code"], 0) + 1
        by_severity[issue["severity"]] = \
            by_severity.get(issue["severity"], 0) + 1

    comparable = [r for r in records if r["comparable"]]
    compared = [r for r in records if r.get("compared")]
    matched = [r for r in compared
               if r["sim_outcome"] == r["stored_outcome"]]
    by_market = {}

    for market in sorted({r["market"] for r in records}):
        market_rows = [r for r in records if r["market"] == market]
        market_comp = [r for r in market_rows if r.get("compared")]
        by_market[market] = {
            "signals": len(market_rows),
            "closed_comparable": sum(
                1 for r in market_rows if r["comparable"]),
            "replayed": sum(1 for r in market_rows if r["replayed"]),
            "compared": len(market_comp),
            "outcome_matches": sum(
                1 for r in market_comp
                if r["sim_outcome"] == r["stored_outcome"]),
        }

    return {
        "summary": {
            "signals": len(records),
            "closed_comparable": len(comparable),
            "replayed": sum(1 for r in records if r["replayed"]),
            "compared": len(compared),
            "outcome_matches": len(matched),
            "not_compared_no_candles_or_gap": len(comparable)
            - len(compared),
            "issues_by_code": dict(sorted(by_code.items())),
            "issues_by_severity": dict(sorted(by_severity.items())),
            "stored_outcomes_modified": False,
        },
        "by_market": by_market,
        "issues": issues,
        "_records": records,
    }


# ---------------------------------------------------------------------
# Published signals (stored reality), per market and entry mode
# ---------------------------------------------------------------------

def published_summary(conn, validation, market=None):
    groups = {}

    for raw in conn.execute("SELECT * FROM tracked_signals ORDER BY id"):
        row = dict(raw)

        if market and str(row["market"]).upper() != market:
            continue

        cls, _ = stored_class(row)

        if cls is None:
            continue

        r = _num(row.get("realized_r"))
        cost = _num(row.get("cost_to_risk"))
        key = (row["market"], str(row.get("entry_mode") or "LEGACY"))
        groups.setdefault(key, []).append({
            "id": row["id"], "market": row["market"],
            "signal_time": row["signal_time"],
            "exit_time": row.get("exit_time"), "outcome": cls,
            "gross_r": r,
            "net_r_est": None if r is None or cost is None
            else round(r - cost, 4),
        })

    result = {}

    for (market, mode), items in sorted(groups.items()):
        rows = [dict(i, direction="", symbol="") for i in items]
        summary = shadow_report.redact(shadow_report.summarize(rows))
        summary["with_stored_r"] = sum(
            1 for i in items if i["gross_r"] is not None)
        result.setdefault(market, {})[mode] = summary

    return result


# ---------------------------------------------------------------------
# Backfilled candidate comparison
# ---------------------------------------------------------------------

def candidate_comparison(store, step_minutes, days, execution):
    import shadow_backfill

    frames, windows = {}, {}

    for (market, symbol), frame in store.frames.items():
        data = frame

        if days:
            cutoff = frame["open_time"].iloc[-1] - pd.Timedelta(days=days)
            data = frame[frame["open_time"] >= cutoff - pd.Timedelta(
                minutes=config.CRYPTO_CANDLE_LIMIT * 3)]

        frames[(market, symbol)] = data
        windows[f"{market}:{symbol}"] = [
            data["open_time"].iloc[0].isoformat(),
            data["open_time"].iloc[-1].isoformat()]

    start = None

    if days:
        start = max(
            f["open_time"].iloc[-1] for f in frames.values()
        ) - pd.Timedelta(days=days)

    replay_frames = {}

    for (market, symbol), frame in frames.items():
        replay_frames[(market, _display(symbol, market))] = frame

    summary = shadow_backfill.backfill(
        replay_frames, step_minutes=step_minutes, start=start)
    scratch = Path(summary["scratch_db"])
    import os
    old = os.environ.get("DATABASE_PATH")
    os.environ["DATABASE_PATH"] = str(scratch)
    import db
    db.reset_ready_cache()

    try:
        now = max(store.last_close(m, s) for (m, s) in frames)

        def provider(market, symbol, start_, end_):
            return store.provider(market, symbol, start_, end_)

        run = sim.run_pending(provider, now, limit=10_000_000,
                              execution=execution)
        conn = sqlite3.connect(str(scratch))
        rows = shadow_report.load_rows(conn)
        conn.close()
    finally:
        if old is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = old

        db.reset_ready_cache()
        shutil.rmtree(scratch.parent, ignore_errors=True)

    report = shadow_report.build_market_reports(
        rows, provider=lambda m, s, a, b: store.provider(m, s, a, b))
    report["replay"] = {
        "step_minutes": step_minutes, "days": days,
        "execution_model": execution, "steps": summary["steps"],
        "by_key": summary["by_key"], "simulator": run,
        "source": "live engines replayed over supplied candles",
    }
    return report


def _display(symbol, market):
    """Engine symbol names from the normalised file symbol."""
    wanted = norm(symbol)
    names = (config.CRYPTO_SYMBOLS if market == "CRYPTO"
             else config.FOREX_SYMBOLS)

    for name in names:
        if norm(name) == wanted:
            return name

    return symbol


# ---------------------------------------------------------------------
# Orchestration, output, CLI
# ---------------------------------------------------------------------

def run_validation(db_path, candles_dir, backfill=False, step_minutes=5,
                   days=None, execution="MODEL", market=None):
    market = str(market).upper() if market else None

    if market not in (None, "CRYPTO", "FOREX"):
        raise ValidationError("market must be CRYPTO or FOREX")

    db_path = Path(db_path).resolve()

    if not db_path.is_file():
        raise ValidationError(f"database file not found: {db_path}")

    before = sha256_file(db_path)
    side_before = sidecars(db_path)
    conn, mode = open_readonly(db_path)

    try:
        facts = check_database(conn)
        store = CandleStore(candles_dir)

        if market:
            store.frames = {k: v for k, v in store.frames.items()
                            if k[0] == market}

        validation = validate_signals(conn, store, market)
        published = published_summary(conn, validation, market)
    finally:
        conn.close()

    shadow = None

    if backfill:
        if not store.frames:
            raise ValidationError("--backfill needs candle files")

        shadow = candidate_comparison(
            store, step_minutes, days, execution)

    after = sha256_file(db_path)
    side_after = sidecars(db_path)
    validation = {k: v for k, v in validation.items()
                  if not k.startswith("_")}
    return {
        "market_scope": market or "BOTH (reported separately)",
        "input": {
            "database": db_path.name, "open_mode": mode,
            "sha256_before": before, "sha256_after": after,
            "unchanged": before == after and side_before == side_after,
            "sidecar_files_before": side_before,
            "sidecar_files_after": side_after,
            "migrations_run": False, **facts,
        },
        "candles": {"coverage": store.coverage(),
                    "problems": store.problems},
        "historical_validation": validation,
        "published_signals": published,
        "shadow_comparison": shadow,
        "disclosures": list(shadow_report.DISCLOSURES),
    }


def to_markdown(report):
    lines = ["# MarketScope historical shadow validation", ""]
    info = report["input"]
    lines += [
        "## Input and safety",
        f"- database `{info['database']}` opened `{info['open_mode']}`, "
        f"integrity `{info['integrity_check']}`, migrations run: "
        f"{info['migrations_run']}",
        f"- SHA-256 before `{info['sha256_before'][:16]}...` after "
        f"`{info['sha256_after'][:16]}...`, unchanged: "
        f"**{info['unchanged']}**",
        f"- event_price column present: "
        f"{info['event_price']['column_present']}, non-null values: "
        f"{info['event_price']['non_null']}",
        "",
    ]
    v = report["historical_validation"]["summary"]
    lines += [
        "## Simulator vs stored outcomes",
        f"- signals {v['signals']}, closed and comparable "
        f"{v['closed_comparable']}, replayed {v['replayed']}, compared "
        f"{v['compared']}, outcome matches {v['outcome_matches']}",
        f"- not compared (no candles or gap): "
        f"{v['not_compared_no_candles_or_gap']}",
        f"- issues by code: {v['issues_by_code']}",
        "- stored outcomes were NOT adjusted; every difference is listed "
        "in `discrepancies.csv`",
        "",
    ]

    shadow = report.get("shadow_comparison")

    if shadow:
        for market, block in shadow["markets"].items():
            lines += [f"## {market} (reported alone)", ""]
            cov = block["coverage"]
            lines.append(
                f"coverage: candidates {cov['candidates']}, priced "
                f"{cov['priced']}, insufficient data "
                f"{cov['insufficient_data']}, ambiguous "
                f"{cov['ambiguous']}, missing rate "
                f"{cov['missing_data_rate_pct']}%")
            lines += ["", "| set | n | gross R | net R est | PF gross | "
                      "max DD (R) | status |", "|---|---|---|---|---|---|---|"]

            for name, s in block["sets"].items():
                lines.append(
                    f"| {name} | {s['priced']} | {s['avg_gross_r']} | "
                    f"{s['avg_net_r_est']} | {s['profit_factor_gross']} | "
                    f"{s['max_drawdown_r_gross']} | {s['status']} |")

            lines.append("")

            for name, c in block["comparison"].items():
                lines.append(f"- {name}: {c['status']} - "
                             f"{c.get('reason') or c.get('caveat')}")

            lines.append("")

    lines += ["## Limitations and disclosures"]
    lines += [f"- {text}" for text in report["disclosures"]]
    return "\n".join(lines) + "\n"


def write_outputs(report, out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, default=str))
    (out / "report.md").write_text(to_markdown(report))
    issues = report["historical_validation"]["issues"]
    fields = ["signal_id", "market", "symbol", "entry_mode", "code",
              "severity", "stored", "simulated", "detail"]

    with open(out / "discrepancies.csv", "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(issues)

    return out


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Read-only historical shadow validation on a LOCAL "
        "COPY of the database. Never point it at the live database.")
    parser.add_argument("--db", required=True)
    parser.add_argument("--candles-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--backfill", action="store_true")
    parser.add_argument("--step-minutes", type=int, default=5)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--execution", choices=sim.EXECUTION_MODELS,
                        default="MODEL")
    parser.add_argument("--market", choices=["CRYPTO", "FOREX"],
                        help="restrict the run to one market (separate "
                        "report); default runs both, never pooled")
    args = parser.parse_args(argv)

    try:
        report = run_validation(
            args.db, args.candles_dir, args.backfill, args.step_minutes,
            args.days, args.execution, args.market)
    except ValidationError as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 2

    out = write_outputs(report, args.out_dir)
    print(f"report written to {out}")
    print(f"database unchanged: {report['input']['unchanged']}")
    return 0 if report["input"]["unchanged"] else 3


if __name__ == "__main__":
    sys.exit(main())
