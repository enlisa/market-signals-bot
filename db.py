"""
MarketScope database layer: connections, transactions, verified backups
and safe, additive, versioned migrations.

Safety rules enforced here
  * Nothing is ever dropped, deleted, renamed or recreated.
  * Migrations only CREATE ... IF NOT EXISTS and ALTER TABLE ... ADD COLUMN.
  * A pre-migration backup is taken with SQLite's online backup API and
    VERIFIED (integrity_check + per-table row counts + SHA-256) before any
    change. If the backup cannot be verified, nothing is migrated.
  * The existing schema is compared with the known legacy layouts first.
    Any difference (missing required column, unknown column, duplicate
    rows that would block a unique index, ...) raises SchemaMismatchError
    with a full report and NOTHING is changed.
  * All pending migrations run in ONE transaction and row counts are
    compared before COMMIT. Any failure rolls everything back.

Command line (read-only unless --migrate is given):
    python db.py --check   [path]   report schema/migration state
    python db.py --backup  [path]   create + verify a backup only
    python db.py --migrate [path]   backup, verify, migrate
"""

import hashlib
import json
import logging
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("MarketScope.DB")


# =========================================================
# ERRORS
# =========================================================

class MigrationError(RuntimeError):
    pass


class SchemaMismatchError(MigrationError):
    pass


class BackupError(MigrationError):
    pass


# =========================================================
# PATHS
# =========================================================

def get_db_path():
    # Read the environment at call time so tests and Railway agree.
    return Path(os.getenv("DATABASE_PATH", "signals.db"))


def default_backup_dir(path):
    return Path(path).parent / "backups"


# =========================================================
# CONNECTIONS AND TRANSACTIONS
# =========================================================

def connect(path=None, set_wal=True):
    path = Path(path) if path else get_db_path()

    path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(
        str(path),
        timeout=30,
        isolation_level=None,  # explicit BEGIN/COMMIT only
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA foreign_keys=ON")

    if set_wal:
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            logger.warning("Could not enable WAL journal mode")

    return connection


@contextmanager
def connection(path=None, set_wal=True):
    """Read-oriented connection that is always closed."""
    conn = connect(path, set_wal=set_wal)

    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(path=None, immediate=True):
    """
    Atomic read-modify-write. BEGIN IMMEDIATE takes the write lock up
    front so two workers cannot interleave check-then-insert logic.
    """
    conn = connect(path)

    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")

        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            conn.execute("COMMIT")

    finally:
        conn.close()


# =========================================================
# KNOWN SCHEMA
# =========================================================

TRACKED_REQUIRED = {
    "id", "signal_key", "symbol", "market", "direction",
    "entry", "stop_loss", "tp1", "tp2", "tp3",
    "signal_time", "expires_at", "status",
    "tp1_hit", "tp2_hit", "tp3_hit",
    "exit_time", "exit_price", "result", "created_at",
}

TRACKED_ADDITIVE = {
    "entry_time": "TEXT",
    "last_candle_time": "TEXT",
    "quality_score": "REAL",
    "score_breakdown": "TEXT",
    "entry_mode": "TEXT DEFAULT 'LEGACY'",
    "entry_reference_price": "REAL",
    "entry_bid": "REAL",
    "entry_ask": "REAL",
    "spread": "REAL",
    "slippage": "REAL",
    "risk_distance": "REAL",
    "realized_r": "REAL",
    "schema_version": "INTEGER DEFAULT 2",
    # added by migration 2 of this project:
    "r_model": "INTEGER",
    "signal_candle_time": "TEXT",
    "cost_to_risk": "REAL",
}

# `details` and `price` are both additive: the original error message only
# names the first missing column in INSERT order, so either may be absent.
EVENTS_REQUIRED = {"id", "signal_id", "event_type", "event_time"}
EVENTS_ADDITIVE = {"price": "REAL", "details": "TEXT"}

# Columns that older versions of this bot created. They are PRESERVED and
# tolerated, never required, never created on new databases, never dropped or
# renamed. Production's signal_events has `event_price` (the older name of
# `price`); the application writes both so old and new readers agree.
EVENTS_LEGACY_KNOWN = {"event_price": "REAL"}
LEGACY_KNOWN = {"signal_events": EVENTS_LEGACY_KNOWN}

SUBSCRIBERS_REQUIRED = {"chat_id", "created_at"}
SUBSCRIBERS_ADDITIVE = {"blocked_at": "TEXT"}

SCHEMAS = {
    "tracked_signals": (TRACKED_REQUIRED, TRACKED_ADDITIVE),
    "signal_events": (EVENTS_REQUIRED, EVENTS_ADDITIVE),
    "subscribers": (SUBSCRIBERS_REQUIRED, SUBSCRIBERS_ADDITIVE),
}

DATA_TABLES = tuple(SCHEMAS)


# =========================================================
# INSPECTION
# =========================================================

def table_exists(conn, table):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type='table' AND name=?",
        (table,),
    ).fetchone()

    return row is not None


def table_columns(conn, table):
    return {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table})")
    }


def table_counts(conn, tables=DATA_TABLES):
    counts = {}

    for table in tables:
        if table_exists(conn, table):
            counts[table] = conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]

    return counts


def _column_info(conn, table):
    return {
        row["name"]: row
        for row in conn.execute(f"PRAGMA table_info({table})")
    }


def inspect_schema_details(conn):
    """
    Return (problems, notes).

    problems: reasons to STOP. A required column is missing, or an unknown
        column is NOT NULL without a default (our INSERTs cannot fill it, so
        continuing would break signal tracking).
    notes: extra columns that are preserved untouched (known legacy columns
        such as event_price, or unknown nullable / defaulted columns).
        Our migrations only ADD columns and indexes, so these are harmless.
    """
    problems = []
    notes = []

    for table, (required, additive) in SCHEMAS.items():
        if not table_exists(conn, table):
            continue

        info = _column_info(conn, table)
        columns = set(info)
        legacy = set(LEGACY_KNOWN.get(table, {}))
        allowed = required | set(additive)

        missing = sorted(required - columns)

        if missing:
            problems.append(
                f"{table}: required column(s) missing: {missing}"
            )

        for name in sorted(columns - allowed):
            row = info[name]
            blocking = (
                name not in legacy
                and row["notnull"]
                and row["dflt_value"] is None
                and not row["pk"]
            )

            if blocking:
                problems.append(
                    f"{table}: unexpected column {name!r} is NOT NULL "
                    "without a default value; the application cannot "
                    "fill it, so the migration was not applied"
                )
            elif name in legacy:
                notes.append(
                    f"{table}: known legacy column {name!r} preserved "
                    "(never dropped or renamed)"
                )
            else:
                notes.append(
                    f"{table}: extra column {name!r} preserved "
                    "(nullable or has a default, untouched)"
                )

    return problems, notes


def inspect_schema(conn):
    """Blocking problems only (see inspect_schema_details)."""
    return inspect_schema_details(conn)[0]


def current_version(conn):
    if not table_exists(conn, "schema_migrations"):
        return 0

    row = conn.execute(
        "SELECT MAX(version) FROM schema_migrations"
    ).fetchone()

    return int(row[0] or 0)


def _unique_index_on(conn, table, columns):
    wanted = list(columns)

    for index in conn.execute(f"PRAGMA index_list({table})"):
        if not index["unique"]:
            continue

        cols = [
            row["name"]
            for row in conn.execute(
                f"PRAGMA index_info({index['name']})"
            )
        ]

        if cols == wanted:
            return True

    return False


# =========================================================
# BACKUP
# =========================================================

def _utc_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _sha256(path):
    digest = hashlib.sha256()

    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def backup_database(path=None, backup_dir=None, label="manual"):
    """
    Create a consistent copy using the SQLite online backup API, then
    verify it. Never overwrites an existing backup. Returns a dict.
    """
    path = Path(path) if path else get_db_path()

    if not path.exists() or path.stat().st_size == 0:
        raise BackupError(f"Nothing to back up: {path} does not exist")

    backup_dir = Path(backup_dir) if backup_dir else default_backup_dir(path)
    backup_dir.mkdir(parents=True, exist_ok=True)

    destination = backup_dir / f"{path.stem}-{label}-{_utc_stamp()}.db"

    counter = 1
    while destination.exists():
        destination = backup_dir / (
            f"{path.stem}-{label}-{_utc_stamp()}-{counter}.db"
        )
        counter += 1

    source = sqlite3.connect(str(path), timeout=30)
    target = sqlite3.connect(str(destination))

    try:
        source.backup(target)
    except sqlite3.Error as exc:
        target.close()
        source.close()
        raise BackupError(f"Backup failed: {exc}") from None

    source.row_factory = sqlite3.Row
    target.close()

    try:
        report = verify_backup(source, destination)
    finally:
        source.close()

    sidecar = destination.with_suffix(".db.json")
    sidecar.write_text(json.dumps(report, indent=2, default=str))

    logger.info(
        "Backup verified: %s (sha256 %s, rows %s)",
        destination,
        report["sha256"][:12],
        report["counts"],
    )

    return report


def verify_backup(source_conn, backup_path):
    backup_path = Path(backup_path)

    check = sqlite3.connect(str(backup_path))
    check.row_factory = sqlite3.Row

    try:
        integrity = check.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0]

        if integrity != "ok":
            raise BackupError(
                f"Backup integrity_check failed: {integrity}"
            )

        source_tables = {
            row[0]
            for row in source_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }
        backup_tables = {
            row[0]
            for row in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }

        if source_tables != backup_tables:
            raise BackupError(
                "Backup table list differs from source: "
                f"{sorted(source_tables ^ backup_tables)}"
            )

        counts = {}

        for table in sorted(source_tables):
            source_count = source_conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
            backup_count = check.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]

            if source_count != backup_count:
                raise BackupError(
                    f"Backup row count mismatch in {table}: "
                    f"source {source_count}, backup {backup_count}"
                )

            counts[table] = backup_count

    finally:
        check.close()

    return {
        "backup_path": str(backup_path),
        "sha256": _sha256(backup_path),
        "bytes": backup_path.stat().st_size,
        "integrity_check": "ok",
        "counts": counts,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


# =========================================================
# MIGRATIONS (additive only)
# =========================================================

def _m1_baseline(conn):
    conn.execute("""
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

    conn.execute("""
        CREATE TABLE IF NOT EXISTS signal_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            event_time TEXT NOT NULL,
            UNIQUE(signal_id, event_type),
            FOREIGN KEY(signal_id) REFERENCES tracked_signals(id)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS subscribers (
            chat_id INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL
        )
    """)


def _add_missing_columns(conn, table, additive):
    existing = table_columns(conn, table)
    added = []

    for column, definition in additive.items():
        if column not in existing:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
            )
            added.append(column)

    return added


def _m2_additive_columns(conn):
    for table, (_required, additive) in SCHEMAS.items():
        added = _add_missing_columns(conn, table, additive)

        if added:
            logger.info("Migration: %s +columns %s", table, added)


def _m3_indexes(conn):
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_signals_status "
        "ON tracked_signals(status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_signals_market "
        "ON tracked_signals(market)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_signals_symbol "
        "ON tracked_signals(symbol)"
    )

    # Event idempotency relies on UNIQUE(signal_id, event_type). ALTER
    # cannot add that constraint, so ensure an equivalent unique index.
    if not _unique_index_on(
        conn, "signal_events", ["signal_id", "event_type"]
    ):
        duplicates = conn.execute("""
            SELECT signal_id, event_type, COUNT(*) AS n
            FROM signal_events
            GROUP BY signal_id, event_type
            HAVING n > 1
        """).fetchall()

        if duplicates:
            sample = [tuple(row)[:3] for row in duplicates[:5]]
            raise SchemaMismatchError(
                "signal_events has duplicate (signal_id, event_type) "
                f"rows ({len(duplicates)} groups, e.g. {sample}). "
                "The unique index cannot be created and rows are never "
                "deleted automatically. Review them manually."
            )

        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "ux_signal_events_signal_type "
            "ON signal_events(signal_id, event_type)"
        )


def _m4_open_signal_guard(conn):
    """
    At most one open signal per market+symbol, enforced by the database.
    If the table already holds duplicate open rows the index is skipped
    (the application-level check inside a transaction still applies).
    """
    duplicates = conn.execute("""
        SELECT market, symbol, COUNT(*) AS n
        FROM tracked_signals
        WHERE status IN ('PENDING_ENTRY', 'ACTIVE')
        GROUP BY market, symbol
        HAVING n > 1
    """).fetchall()

    if duplicates:
        logger.warning(
            "Skipping ux_open_signal_per_symbol: %s market/symbol "
            "pair(s) already have more than one open signal",
            len(duplicates),
        )
        return

    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_open_signal_per_symbol "
        "ON tracked_signals(market, symbol) "
        "WHERE status IN ('PENDING_ENTRY', 'ACTIVE')"
    )


def _m5_backfill_event_price(conn):
    """
    Databases created by an older version have signal_events.event_price.
    Copy it into the new `price` column where `price` is still empty.
    Only the new column is written; event_price is never modified.
    Idempotent: a second run finds nothing to copy.
    """
    columns = table_columns(conn, "signal_events")

    if "event_price" not in columns or "price" not in columns:
        return

    cursor = conn.execute(
        "UPDATE signal_events SET price = event_price "
        "WHERE price IS NULL AND event_price IS NOT NULL"
    )

    logger.info(
        "Migration: copied event_price into price for %s event(s)",
        cursor.rowcount,
    )


def _m6_m15_decisions(conn):
    """
    One row per (strategy, market, symbol, 15m candle) decision of the
    M15_ONLY strategy. Additive: a new table, nothing existing is read,
    changed or copied. UNIQUE makes the decision atomic across processes.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS m15_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy TEXT NOT NULL,
            market TEXT NOT NULL,
            symbol TEXT NOT NULL,
            candle_open TEXT NOT NULL,
            decision TEXT NOT NULL,
            reason TEXT NOT NULL,
            detail TEXT,
            signal_id INTEGER,
            attempts INTEGER NOT NULL DEFAULT 0,
            decided_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE (strategy, market, symbol, candle_open)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_m15_decisions_time "
        "ON m15_decisions(decided_at)"
    )


def _m7_m15_outbox(conn):
    """
    Durable Telegram outbox of the M15_ONLY strategy. Additive: two new
    tables, nothing existing is read, changed or copied.

    m15_outbox         one row per registered signal (signal_id UNIQUE): the
                       state of its NOTIFICATION, separate from the signal's
                       own state in tracked_signals.
    m15_outbox_deliveries  one row per (signal, chat): what happened to each
                       recipient, so a restart never sends to a chat twice.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS m15_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id INTEGER NOT NULL UNIQUE,
            market TEXT NOT NULL,
            symbol TEXT NOT NULL,
            state TEXT NOT NULL,
            reason TEXT,
            payload TEXT NOT NULL,
            deadline TEXT NOT NULL,
            not_after TEXT NOT NULL,
            min_reaction_seconds INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            queued_at TEXT NOT NULL,
            updated_at TEXT,
            sent_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS m15_outbox_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            detail TEXT,
            updated_at TEXT,
            UNIQUE (signal_id, chat_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_m15_outbox_state "
        "ON m15_outbox(state)"
    )


def _m8_v2_preview(conn):
    """
    V2 PREVIEW bookkeeping (PUBLISH_MODE=V2_PREVIEW). Additive: three new
    tables, nothing existing is read, changed or copied.

    v2_preview             one row per signal that was considered for the
                           preview: decision, reasons, day (UTC) for the cap,
                           source (which generator made the signal).
    v2_preview_deliveries  one row per (signal, chat), at-most-once.
    v2_preview_control     key/value (the kill switch).
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS v2_preview (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id INTEGER NOT NULL UNIQUE,
            symbol TEXT NOT NULL,
            day TEXT NOT NULL,
            decision TEXT NOT NULL,
            reasons TEXT,
            decided_at TEXT NOT NULL,
            source TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS v2_preview_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            state TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE (signal_id, chat_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS v2_preview_control (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_v2_preview_day "
        "ON v2_preview(day, decision)"
    )


MIGRATIONS = [
    (1, "baseline tables (create if not exists)", _m1_baseline),
    (2, "additive columns incl. signal_events.price/details",
     _m2_additive_columns),
    (3, "indexes and signal_events uniqueness", _m3_indexes),
    (4, "one open signal per market+symbol guard",
     _m4_open_signal_guard),
    (5, "copy legacy signal_events.event_price into price (additive)",
     _m5_backfill_event_price),
    (6, "m15_decisions table (M15_ONLY decisions, additive)",
     _m6_m15_decisions),
    (7, "m15_outbox + m15_outbox_deliveries (M15_ONLY Telegram outbox, "
        "additive)", _m7_m15_outbox),
    (8, "v2_preview tables (PUBLISH_MODE=V2_PREVIEW, additive)",
     _m8_v2_preview),
]

LATEST_VERSION = MIGRATIONS[-1][0]


# =========================================================
# MIGRATION DRIVER
# =========================================================

def migration_status(path=None):
    """Read-only report. Never changes the database."""
    path = Path(path) if path else get_db_path()

    report = {
        "path": str(path),
        "exists": path.exists() and path.stat().st_size > 0,
        "version": 0,
        "latest": LATEST_VERSION,
        "pending": [m[0] for m in MIGRATIONS],
        "problems": [],
        "notes": [],
        "counts": {},
        "columns_to_add": {},
    }

    if not report["exists"]:
        return report

    with connection(path, set_wal=False) as conn:
        report["problems"], report["notes"] = inspect_schema_details(conn)
        report["version"] = current_version(conn)
        report["pending"] = [
            m[0] for m in MIGRATIONS if m[0] > report["version"]
        ]
        report["counts"] = table_counts(conn)

        for table, (_req, additive) in SCHEMAS.items():
            if table_exists(conn, table):
                missing = sorted(set(additive) - table_columns(conn, table))
                if missing:
                    report["columns_to_add"][table] = missing

    return report


def migrate(path=None, backup_dir=None, backup=True):
    """
    Bring the database to the latest schema version. Returns a report.
    Raises SchemaMismatchError / BackupError / MigrationError and leaves
    the database untouched when anything is unexpected.
    """
    path = Path(path) if path else get_db_path()
    existed = path.exists() and path.stat().st_size > 0

    report = {
        "path": str(path),
        "fresh": not existed,
        "applied": [],
        "backup": None,
        "notes": [],
        "counts_before": {},
        "counts_after": {},
    }

    if existed:
        status = migration_status(path)

        if status["problems"]:
            raise SchemaMismatchError(
                "The existing database schema differs from the known "
                "layouts. NOTHING was changed. Differences:\n  - "
                + "\n  - ".join(status["problems"])
            )

        if not status["pending"]:
            report["counts_after"] = status["counts"]
            return report

        report["counts_before"] = status["counts"]
        report["notes"] = status["notes"]

        if backup:
            report["backup"] = backup_database(
                path,
                backup_dir=backup_dir,
                label=f"pre-v{LATEST_VERSION}",
            )

    pending = [
        m for m in MIGRATIONS
        if not existed or m[0] > status["version"]
    ]

    conn = connect(path)

    try:
        conn.execute("BEGIN IMMEDIATE")

        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
            """)

            for version, name, function in pending:
                function(conn)

                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations "
                    "(version, name, applied_at) VALUES (?, ?, ?)",
                    (
                        version,
                        name,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )

                report["applied"].append(version)

            counts_after = table_counts(conn)

            for table, before in report["counts_before"].items():
                if counts_after.get(table, 0) != before:
                    raise MigrationError(
                        f"Row count changed in {table}: "
                        f"{before} -> {counts_after.get(table)}. "
                        "Rolled back."
                    )

            report["counts_after"] = counts_after
            conn.execute("COMMIT")

        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    finally:
        conn.close()

    logger.info(
        "Database migrated to v%s (applied %s); rows %s",
        LATEST_VERSION,
        report["applied"],
        report["counts_after"],
    )

    return report


_ready_paths = set()


def ensure_ready(path=None, auto_migrate=None):
    """
    Called lazily by the application. Migrates once per process per path
    (or only verifies, when DB_AUTO_MIGRATE=false).
    """
    path = Path(path) if path else get_db_path()
    key = str(path.resolve())

    if key in _ready_paths:
        return

    if auto_migrate is None:
        from config import DB_AUTO_MIGRATE
        auto_migrate = DB_AUTO_MIGRATE

    if auto_migrate:
        migrate(path)
    else:
        status = migration_status(path)

        if status["problems"] or status["pending"]:
            raise MigrationError(
                "DB_AUTO_MIGRATE is false but the database needs "
                f"attention: pending={status['pending']} "
                f"problems={status['problems']}. "
                "Run `python db.py --migrate` deliberately."
            )

    _ready_paths.add(key)


def reset_ready_cache():
    _ready_paths.clear()


# =========================================================
# SUBSCRIBERS
# =========================================================

def save_subscriber(chat_id, path=None):
    ensure_ready(path)

    with transaction(path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO subscribers (chat_id, created_at) "
            "VALUES (?, datetime('now'))",
            (int(chat_id),),
        )
        # A user who sends /start again wants messages again.
        conn.execute(
            "UPDATE subscribers SET blocked_at = NULL WHERE chat_id = ?",
            (int(chat_id),),
        )


def get_subscribers(path=None, include_blocked=False):
    ensure_ready(path)

    query = "SELECT chat_id FROM subscribers"

    if not include_blocked:
        query += " WHERE blocked_at IS NULL"

    with connection(path) as conn:
        return [row[0] for row in conn.execute(query).fetchall()]


def mark_subscriber_blocked(chat_id, path=None):
    """Stop sending to a chat that blocked the bot. The row is kept."""
    ensure_ready(path)

    with transaction(path) as conn:
        conn.execute(
            "UPDATE subscribers SET blocked_at = datetime('now') "
            "WHERE chat_id = ? AND blocked_at IS NULL",
            (int(chat_id),),
        )


# =========================================================
# USER STATISTICS (aggregate counts only)
# =========================================================
#
# "Started" users are the private chats stored in `subscribers` by /start.
# Activity is recorded in a small additive table created lazily with
# CREATE TABLE IF NOT EXISTS (no schema migration; older code ignores it).
# Group and channel chats have negative ids and are never counted.

def _utc_now():
    return datetime.now(timezone.utc)


def _parse_stamp(value):
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed


def record_user_activity(user_id, path=None, now=None):
    """Remember that a private-chat user used the bot just now."""
    user_id = int(user_id)

    if user_id <= 0:
        return

    ensure_ready(path)
    stamp = (now or _utc_now()).isoformat()

    with transaction(path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS user_activity ("
            "user_id INTEGER PRIMARY KEY, "
            "first_seen_at TEXT NOT NULL, "
            "last_seen_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO user_activity (user_id, first_seen_at, last_seen_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_seen_at = excluded.last_seen_at",
            (user_id, stamp, stamp),
        )


def get_user_stats(path=None, now=None):
    """
    Aggregate user counts. Never returns ids or personal data.

    total       unique private chats that started the bot
    new_7d      of those, first started within 7 days
    active_30d  of those, used a command within 30 days (tracked since
                `tracking_since`; earlier activity is unknown)
    subscribed  of those, not marked as having blocked the bot
    """
    ensure_ready(path)
    now = now or _utc_now()
    week = now - timedelta(days=7)
    month = now - timedelta(days=30)

    with connection(path) as conn:
        started = conn.execute(
            "SELECT chat_id, created_at, blocked_at FROM subscribers "
            "WHERE chat_id > 0"
        ).fetchall()

        has_activity = conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='user_activity'"
        ).fetchone()

        activity = (
            conn.execute(
                "SELECT user_id, first_seen_at, last_seen_at "
                "FROM user_activity"
            ).fetchall()
            if has_activity else []
        )

    started_ids = {row[0] for row in started}

    new_7d = 0

    for row in started:
        created = _parse_stamp(row[1])

        if created is not None and created >= week:
            new_7d += 1

    active = set()
    first_seen = []

    for user_id, first, last in activity:
        stamp = _parse_stamp(first)

        if stamp is not None:
            first_seen.append(stamp)

        last_stamp = _parse_stamp(last)

        if (
            user_id in started_ids
            and last_stamp is not None
            and last_stamp >= month
        ):
            active.add(user_id)

    return {
        "total": len(started_ids),
        "new_7d": new_7d,
        "active_30d": len(active),
        "subscribed": sum(1 for row in started if row[2] is None),
        "tracking_since": (
            min(first_seen).date().isoformat() if first_seen else None
        ),
    }


# =========================================================
# CLI
# =========================================================

def _main(argv):
    if not argv or argv[0] not in ("--check", "--backup", "--migrate"):
        print(__doc__)
        return 2

    action = argv[0]
    path = Path(argv[1]) if len(argv) > 1 else get_db_path()

    logging.basicConfig(level=logging.INFO)

    try:
        if action == "--check":
            print(json.dumps(migration_status(path), indent=2))
            return 0

        if action == "--backup":
            print(json.dumps(backup_database(path), indent=2))
            return 0

        print(json.dumps(migrate(path), indent=2, default=str))
        return 0

    except MigrationError as exc:
        print(f"STOPPED, database unchanged:\n{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
