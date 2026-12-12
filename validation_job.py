"""
Historical validation job (CRYPTO ONLY): replays the LIVE engines over the
1m candles already collected, reports what that would have produced, and
changes nothing else. It is meant to run in the collector's own Railway
service, next to its own volume.

    python validation_job.py [--market CRYPTO] [--step-minutes 5]
                             [--days N] [--execution MODEL|REFERENCE]
                             [--run-name NAME]

Fixed locations (not command-line options, so they cannot be redirected):

    candles   /data/candles      read only (CSV files and manifest.json)
    outputs   /data/validation   a NEW folder per run; nothing existing is
                                 overwritten

Guarantees, each covered by tests/test_validation_job.py:

* The candle files and manifest.json are only read. Their SHA-256 and
  size/mtime are recorded before the run, watched while it runs and compared
  after it. Any change stops the job at once (exit 3).
* The database it uses is created NEW and EMPTY inside the run folder
  (schema only). It never opens the bot's database, a copy of it, or a
  production database, and refuses to start if a bot variable is present
  (TELEGRAM_BOT_TOKEN, DATABASE_PATH, ADMIN_CHAT_IDS, SHADOW_ENABLED).
* No network: socket connections are blocked for the whole run.
* An existing run folder is never reused or modified.
* No strategy parameter is read from anywhere but the unchanged code; the
  engines are replayed exactly as they are.

Interruption (SIGTERM from a redeploy or restart, or SIGKILL):

* STATUS.json stays RUNNING. It is only ever COMPLETE after the report is in
  its final place, so RUNNING with no live process means "interrupted".
* No valid report/ folder exists: the report is built in report_tmp and
  renamed to report only for a COMPLETE run.
* The run's tmp/ folder (scratch files of the replay) MAY REMAIN and is NOT
  deleted automatically. Before deleting it, check that no process of this
  service is still running; removing files under a live run would corrupt
  it. empty.db and STATUS.json also remain. A run folder is never reused:
  start a new run with another --run-name.
* The job installs no signal handler on purpose: a handler could not make a
  killed run safer, and it must never write COMPLETE.

Exit codes: 0 done, 2 refused, 3 candle files changed, 4 failed.
The report states that results come from candles in the volume, and every
figure is DESCRIPTIVE ONLY: not evidence of an edge, not a promise of profit.
"""

import argparse
import hashlib
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

EXIT_OK, EXIT_REFUSED, EXIT_CHANGED, EXIT_FAILED = 0, 2, 3, 4
CANDLES_DIR = Path("/data/candles")
WORK_ROOT = Path("/data/validation")
FORBIDDEN_ENV = ("TELEGRAM_BOT_TOKEN", "DATABASE_PATH", "ADMIN_CHAT_IDS",
                 "SHADOW_ENABLED")
BEGIN = "===== VALIDATION REPORT BEGIN ====="
END = "===== VALIDATION REPORT END ====="
WATCH_SECONDS = 2.0
REPORT_LINE_LIMIT = 80
STATUS_FILE = "STATUS.json"
REPORT_TMP = "report_tmp"          # only ever a work-in-progress folder
REPORT_DIR = "report"              # exists ONLY for a COMPLETE run
REPORT_INCOMPLETE = "report_INCOMPLETE"


class Refused(Exception):
    pass


def sha256_file(path):
    digest = hashlib.sha256()

    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)

    return digest.hexdigest()


def candle_files(candles_dir):
    candles_dir = Path(candles_dir)
    return sorted(p for p in candles_dir.iterdir() if p.is_file())


def signature(path):
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns)


def snapshot(candles_dir):
    """{name: (sha256, size, mtime_ns)} of every file in the candle folder."""
    return {p.name: (sha256_file(p),) + signature(p)
            for p in candle_files(candles_dir)}


def database_files(folder):
    return [p.name for p in Path(folder).rglob("*") if p.is_file()
            and p.name.lower().endswith(
                (".db", ".sqlite", ".sqlite3", "-wal", "-shm"))]


class Watcher(threading.Thread):
    """Stops the job the moment a candle file's size or mtime changes."""

    def __init__(self, candles_dir, expected, on_change, interval=None):
        super().__init__(daemon=True)
        self.candles_dir = Path(candles_dir)
        self.expected = {n: v[1:] for n, v in expected.items()}
        self.on_change = on_change
        self.interval = interval or WATCH_SECONDS
        self._halt = threading.Event()
        self.changed = None

    def check(self):
        current = {}

        try:
            for path in candle_files(self.candles_dir):
                current[path.name] = signature(path)
        except Exception:
            # a file vanished or the folder became unreadable: not "fine"
            self.changed = ["<candle folder unreadable or file removed>"]
            return False

        if current != self.expected:
            self.changed = sorted(
                set(current) ^ set(self.expected)
                | {n for n in current
                   if n in self.expected and current[n] != self.expected[n]})
            return False

        return True

    def run(self):
        while not self._halt.wait(self.interval):
            if not self.check():
                self.on_change(self.changed)
                return

    def stop(self):
        self._halt.set()


def write_status(run_dir, status, **extra):
    """
    Durable run state, replaced atomically. The run folder is only a valid
    result when STATUS.json says COMPLETE and `report/` exists; RUNNING that
    nobody is working on any more means the run was interrupted.
    """
    record = {"status": status,
              "updated_utc": datetime.now(timezone.utc).isoformat(), **extra}
    run_dir = Path(run_dir)
    temp = run_dir / (STATUS_FILE + ".tmp")
    temp.write_text(json.dumps(record, indent=2, sort_keys=True))
    os.replace(temp, run_dir / STATUS_FILE)


def quarantine_partial_report(run_dir):
    """Rename a work-in-progress report so it cannot pass for a result."""
    work = Path(run_dir) / REPORT_TMP

    if work.exists():
        target = Path(run_dir) / REPORT_INCOMPLETE

        if target.exists():
            return None

        os.replace(work, target)
        return target

    return None


def default_on_change(names):
    print(f"CANDLE FILES CHANGED DURING THE RUN: {names}. Stopping.",
          file=sys.stderr, flush=True)
    os._exit(EXIT_CHANGED)


class NoNetwork:
    """Blocks every socket connection for the duration of the run."""

    def __enter__(self):
        self._connect = socket.socket.connect
        self._create = socket.create_connection

        def blocked(*args, **kwargs):
            raise RuntimeError("network access is disabled in this job")

        socket.socket.connect = blocked
        socket.create_connection = blocked
        return self

    def __exit__(self, *exc):
        socket.socket.connect = self._connect
        socket.create_connection = self._create
        return False


def refusal(text):
    print(f"REFUSED: {text}", file=sys.stderr)
    return EXIT_REFUSED


def check_inputs(candles_dir, work_root, environ, market, run_dir):
    present = [n for n in FORBIDDEN_ENV if environ.get(n)]

    if present:
        raise Refused("bot variable(s) present in this service: "
                      + ", ".join(present))

    candles_dir, work_root = Path(candles_dir), Path(work_root)

    if not candles_dir.is_dir():
        raise Refused("the candle folder does not exist")

    resolved_c, resolved_w = candles_dir.resolve(), work_root.resolve()

    if resolved_w == resolved_c or resolved_c in resolved_w.parents \
            or resolved_w in resolved_c.parents:
        raise Refused("the output folder must be separate from the candles")

    if database_files(candles_dir):
        raise Refused("the candle folder contains a SQLite database")

    if run_dir.exists():
        raise Refused(f"run folder {run_dir.name} already exists "
                      "(never reused or overwritten)")

    files = {p.name for p in candle_files(candles_dir)}
    wanted = [n for n in files if n.startswith(f"{market}_")
              and n.endswith(".csv")]

    if not wanted:
        raise Refused(f"no {market} candle files found")

    if "manifest.json" not in files:
        raise Refused("manifest.json is missing (data origin unproven)")

    try:
        manifest = json.loads((candles_dir / "manifest.json").read_text())
        entries = manifest["datasets"]
    except (ValueError, KeyError, OSError):
        raise Refused("manifest.json is not readable") from None

    for name in wanted:
        entry = entries.get(name)

        if not entry:
            raise Refused(f"{name} has no manifest entry")

        if entry.get("sha256") != sha256_file(candles_dir / name):
            raise Refused(f"{name} does not match its manifest SHA-256")

    return wanted, entries


def create_empty_database(path):
    """A NEW, EMPTY database (schema only) at `path`; nothing is copied."""
    import db

    previous = os.environ.get("DATABASE_PATH")
    os.environ["DATABASE_PATH"] = str(path)

    try:
        db.reset_ready_cache()
        db.ensure_ready()
    finally:
        if previous is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = previous

        db.reset_ready_cache()


def tree(root):
    root = Path(root)
    return {str(p.relative_to(root)): p.stat().st_size
            for p in sorted(root.rglob("*")) if p.is_file()}


def build_summary(run_dir, before, after, files, entries, args, seconds):
    lines = [BEGIN, "STATUS: COMPLETE",
             f"market {args.market} | step {args.step_minutes} min | "
             f"days {args.days or 'all'} | execution {args.execution} | "
             f"{seconds:.0f} s",
             "all figures are DESCRIPTIVE ONLY: not evidence of an edge, "
             "not a promise of profit",
             "candles: read only, from the collector volume. Source per "
             "manifest:"]

    for name in files:
        lines.append(f"  {name}: {entries[name].get('source', 'n/a')}")

    unchanged = before == after
    lines.append(f"candle files unchanged: {unchanged} "
                 f"({len(before)} files hashed before and after)")
    created = tree(run_dir)
    lines.append("files created: " + ", ".join(
        f"{n} ({s} B)" for n, s in created.items()))
    report = Path(run_dir) / REPORT_DIR / "report.md"

    if report.exists():
        body = report.read_text().splitlines()
        lines.append("--- report.md ---")
        lines.extend(body[:REPORT_LINE_LIMIT])

        if len(body) > REPORT_LINE_LIMIT:
            lines.append(f"... {len(body) - REPORT_LINE_LIMIT} more lines "
                         "in report.md")

    lines.append(END)
    return "\n".join(lines)


def main(argv=None, environ=None, candles_dir=None, work_root=None,
         on_change=default_on_change, run=None, clock=time.monotonic):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--market", default="CRYPTO", choices=["CRYPTO"])
    parser.add_argument("--step-minutes", type=int, default=5)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--execution", choices=["MODEL", "REFERENCE"],
                        default="MODEL")
    parser.add_argument("--run-name", default=None)
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    candles_dir = Path(candles_dir or CANDLES_DIR)
    work_root = Path(work_root or WORK_ROOT)

    if args.step_minutes < 1 or (args.days is not None and args.days < 1):
        return refusal("--step-minutes and --days must be positive")

    name = args.run_name if args.run_name is not None else \
        datetime.now(timezone.utc).strftime("run_%Y%m%dT%H%M%SZ")

    if not name.replace("_", "").replace("-", "").isalnum():
        return refusal("--run-name may only hold letters, digits, - and _")

    run_dir = work_root / name

    try:
        files, entries = check_inputs(
            candles_dir, work_root, environ, args.market, run_dir)
    except Refused as error:
        return refusal(str(error))

    before = snapshot(candles_dir)
    run_dir.mkdir(parents=True)
    (run_dir / "tmp").mkdir()
    hashes = {n: v[0] for n, v in before.items()}
    write_status(run_dir, "RUNNING", candle_sha256_before=hashes)

    def stop_now(names):
        # Called by the watcher thread right before the process is killed
        # (os._exit): leave an unmistakable record first. Best effort; if
        # even this fails STATUS.json still says RUNNING, i.e. not complete.
        try:
            quarantine_partial_report(run_dir)
            write_status(run_dir, "CANDLES_CHANGED", exit_code=EXIT_CHANGED,
                         changed=names, candle_sha256_before=hashes)
        except Exception:
            pass

        shutil.rmtree(run_dir / "tmp", ignore_errors=True)

        on_change(names)

    started = clock()
    watcher = Watcher(candles_dir, before, stop_now)
    watcher.start()
    previous_tmp = tempfile.tempdir
    tempfile.tempdir = str(run_dir / "tmp")
    code, failure = EXIT_OK, None

    try:
        empty_db = run_dir / "empty.db"
        create_empty_database(empty_db)

        import shadow_validate

        # The replay's first steps have too little history and the engines
        # log each of those handled errors with a traceback (about 500 per
        # symbol); that would bury the report in the service log. Only
        # ERROR-level records are silenced, and only during the run.
        logging.disable(logging.ERROR)

        with NoNetwork():
            result = (run or shadow_validate.run_validation)(
                empty_db, candles_dir, backfill=True,
                step_minutes=args.step_minutes, days=args.days,
                execution=args.execution, market=args.market)

        shadow_validate.write_outputs(result, run_dir / REPORT_TMP)
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
        print(f"FAILED: {failure}", file=sys.stderr)
        code = EXIT_FAILED
    finally:
        logging.disable(logging.NOTSET)
        watcher.stop()
        tempfile.tempdir = previous_tmp

        try:
            (run_dir / "tmp").rmdir()
        except OSError:
            pass

    # Integrity is checked whether or not the engine succeeded.
    after = snapshot(candles_dir)
    changed = before != after or bool(watcher.changed)

    if changed:
        quarantine_partial_report(run_dir)
        write_status(run_dir, "CANDLES_CHANGED", exit_code=EXIT_CHANGED,
                     candle_sha256_before=hashes,
                     candle_sha256_after={n: v[0] for n, v in after.items()})
        print("CANDLE FILES CHANGED: stopping, report withheld.",
              file=sys.stderr)
        return EXIT_CHANGED

    if code != EXIT_OK:
        quarantine_partial_report(run_dir)
        write_status(run_dir, "FAILED", exit_code=code, reason=failure,
                     candle_sha256_before=hashes, candles_unchanged=True)
        print("\n".join([
            BEGIN, "STATUS: FAILED - there is NO valid report for this run",
            f"reason: {failure}", "candle files unchanged: True",
            f"run folder: {run_dir.name} (see STATUS.json)", END]))
        return code

    # COMPLETE is written last, after the report is in its final place.
    os.replace(run_dir / REPORT_TMP, run_dir / REPORT_DIR)
    write_status(run_dir, "COMPLETE", exit_code=EXIT_OK,
                 candle_sha256_before=hashes,
                 candle_sha256_after={n: v[0] for n, v in after.items()},
                 candles_unchanged=True)
    print(build_summary(run_dir, before, after, files, entries, args,
                        clock() - started))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
