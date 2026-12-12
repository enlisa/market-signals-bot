"""
Historical collector job (CRYPTO ONLY, first milestone): collect, verify and
print ONE compact report to the log. Intended to run in its own Railway
service with its own volume; it never opens a database.

    python collector_job.py --out-dir /data/candles --days 30

* Collects the configured crypto symbols with market_data_collector
  (incremental: an existing, unmodified dataset is extended).
* Re-verifies every file from the file itself (dataset_verify): SHA-256
  against the manifest, gaps, coverage, duplicates.
* Prints a report between BEGIN/END markers: coverage, gaps, SHA-256,
  actual storage. Never prints a secret, a row or a signal.
* Refuses to run if any bot variable is present in the environment
  (TELEGRAM_BOT_TOKEN, DATABASE_PATH, ADMIN_CHAT_IDS, SHADOW_ENABLED) or if
  the output folder holds a SQLite database.

Exit codes: 0 verified, 2 refused, 4 incomplete or not verified.
"""

import argparse
import contextlib
import io
import os
import shutil
import sys
from pathlib import Path

import config
import dataset_verify as dv
import market_data_collector as mc

EXIT_OK, EXIT_REFUSED, EXIT_INCOMPLETE = 0, 2, 4
MAX_DAYS = 30            # first milestone only; a longer run needs approval
FORBIDDEN_ENV = ("TELEGRAM_BOT_TOKEN", "DATABASE_PATH", "ADMIN_CHAT_IDS",
                  "SHADOW_ENABLED")
BEGIN = "===== COLLECTOR REPORT BEGIN ====="
END = "===== COLLECTOR REPORT END ====="


def refusal(text):
    print(f"REFUSED: {text}", file=sys.stderr)
    return EXIT_REFUSED


def database_files(folder):
    folder = Path(folder)

    if not folder.is_dir():
        return []

    return [p.name for p in folder.rglob("*")
            if p.is_file() and p.name.lower().endswith(
                (".db", ".sqlite", ".sqlite3", "-wal", "-shm"))]


def mb(size):
    return f"{size / 1_000_000:.2f} MB"


def build_report(out_dir, rc, results, source_label, days, disk):
    lines = [BEGIN,
             f"data source: {source_label}",
             f"requested days: {days} | collector exit code: {rc}"]
    total_bytes = total_rows = 0
    all_ok = True

    for r in results:
        path = Path(out_dir) / r["file"]
        size = path.stat().st_size if path.exists() else 0
        total_bytes += size
        total_rows += r.get("candles", 0)
        all_ok = all_ok and r["suitable"]
        state = "SUITABLE" if r["suitable"] else "NOT SUITABLE"
        lines.append(f"{r['file']}: {state}")

        if "candles" in r:
            lines.append(
                f"  candles {r['candles']} | {r['first_candle']} .. "
                f"{r['last_candle']} | span {r['span_days']} d")
            lines.append(
                f"  coverage {r['coverage_excluding_weekend_closure_pct']}% "
                f"| gaps {r['missing_gaps']} ({r['missing_minutes']} min, "
                f"unexplained {r['unexplained_minutes']} min) | duplicates "
                f"{r['duplicates']} | invalid OHLC {r['invalid_ohlc']}")

        lines.append(f"  size {size} bytes | sha256 {r.get('sha256', 'n/a')}")

        for reason in r["reasons"]:
            lines.append(f"  - {reason}")

    per_row = f"{total_bytes / total_rows:.1f}" if total_rows else "n/a"
    lines.append(f"storage: {total_bytes} bytes ({mb(total_bytes)}) in "
                 f"{total_rows} candles = {per_row} bytes/candle")
    lines.append(f"volume: {mb(disk.used)} used of {mb(disk.total)} "
                 f"({mb(disk.free)} free)")
    verdict = "VERIFIED" if (rc == mc.EXIT_OK and all_ok and results) \
        else "NOT VERIFIED"
    lines.append(f"verdict: {verdict}")
    lines.append(END)
    return "\n".join(lines), verdict == "VERIFIED"


def main(argv=None, environ=None, **injected):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    present = [name for name in FORBIDDEN_ENV if environ.get(name)]

    if present:
        return refusal(
            "bot variable(s) present in this service: "
            + ", ".join(present) + " (the collector must not have them)")

    if not 1 <= args.days <= MAX_DAYS:
        return refusal(f"--days must be 1..{MAX_DAYS} for this milestone")

    out_dir = Path(args.out_dir)

    if database_files(out_dir):
        return refusal("the output folder contains a SQLite database")

    injected_data = "crypto_get" in injected
    source_label = ("INJECTED TEST DATA (not market data)" if injected_data
                    else "Binance spot klines 1m (real)")
    sink = io.StringIO()

    with contextlib.redirect_stdout(sink):
        rc = mc.main(["crypto", "--out-dir", str(out_dir), "--days",
                      str(args.days), "--incremental"], **injected)

    results = []

    if out_dir.is_dir():
        manifest = mc.load_manifest(out_dir)

        for symbol in config.CRYPTO_SYMBOLS:
            name = mc.file_name("CRYPTO", symbol)
            path = out_dir / name

            if not path.exists():
                results.append({"file": name, "suitable": False,
                                "reasons": ["file is missing"]})
                continue

            try:
                results.append(dv.verify_file(
                    path, manifest["datasets"].get(name), args.days))
            except Exception as error:      # report, never crash silently
                results.append({"file": name, "suitable": False,
                                "reasons": [f"verification failed: "
                                            f"{type(error).__name__}"]})

    disk = shutil.disk_usage(out_dir if out_dir.exists() else ".")
    text, verified = build_report(
        out_dir, rc, results, source_label, args.days, disk)
    print(text)

    if rc == mc.EXIT_REFUSED:
        return EXIT_REFUSED

    return EXIT_OK if verified else EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
