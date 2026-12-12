"""
Audit of the stop paths of validation_job (SIMULATED candles).

Question answered by every test: after an interruption or failure, can the
run folder be mistaken for a valid result, and were the candles checked?
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import validation_job as vj
from test_validation_job import files_of, job, sha, world  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent

CHILD = r"""
import json, os, sys, time
sys.path.insert(0, %(stubs)r); sys.path.insert(0, %(root)r)
import validation_job as vj
mode, candles, work, ready = sys.argv[1:5]
vj.WATCH_SECONDS = 0.05

def touch_candles():
    p = os.path.join(candles, "CRYPTO_BTCUSDT.csv")
    open(p, "a").write("\n")

def slow(db_path, c, **k):
    if mode in ("change", "scratch"):
        if mode == "scratch":
            import tempfile
            d = tempfile.mkdtemp(prefix="marketscope_backfill_")
            open(os.path.join(d, "scratch.db"), "w").write("scratch")
        touch_candles()
    open(ready, "w").write("ready")
    time.sleep(60)

if mode == "partial":
    import shadow_validate
    def quick(db_path, c, **k):
        return {"x": 1}
    def partial_write(report, out):
        os.makedirs(out, exist_ok=True)
        open(os.path.join(out, "report.json"), "w").write("{partial")
        touch_candles()
        open(ready, "w").write("ready")
        time.sleep(60)
    shadow_validate.write_outputs = partial_write
    sys.exit(vj.main(["--run-name", "r1"], environ={}, candles_dir=candles,
                     work_root=work, run=quick))

sys.exit(vj.main(["--run-name", "r1"], environ={}, candles_dir=candles,
                 work_root=work, run=slow))
""" % {"stubs": str(ROOT / "tests" / "stubs"), "root": str(ROOT)}


def spawn(world, mode):
    ready = world.tmp / "ready.flag"
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", CHILD, mode, str(world.candles),
         str(world.work), str(ready)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd=str(ROOT))
    return process, ready


def status(world):
    return json.loads((world.work / "r1" / vj.STATUS_FILE).read_text())


# ------------------------------------------------ real os._exit(3) path

def test_os_exit_on_changed_candles_leaves_a_clear_failed_record(world):
    process, _ = spawn(world, "change")
    out, err = process.communicate(timeout=60)
    run = world.work / "r1"
    assert process.returncode == 3
    assert "CANDLE FILES CHANGED DURING THE RUN" in err
    assert vj.BEGIN not in out                       # nothing resembling a result
    assert status(world)["status"] == "CANDLES_CHANGED"
    assert status(world)["exit_code"] == 3
    assert not (run / vj.REPORT_DIR).exists()        # no report folder at all
    assert not (run / vj.REPORT_TMP).exists()


def test_os_exit_during_report_writing_quarantines_the_partial_report(world):
    process, _ = spawn(world, "partial")
    out, err = process.communicate(timeout=60)
    run = world.work / "r1"
    assert process.returncode == 3
    assert status(world)["status"] == "CANDLES_CHANGED"
    assert not (run / vj.REPORT_DIR).exists()
    assert not (run / vj.REPORT_TMP).exists()
    partial = run / vj.REPORT_INCOMPLETE / "report.json"
    assert partial.exists() and partial.read_text() == "{partial"
    assert vj.BEGIN not in out


def test_what_an_os_exit_can_leave_is_limited_to_the_run_folder(world):
    before = files_of(world.candles)
    process, _ = spawn(world, "change")
    process.communicate(timeout=60)
    created = {p.relative_to(world.work).parts[0]
               for p in world.work.rglob("*")}
    assert created == {"r1"}
    names = {p.name for p in (world.work / "r1").iterdir()}
    assert names <= {"STATUS.json", "empty.db", "tmp", "empty.db-wal",
                     "empty.db-shm"}, names
    # the only difference in the candles is the modification the test made
    assert files_of(world.candles).keys() == before.keys()


def test_sigterm_mid_run_leaves_RUNNING_and_no_report(world):
    process, ready = spawn(world, "wait")
    for _ in range(300):
        if ready.exists():
            break
        time.sleep(0.1)
    assert ready.exists()
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=30)
    run = world.work / "r1"
    assert process.returncode == -signal.SIGTERM
    assert status(world)["status"] == "RUNNING"      # never COMPLETE
    assert not (run / vj.REPORT_DIR).exists()        # no valid report
    assert not (run / vj.REPORT_TMP).exists()
    assert (run / "tmp").exists()                    # documented leftover
    assert (run / "empty.db").exists()
    assert "tmp/ folder" in (ROOT / "docs" / "COLLECTOR_SERVICE.md"
                             ).read_text().replace("`", "")
    assert "MAY REMAIN" in vj.__doc__


# ----------------------------------------- in-process failure semantics

def test_engine_failure_is_marked_failed_with_no_report_folder(
        world, capsys):
    def boom(*a, **k):
        raise ValueError("engine exploded")

    assert job(world, run=boom) == 4
    out = capsys.readouterr().out
    run = world.work / "r1"
    record = status(world)
    assert record["status"] == "FAILED" and record["exit_code"] == 4
    assert "engine exploded" in record["reason"]
    assert record["candles_unchanged"] is True
    assert not (run / vj.REPORT_DIR).exists()
    assert "STATUS: FAILED" in out and "NO valid report" in out
    assert "A_baseline" not in out and "report.md ---" not in out


def test_a_failure_in_the_middle_of_report_writing_is_not_a_result(
        world, monkeypatch):
    import shadow_validate

    def torn(report, out):
        Path(out).mkdir(parents=True)
        (Path(out) / "report.json").write_text("{torn")
        raise OSError("disk full")

    monkeypatch.setattr(shadow_validate, "write_outputs", torn)
    assert job(world, run=lambda *a, **k: {}) == 4
    run = world.work / "r1"
    assert status(world)["status"] == "FAILED"
    assert not (run / vj.REPORT_DIR).exists()
    assert (run / vj.REPORT_INCOMPLETE / "report.json").exists()


def test_candles_are_checked_even_when_the_engine_fails(world, capsys):
    def tamper_then_fail(db_path, candles, **k):
        path = Path(candles) / "CRYPTO_SOLUSDT.csv"
        path.write_text(path.read_text() + "x")
        raise ValueError("also failing")

    assert job(world, run=tamper_then_fail) == 3     # integrity wins over 4
    record = status(world)
    assert record["status"] == "CANDLES_CHANGED"
    assert record["candle_sha256_before"] != record["candle_sha256_after"]
    assert not (world.work / "r1" / vj.REPORT_DIR).exists()
    assert vj.BEGIN not in capsys.readouterr().out


def test_a_removed_candle_file_is_detected(world):
    def remove(db_path, candles, **k):
        (Path(candles) / "CRYPTO_ETHUSDT.csv").unlink()
        raise RuntimeError("stop")

    assert job(world, run=remove) == 3
    assert status(world)["status"] == "CANDLES_CHANGED"


def test_an_unreadable_candle_folder_counts_as_a_change(world, monkeypatch):
    watcher = vj.Watcher(world.candles, vj.snapshot(world.candles),
                         lambda names: None)
    assert watcher.check() is True

    def broken(_):
        raise PermissionError("denied")

    monkeypatch.setattr(vj, "candle_files", broken)
    assert watcher.check() is False and watcher.changed


def test_complete_is_written_last_and_only_with_a_report(world, capsys):
    assert job(world) == 0
    run = world.work / "r1"
    record = status(world)
    assert record["status"] == "COMPLETE" and record["exit_code"] == 0
    assert record["candles_unchanged"] is True
    assert record["candle_sha256_before"] == record["candle_sha256_after"]
    assert {sha(world.candles / n): n for n in record["candle_sha256_after"]} \
        and all(sha(world.candles / n) == h
                for n, h in record["candle_sha256_after"].items())
    assert (run / vj.REPORT_DIR / "report.md").exists()
    assert not (run / vj.REPORT_TMP).exists()
    assert not (run / vj.REPORT_INCOMPLETE).exists()
    assert "STATUS: COMPLETE" in capsys.readouterr().out


def test_a_refused_run_creates_no_status_or_folder(world):
    assert job(world, environ={"TELEGRAM_BOT_TOKEN": "x"}) == 2
    assert not (world.work / "r1").exists()


def test_status_file_is_valid_json_at_every_stage(world):
    seen = []

    def peek(db_path, candles, **k):
        seen.append(json.loads(
            (Path(db_path).parent / vj.STATUS_FILE).read_text())["status"])
        return None

    job(world, run=lambda *a, **k: (peek(*a, **k), {})[1])
    assert seen == ["RUNNING"]


def test_scratch_files_are_removed_before_an_os_exit(world):
    process, _ = spawn(world, "scratch")
    process.communicate(timeout=60)
    assert process.returncode == 3
    assert not (world.work / "r1" / "tmp").exists()
    assert not list(world.work.rglob("scratch.db"))
    assert {p.name for p in (world.work / "r1").iterdir()} <= {
        "STATUS.json", "empty.db", "empty.db-wal", "empty.db-shm"}
