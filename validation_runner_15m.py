"""
Runner for the historical validation of M15_ONLY_V1 (CRYPTO only).

STATUS: PREPARED AND TESTED ON SYNTHETIC DATA ONLY. It has never been run on
real candles; running it needs a separate written approval, whose reference
must be passed on the command line (--approval-ref) and is stored in the
manifest. It is NOT wired into validation_job.py (the LEGACY runner is
byte-identical); it re-uses that file's read-only guards.

    python validation_runner_15m.py --run-name NAME --data-label REAL|SYNTHETIC
        --approval-ref TEXT [--latency-seconds 0,30,60] [--days N]
    python validation_runner_15m.py --verify RUN_FOLDER

Guarantees (each covered by tests/test_m15_runner.py)
  * Strategy parameters are never read from the command line: the replay
    uses the code and configuration exactly as they are. The values that
    were in force are written to the manifest with the SHA-256 of every
    code file involved.
  * Candle files and manifest.json are only read; their SHA-256 are taken
    before and after, and every file is watched while the run is going.
  * No bot database, token or network (same refusals as validation_job).
  * A run folder is never reused.
  * STATUS.json moves RUNNING -> COMPLETE | FAILED | CANDLES_CHANGED.
    COMPLETE is written last, only when: every input file was processed, at
    least one decision was evaluated, the candle files are unchanged, the
    report files were written and re-hashed, SHA256SUMS and manifest.json
    were written, MANIFEST.sha256 matches, and report/ is in its final
    place. Anything else leaves NO report/ folder (a partial one is renamed
    report_INCOMPLETE) and the run must not be presented as valid.
  * `--verify` re-checks all of this later (tampering, missing files,
    changed candle files, status without a report).

Results are DESCRIPTIVE ONLY. They are not evidence of profitability and
say nothing about a threshold that was never calibrated. A report whose
data_label is SYNTHETIC is never a market result.

Exit codes: 0 done, 2 refused, 3 candle files changed, 4 failed.
"""

import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import config
import validation_job as vj

STRATEGY_ID = config.M15_STRATEGY_ID
RUNNER_VERSION = "1"
DATA_LABELS = ("REAL", "SYNTHETIC")
DEFAULT_LATENCIES = (0, 30, 60)
MAX_LATENCY_SECONDS = 600
OUTPUT_FILES = ("report.json", "report.md")

# Files whose content decides what a run means. Hashed into the manifest.
CODE_FILES = (
    "strategy_15m.py", "entry_rules_15m.py", "shadow_backfill_15m.py",
    "shadow_simulator_15m.py", "shadow_backfill.py", "shadow_simulator.py",
    "cost_model.py", "indicators.py", "config.py", "validation_runner_15m.py",
)

PARAMETER_NAMES = (
    "ATR_MULTIPLIER", "TP_MULTIPLES", "COOLDOWN_MINUTES", "MAX_HOLD_MINUTES",
    "CRYPTO_FEE_RATE", "CRYPTO_CANDLE_LIMIT", "ENTRY_MODEL",
)

MANIFEST_FILE = "manifest.json"
MANIFEST_HASH_FILE = "MANIFEST.sha256"
SUMS_FILE = "SHA256SUMS"
HERE = Path(__file__).resolve().parent


# =========================================================
# FINGERPRINTS
# =========================================================

def code_fingerprint(root=HERE):
    return {name: vj.sha256_file(Path(root) / name)
            for name in CODE_FILES if (Path(root) / name).is_file()}


def parameter_snapshot():
    """The strategy parameters in force: read, never set, by the runner."""
    names = sorted(n for n in dir(config) if n.startswith("M15_"))
    names += [n for n in PARAMETER_NAMES if hasattr(config, n)]

    return json.loads(json.dumps(
        {n: getattr(config, n) for n in names}, default=str,
        sort_keys=True))


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_sums(folder, names):
    lines = [f"{vj.sha256_file(Path(folder) / n)}  {n}" for n in names]
    (Path(folder) / SUMS_FILE).write_text("\n".join(lines) + "\n")

    return {n: line.split()[0] for n, line in zip(names, lines)}


def read_sums(folder):
    out = {}

    for line in (Path(folder) / SUMS_FILE).read_text().splitlines():
        digest, _, name = line.partition("  ")
        out[name] = digest

    return out


# =========================================================
# THE REPLAY (pure; candle frames in, report out)
# =========================================================

def run_replay(candles_dir, latencies, days=None, market="CRYPTO",
               data_label="SYNTHETIC"):
    """Decisions once, then one simulation per latency. No network."""
    import pandas as pd

    import shadow_backfill_15m as bf
    import shadow_validate

    store = shadow_validate.CandleStore(candles_dir)

    if store.problems:
        raise RuntimeError("unreadable candle file(s): "
                           + "; ".join(store.problems))

    frames = {k: f for k, f in store.frames.items() if k[0] == market}

    if not frames:
        raise RuntimeError(f"no {market} candle frames")

    end = max(f["open_time"].iloc[-1] for f in frames.values()) \
        + pd.Timedelta(minutes=1)
    start = None

    if days:
        start = end - pd.Timedelta(days=days)

    rows = bf.replay_decisions(frames, start=start)

    if not rows:
        raise RuntimeError("no decision was evaluated")

    grid = {}
    results_by_latency = {}

    for latency in latencies:
        results = bf.simulate_signals(rows, frames, end,
                                      latency_seconds=latency)
        results_by_latency[str(latency)] = results
        grid[str(latency)] = bf.summarize(rows, results, data_label)

    return {
        "strategy": STRATEGY_ID,
        "runner_version": RUNNER_VERSION,
        "market": market,
        "data_label": data_label,
        "descriptive_only": True,
        "disclaimer": (
            "DESCRIPTIVE ONLY. Not evidence of profitability. Threshold and "
            "weights are not calibrated. "
            + ("SYNTHETIC data: this is not a market result."
               if data_label == "SYNTHETIC"
               else "Real candles, one period, few signals.")),
        "coverage": store.coverage(),
        "files_processed": sorted(f"{m}_{s}" for m, s in frames),
        "decisions": len(rows),
        "by_latency_seconds": grid,
    }, results_by_latency


def to_markdown(report):
    lines = [f"# {report['strategy']} validation ({report['data_label']})",
             "", report["disclaimer"], "",
             f"decisions evaluated: {report['decisions']}",
             "files: " + ", ".join(report["files_processed"]), ""]

    for latency, summary in report["by_latency_seconds"].items():
        lines += [f"## latency {latency} s",
                  f"qualified {summary['qualified']}, simulated "
                  f"{summary['simulated']}, filled {summary['filled']}, "
                  f"priced {summary['priced']}",
                  f"mean gross R {summary['mean_gross_r']}, mean net R "
                  f"(estimate) {summary['mean_net_r_est']}, profit factor "
                  f"(gross) {summary['profit_factor_gross']}",
                  f"cost basis: {summary['cost_basis']}", ""]

    lines.append("Small samples carry no statistical significance.")

    return "\n".join(lines) + "\n"


# =========================================================
# VERIFY (later, independent of the run)
# =========================================================

def verify_run(run_dir, candles_dir=None):
    """List of problems; an empty list means the run is internally valid."""
    run_dir = Path(run_dir)
    problems = []

    try:
        status = json.loads((run_dir / vj.STATUS_FILE).read_text())
    except (OSError, ValueError):
        return ["STATUS.json missing or unreadable"]

    if status.get("status") != "COMPLETE":
        return [f"status is {status.get('status')}, not COMPLETE: "
                "no valid report"]

    report = run_dir / vj.REPORT_DIR

    if not report.is_dir():
        return ["status COMPLETE but report/ is missing"]

    for name in (MANIFEST_FILE, MANIFEST_HASH_FILE, SUMS_FILE,
                 *OUTPUT_FILES):
        if not (report / name).is_file():
            problems.append(f"{name} missing")

    if problems:
        return problems

    manifest_text = (report / MANIFEST_FILE).read_text()
    stored = (report / MANIFEST_HASH_FILE).read_text().split()[0]

    if sha256_text(manifest_text) != stored:
        problems.append("manifest.json does not match MANIFEST.sha256")

    if status.get("manifest_sha256") != stored:
        problems.append("STATUS.json manifest_sha256 differs")

    for name, digest in read_sums(report).items():
        path = report / name

        if not path.is_file() or vj.sha256_file(path) != digest:
            problems.append(f"{name} does not match SHA256SUMS")

    manifest = json.loads(manifest_text)

    if manifest.get("complete") is not True:
        problems.append("manifest does not say complete")

    for name, entry in manifest.get("inputs", {}).items():
        if entry["sha256_before"] != entry["sha256_after"]:
            problems.append(f"{name} changed during the run")

        if candles_dir is not None:
            path = Path(candles_dir) / name

            if not path.is_file() or vj.sha256_file(path) != \
                    entry["sha256_before"]:
                problems.append(f"{name} differs from the run's input")

    return problems


# =========================================================
# MAIN
# =========================================================

def parse_latencies(text):
    try:
        values = [int(x) for x in str(text).split(",") if x.strip() != ""]
    except ValueError:
        raise vj.Refused("--latency-seconds must be integers") from None

    if not values or any(v < 0 or v > MAX_LATENCY_SECONDS for v in values):
        raise vj.Refused("--latency-seconds must be 0..%d"
                         % MAX_LATENCY_SECONDS)

    return sorted(set(values))


def main(argv=None, environ=None, candles_dir=None, work_root=None,
         on_change=vj.default_on_change, run=None, clock=time.monotonic):
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0])
    parser.add_argument("--market", default="CRYPTO", choices=["CRYPTO"])
    parser.add_argument("--run-name")
    parser.add_argument("--data-label", choices=DATA_LABELS)
    parser.add_argument("--approval-ref")
    parser.add_argument("--latency-seconds",
                        default=",".join(map(str, DEFAULT_LATENCIES)))
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--verify", metavar="RUN_FOLDER")
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    candles_dir = Path(candles_dir or vj.CANDLES_DIR)
    work_root = Path(work_root or vj.WORK_ROOT)

    if args.verify:
        problems = verify_run(args.verify, candles_dir if candles_dir.is_dir()
                              else None)

        for problem in problems:
            print(f"PROBLEM: {problem}")

        print("VERIFIED" if not problems else "NOT VALID")

        return vj.EXIT_OK if not problems else vj.EXIT_FAILED

    try:
        if not args.run_name or not args.run_name.replace(
                "_", "").replace("-", "").isalnum():
            raise vj.Refused("--run-name is required (letters, digits, "
                             "- and _)")

        if not args.data_label:
            raise vj.Refused("--data-label REAL|SYNTHETIC is required")

        if not (args.approval_ref or "").strip():
            raise vj.Refused("--approval-ref is required: a run on "
                             "historical data needs a written approval")

        if args.days is not None and args.days < 1:
            raise vj.Refused("--days must be positive")

        latencies = parse_latencies(args.latency_seconds)
        run_dir = work_root / args.run_name
        files, entries = vj.check_inputs(
            candles_dir, work_root, environ, args.market, run_dir)
    except vj.Refused as error:
        return vj.refusal(str(error))

    before = vj.snapshot(candles_dir)
    run_dir.mkdir(parents=True)
    (run_dir / "tmp").mkdir()
    hashes = {n: v[0] for n, v in before.items()}
    fingerprint, parameters = code_fingerprint(), parameter_snapshot()
    started_utc = datetime.now(timezone.utc).isoformat()
    vj.write_status(run_dir, "RUNNING", candle_sha256_before=hashes,
                    strategy=STRATEGY_ID, data_label=args.data_label)

    def stop_now(names):
        try:
            vj.quarantine_partial_report(run_dir)
            vj.write_status(run_dir, "CANDLES_CHANGED",
                            exit_code=vj.EXIT_CHANGED, changed=names,
                            candle_sha256_before=hashes)
        except Exception:
            pass

        shutil.rmtree(run_dir / "tmp", ignore_errors=True)
        on_change(names)

    started = clock()
    watcher = vj.Watcher(candles_dir, before, stop_now)
    watcher.start()
    previous_tmp = tempfile.tempdir
    tempfile.tempdir = str(run_dir / "tmp")
    failure, report, detail = None, None, None

    try:
        logging.disable(logging.ERROR)

        with vj.NoNetwork():
            report, detail = (run or run_replay)(
                candles_dir, latencies, args.days, args.market,
                args.data_label)

        wanted = {n[:-4] for n in files}               # CRYPTO_BTCUSDT
        missing = wanted - set(report.get("files_processed", ()))

        if missing:
            raise RuntimeError("input file(s) not processed: "
                               + ", ".join(sorted(missing)))

        if not report.get("decisions"):
            raise RuntimeError("no decision was evaluated")

        work = run_dir / vj.REPORT_TMP
        work.mkdir()
        (work / "report.json").write_text(
            json.dumps(report, indent=2, sort_keys=True, default=str))
        (work / "report.md").write_text(to_markdown(report))

        for latency, results in (detail or {}).items():
            name = f"results_latency_{latency}.json"
            (work / name).write_text(
                json.dumps(results, indent=1, sort_keys=True, default=str))

    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
        print(f"FAILED: {failure}", file=sys.stderr)
    finally:
        logging.disable(logging.NOTSET)
        watcher.stop()
        tempfile.tempdir = previous_tmp

        try:
            (run_dir / "tmp").rmdir()
        except OSError:
            pass

    after = vj.snapshot(candles_dir)

    if before != after or watcher.changed:
        vj.quarantine_partial_report(run_dir)
        vj.write_status(run_dir, "CANDLES_CHANGED",
                        exit_code=vj.EXIT_CHANGED,
                        candle_sha256_before=hashes,
                        candle_sha256_after={n: v[0]
                                             for n, v in after.items()})
        print("CANDLE FILES CHANGED: stopping, report withheld.",
              file=sys.stderr)

        return vj.EXIT_CHANGED

    work = run_dir / vj.REPORT_TMP

    try:
        if failure is None:
            outputs = sorted(p.name for p in work.iterdir()
                             if p.is_file())
            sums = write_sums(work, outputs)

            for name, digest in sums.items():        # re-hash what was kept
                if vj.sha256_file(work / name) != digest:
                    raise RuntimeError(f"{name} changed after hashing")

            manifest = {
                "complete": True,
                "strategy": STRATEGY_ID,
                "runner_version": RUNNER_VERSION,
                "run_name": args.run_name,
                "data_label": args.data_label,
                "approval_ref": args.approval_ref.strip(),
                "started_utc": started_utc,
                "finished_utc": datetime.now(timezone.utc).isoformat(),
                "seconds": round(clock() - started, 1),
                "latency_seconds": latencies,
                "days": args.days,
                "parameters_in_force": parameters,
                "code_sha256": fingerprint,
                "inputs": {n: {
                    "sha256_before": before[n][0],
                    "sha256_after": after[n][0],
                    "source": entries[n].get("source", "n/a")}
                    for n in files},
                "outputs_sha256": sums,
                "descriptive_only": True,
            }
            text = json.dumps(manifest, indent=2, sort_keys=True)
            (work / MANIFEST_FILE).write_text(text)
            digest = sha256_text(text)
            (work / MANIFEST_HASH_FILE).write_text(
                f"{digest}  {MANIFEST_FILE}\n")
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"

    if failure is not None:
        vj.quarantine_partial_report(run_dir)
        vj.write_status(run_dir, "FAILED", exit_code=vj.EXIT_FAILED,
                        reason=failure, candle_sha256_before=hashes,
                        candles_unchanged=True)
        print("\n".join([
            vj.BEGIN, "STATUS: FAILED - there is NO valid report for "
            "this run", f"reason: {failure}",
            "candle files unchanged: True",
            f"run folder: {run_dir.name} (see STATUS.json)", vj.END]))

        return vj.EXIT_FAILED

    # COMPLETE is written last, after report/ is in its final place.
    os.replace(work, run_dir / vj.REPORT_DIR)
    vj.write_status(run_dir, "COMPLETE", exit_code=vj.EXIT_OK,
                    manifest_sha256=digest,
                    candle_sha256_before=hashes,
                    candle_sha256_after={n: v[0] for n, v in after.items()},
                    candles_unchanged=True, data_label=args.data_label)
    print("\n".join([
        vj.BEGIN, "STATUS: COMPLETE",
        f"data: {args.data_label} | strategy {STRATEGY_ID} | latencies "
        f"{latencies}", report["disclaimer"],
        f"manifest sha256: {digest}", "candle files unchanged: True",
        vj.END]))

    return vj.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
