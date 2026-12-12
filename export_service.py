"""
Read-only data export for the admin /export command.

PAPER TRADING ONLY. Nothing here writes to, migrates or deletes anything in
the live database:

  * the database is opened with SQLite URI mode=ro and query_only=ON;
  * all tables are read inside ONE read transaction, so the CSV files are a
    consistent snapshot even while the bot is writing;
  * every column that exists is exported exactly as stored, including the
    legacy `event_price` (NULL becomes an empty CSV cell);
  * the optional SQLite copy is made with SQLite's online backup API into a
    temporary folder; personal tables (subscribers, user_activity) are
    emptied in the COPY only, never in the source, and every table's row
    count is verified against the source before delivery. The copy is
    NOT a full production restore backup.

No token, environment variable or file path is written to any output.
"""

import csv
import gzip
import hashlib
import io
import json
import shutil
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

EXPORT_VERSION = 1

# Historical data. Columns are discovered from the database itself, so
# nothing is dropped when the schema grows (or when a legacy column exists).
EXPORT_TABLES = ("tracked_signals", "signal_events")

# Personal data: emptied in the optional SQLite copy only.
PRIVATE_TABLES = ("subscribers", "user_activity")

# Telegram bots may upload at most 50 MB; keep a margin.
MAX_UPLOAD_BYTES = 45 * 1024 * 1024


class ExportError(Exception):
    """Safe-to-show failure (the message never contains paths or secrets)."""


def _stamp(now=None):
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    digest = hashlib.sha256()

    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)

    return digest.hexdigest()


def open_readonly(db_path):
    """
    Open the database strictly read-only.

    The path is percent-encoded before it goes into the SQLite URI, so
    characters such as '#', '?', '%', '&', spaces or non-ASCII letters can
    neither cut the path short nor smuggle in URI parameters (which would
    drop mode=ro and could create a stray file). After opening, SQLite is
    asked which file it really opened and that must be the intended one.
    """
    path = Path(db_path)

    if not path.is_file() or path.stat().st_size == 0:
        raise ExportError("The database file was not found.")

    resolved = path.resolve()

    try:
        conn = sqlite3.connect(
            f"file:{quote(str(resolved), safe='/')}?mode=ro", uri=True,
            timeout=30, isolation_level=None)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        opened = conn.execute("PRAGMA database_list").fetchone()[2]
    except sqlite3.Error:
        raise ExportError("The database could not be opened read-only.") \
            from None

    if not opened or Path(opened).resolve() != resolved:
        conn.close()
        raise ExportError("The database could not be opened read-only.")

    return conn


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _count(conn, table):
    """Independent row count, taken in the same read transaction."""
    return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]


def _columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _csv_bytes(columns, rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)

    for row in rows:
        writer.writerow(["" if v is None else v for v in row])

    return buffer.getvalue().encode("utf-8")


def event_price_facts(conn):
    """Facts about the legacy event_price column (for the manifest)."""
    columns = _columns(conn, "signal_events") \
        if "signal_events" in _tables(conn) else []
    facts = {
        "event_price_column_present": "event_price" in columns,
        "price_column_present": "price" in columns,
        "event_price_non_null": None,
        "event_price_differs_from_price": None,
    }

    if "event_price" in columns:
        facts["event_price_non_null"] = conn.execute(
            "SELECT COUNT(*) FROM signal_events "
            "WHERE event_price IS NOT NULL").fetchone()[0]

        if "price" in columns:
            facts["event_price_differs_from_price"] = conn.execute(
                "SELECT COUNT(*) FROM signal_events WHERE event_price "
                "IS NOT NULL AND price IS NOT NULL "
                "AND ABS(event_price - price) > 1e-9").fetchone()[0]

    return facts


def export_signals_zip(db_path, dest_dir, now=None):
    """
    Write marketscope-export-<UTC>.zip (tracked_signals.csv,
    signal_events.csv, manifest.json) into dest_dir. Returns a dict.
    """
    now = now or datetime.now(timezone.utc)
    dest_dir = Path(dest_dir)
    conn = open_readonly(db_path)
    files, manifest_tables = {}, {}

    try:
        conn.execute("BEGIN")                  # one consistent snapshot
        present = _tables(conn)
        missing = [t for t in EXPORT_TABLES if t not in present]

        if missing:
            raise ExportError(
                "The database does not contain the signal tables.")

        for table in EXPORT_TABLES:
            columns = _columns(conn, table)
            rows = conn.execute(
                f"SELECT * FROM {table} ORDER BY id").fetchall()
            source_count = _count(conn, table)

            # Independent cross-check: the rows exported must equal the
            # table's own COUNT(*) inside the same snapshot.
            if len(rows) != source_count:
                raise ExportError(
                    "Export verification failed (source row count).")

            data = _csv_bytes(columns, rows)
            files[f"{table}.csv"] = data
            manifest_tables[table] = {
                "file": f"{table}.csv", "rows": len(rows),
                "source_row_count": source_count,
                "columns": columns, "sha256": _sha256_bytes(data),
            }

        facts = event_price_facts(conn)
        conn.execute("COMMIT")
    finally:
        conn.close()

    manifest = {
        "export_version": EXPORT_VERSION,
        "exported_at_utc": now.astimezone(timezone.utc).isoformat(),
        "source": "MarketScope signals database (read-only snapshot)",
        "tables": manifest_tables,
        "event_price": facts,
        "notes": [
            "Every column found in the database is exported unchanged.",
            "NULL values are written as empty cells.",
            "Subscriber and user tables are not included.",
            "This export is NOT a restore backup of the production "
            "database.",
            "Paper trading data only.",
        ],
    }
    files["manifest.json"] = json.dumps(
        manifest, indent=2, sort_keys=True).encode("utf-8")

    path = dest_dir / f"marketscope-export-{_stamp(now)}.zip"

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)

    if path.stat().st_size > MAX_UPLOAD_BYTES:
        path.unlink()
        raise ExportError("The export is larger than Telegram's upload "
                          "limit.")

    # Verify what was written, not what was intended.
    verify_zip(path, manifest)

    return {
        "path": path, "bytes": path.stat().st_size,
        "sha256": _sha256_file(path),
        "rows": {t: v["rows"] for t, v in manifest_tables.items()},
        "event_price": facts,
    }


def verify_zip(path, manifest):
    with zipfile.ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise ExportError("The export archive failed verification.")

        for table, info in manifest["tables"].items():
            data = archive.read(info["file"])

            if _sha256_bytes(data) != info["sha256"]:
                raise ExportError("Export verification failed (hash).")

            lines = list(csv.reader(io.StringIO(data.decode("utf-8"))))

            if lines[0] != info["columns"] or len(lines) - 1 != info["rows"]:
                raise ExportError("Export verification failed (rows).")

            # The table's own COUNT(*), when recorded, must match too.
            if info.get("source_row_count", info["rows"]) != len(lines) - 1:
                raise ExportError(
                    "Export verification failed (source row count).")


def _row_counts(conn):
    """Row count of every table (sqlite_* internals excluded)."""
    return {
        table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        for table in sorted(_tables(conn))
        if not table.startswith("sqlite_")
    }


def expected_copy_counts(source_counts):
    """Source counts, with the personal tables expected to be emptied."""
    return {
        table: (0 if table in PRIVATE_TABLES else count)
        for table, count in source_counts.items()
    }


def export_sqlite_copy(db_path, dest_dir, now=None):
    """
    Consistent copy via the online backup API, gzip-compressed. Personal
    tables are emptied in the COPY only. The copy is integrity-checked and
    EVERY table's row count is compared with the source, counted inside the
    same read transaction as the backup (so concurrent writes cannot cause
    a false mismatch). Any difference raises ExportError and no file is
    returned.

    THE COPY IS NOT A RESTORE BACKUP: subscribers and user_activity are
    emptied in it.
    """
    now = now or datetime.now(timezone.utc)
    dest_dir = Path(dest_dir)
    plain = dest_dir / f"marketscope-backup-{_stamp(now)}.db"
    compressed = Path(str(plain) + ".gz")
    source = open_readonly(db_path)
    target = sqlite3.connect(str(plain))

    try:
        try:
            source.execute("BEGIN")       # snapshot shared by count + copy
            source_counts = _row_counts(source)
            source_columns = {
                t: _columns(source, t) for t in source_counts}
            source.backup(target)         # one step, same snapshot
            source.execute("COMMIT")
        except sqlite3.Error:
            target.close()
            plain.unlink(missing_ok=True)
            raise ExportError("The database copy could not be created.") \
                from None
        finally:
            source.close()

        try:
            target.isolation_level = None
            tables = _tables(target)
            scrubbed = []

            for table in PRIVATE_TABLES:
                if table in tables:
                    target.execute(f"DELETE FROM {table}")
                    scrubbed.append(table)

            target.execute("VACUUM")
            integrity = target.execute(
                "PRAGMA integrity_check").fetchone()[0]

            if integrity != "ok":
                raise ExportError("The database copy failed its "
                                  "integrity check.")

            for table in EXPORT_TABLES:
                if _columns(target, table) != source_columns.get(table):
                    raise ExportError("The database copy lost columns.")

            copy_counts = _row_counts(target)

            if copy_counts != expected_copy_counts(source_counts):
                raise ExportError(
                    "The database copy does not match the source row "
                    "counts; nothing was sent.")
        finally:
            target.close()

        with open(plain, "rb") as src, gzip.open(compressed, "wb") as dst:
            shutil.copyfileobj(src, dst)

        if compressed.stat().st_size > MAX_UPLOAD_BYTES:
            raise ExportError("The database copy is larger than "
                              "Telegram's upload limit.")
    except BaseException:
        compressed.unlink(missing_ok=True)
        raise
    finally:
        plain.unlink(missing_ok=True)

    return {
        "path": compressed, "bytes": compressed.stat().st_size,
        "sha256": _sha256_file(compressed),
        "rows": {t: copy_counts[t] for t in EXPORT_TABLES},
        "source_counts": source_counts, "copy_counts": copy_counts,
        "counts_verified": True,
        "emptied_in_copy_only": scrubbed,
    }
