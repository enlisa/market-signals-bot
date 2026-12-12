"""
validation_job: SIMULATED. Candles are synthetic random walks written in the
collector's format; nothing here is market data and no figure it produces
says anything about the strategy.
"""
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pandas as pd
import pytest

import config
import validation_job as vj
from helpers import make_1m

ROOT = Path(__file__).resolve().parent.parent
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
END = pd.Timestamp("2026-12-12 13:55", tz="UTC")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def world(tmp_path):
    candles = tmp_path / "data" / "candles"
    work = tmp_path / "data" / "validation"
    candles.mkdir(parents=True)
    work.mkdir(parents=True)
    datasets = {}

    for i, symbol in enumerate(SYMBOLS):
        df = make_1m(n=4200, seed=20 + i, drift=0.00001 * (i - 1),
                     vol=0.0006, base=100.0 * (i + 1), end=END)
        df["open_time"] = df["open_time"].map(lambda t: t.isoformat())
        path = candles / f"CRYPTO_{symbol}.csv"
        df.to_csv(path, index=False)
        datasets[path.name] = {"sha256": sha(path), "candles": len(df),
                               "source": "SYNTHETIC test source"}

    (candles / "manifest.json").write_text(
        json.dumps({"datasets": datasets}, indent=2))
    return SimpleNs(candles=candles, work=work, tmp=tmp_path)


class SimpleNs:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def job(world, *extra, environ=None, **kw):
    return vj.main(["--step-minutes", "60", "--run-name", "r1", *extra],
                   environ={} if environ is None else environ,
                   candles_dir=world.candles, work_root=world.work, **kw)


def files_of(folder):
    return {str(p.relative_to(folder)): (sha(p), p.stat().st_mtime_ns)
            for p in sorted(Path(folder).rglob("*")) if p.is_file()}


# ---------------------------------------------------------------- happy path

def test_run_completes_and_reports(world, capsys):
    assert job(world) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0] == vj.BEGIN and lines[-1] == vj.END
    assert "candle files unchanged: True" in out
    assert "SYNTHETIC test source" in out          # source comes from manifest
    assert "files created:" in out and "report/report.md" in out
    assert "not evidence of an edge" in out
    assert "No statistical significance is claimed" in out


def test_candles_and_manifest_are_byte_and_mtime_identical(world):
    before = files_of(world.candles)
    assert job(world) == 0
    assert files_of(world.candles) == before


def test_new_files_appear_only_in_the_new_run_folder(world):
    (world.work / "older.txt").write_text("keep me")
    old = files_of(world.work)
    assert job(world) == 0
    after = files_of(world.work)
    assert all(after[name] == old[name] for name in old)       # untouched
    new = set(after) - set(old)
    assert new and all(n.startswith("r1/") for n in new), new
    assert {"r1/empty.db", "r1/report/report.md", "r1/report/report.json",
            "r1/report/discrepancies.csv"} <= new
    assert not (world.work / "r1" / "tmp").exists()      # scratch removed


def test_the_database_is_new_empty_and_schema_only(world):
    import sqlite3
    assert job(world) == 0
    con = sqlite3.connect(f"file:{world.work / 'r1' / 'empty.db'}?mode=ro",
                          uri=True)
    counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for (t,) in con.execute(
                  "SELECT name FROM sqlite_master WHERE type='table' "
                  "AND name NOT LIKE 'sqlite_%'")}
    con.close()
    assert counts["tracked_signals"] == 0 and counts["signal_events"] == 0
    assert counts.get("subscribers", 0) == 0
    assert "shadow_candidates" not in counts       # scratch DB was separate


def test_environment_and_config_are_restored(world):
    flag = config.SHADOW_ENABLED
    connect = socket.socket.connect
    assert job(world) == 0
    assert "DATABASE_PATH" not in os.environ
    assert config.SHADOW_ENABLED == flag
    assert socket.socket.connect is connect


# ----------------------------------------------------------------- refusals

@pytest.mark.parametrize("name", vj.FORBIDDEN_ENV)
def test_refuses_when_a_bot_variable_is_present(world, name, capsys):
    assert job(world, environ={name: "secret-value-123"}) == 2
    err = capsys.readouterr().err
    assert name in err and "secret-value-123" not in err
    assert not (world.work / "r1").exists()


def test_refuses_a_missing_candle_folder(world, capsys):
    assert vj.main(["--run-name", "r1"], environ={},
                   candles_dir=world.tmp / "nope",
                   work_root=world.work) == 2
    assert not (world.work / "r1").exists()


def test_refuses_without_candle_files(world):
    for p in world.candles.glob("CRYPTO_*.csv"):
        p.unlink()
    assert job(world) == 2


def test_refuses_without_a_manifest(world):
    (world.candles / "manifest.json").unlink()
    assert job(world) == 2
    assert not (world.work / "r1").exists()


def test_refuses_a_file_that_does_not_match_its_manifest(world, capsys):
    path = world.candles / "CRYPTO_ETHUSDT.csv"
    path.write_text(path.read_text() + "\n")
    before = files_of(world.candles)
    assert job(world) == 2
    assert "does not match its manifest" in capsys.readouterr().err
    assert files_of(world.candles) == before
    assert not (world.work / "r1").exists()


def test_refuses_a_file_without_a_manifest_entry(world):
    manifest = world.candles / "manifest.json"
    data = json.loads(manifest.read_text())
    del data["datasets"]["CRYPTO_SOLUSDT.csv"]
    manifest.write_text(json.dumps(data))
    assert job(world) == 2


def test_never_reuses_an_existing_run_folder(world, capsys):
    (world.work / "r1").mkdir()
    (world.work / "r1" / "x.txt").write_text("existing")
    assert job(world) == 2
    assert "already exists" in capsys.readouterr().err
    assert files_of(world.work / "r1") == {
        "x.txt": (sha(world.work / "r1" / "x.txt"),
                  (world.work / "r1" / "x.txt").stat().st_mtime_ns)}


@pytest.mark.parametrize("name", ["bot.db", "x.sqlite", "signals.db-wal"])
def test_refuses_a_candle_folder_holding_a_database(world, name):
    (world.candles / name).write_bytes(b"x")
    assert job(world) == 2


def test_refuses_an_output_folder_inside_the_candles(world):
    inner = world.candles / "validation"
    inner.mkdir()
    assert vj.main(["--run-name", "r1"], environ={},
                   candles_dir=world.candles, work_root=inner) == 2


@pytest.mark.parametrize("bad", ["../escape", "a/b", "x y", ""])
def test_run_names_cannot_escape_the_output_folder(world, bad):
    code = vj.main(["--run-name", bad], environ={},
                   candles_dir=world.candles, work_root=world.work)
    assert code == 2
    assert not list(world.tmp.rglob("escape"))


def test_only_crypto_is_accepted(world):
    with pytest.raises(SystemExit):
        vj.main(["--market", "FOREX"], environ={},
                candles_dir=world.candles, work_root=world.work)


# ------------------------------------------------------- failure and safety

def test_a_failing_validation_exits_4_and_leaves_candles_alone(
        world, capsys):
    def boom(*a, **k):
        raise ValueError("engine exploded")

    before = files_of(world.candles)
    assert job(world, run=boom) == 4
    assert "FAILED: ValueError: engine exploded" in capsys.readouterr().err
    assert files_of(world.candles) == before
    assert not (world.work / "r1" / "tmp").exists()


def test_a_candle_file_changed_after_the_run_exits_3(world, capsys):
    def tamper(db_path, candles, **k):
        path = Path(candles) / "CRYPTO_BTCUSDT.csv"
        path.write_text(path.read_text() + "\n")
        raise RuntimeError("stop")

    assert job(world, run=tamper) == 3
    captured = capsys.readouterr()
    assert "CANDLE FILES CHANGED" in captured.err
    assert vj.BEGIN not in captured.out            # report withheld


def test_the_watcher_stops_the_job_while_it_runs(world):
    stopped = threading.Event()
    seen = []

    def on_change(names):
        seen.append(names)
        stopped.set()

    def slow(db_path, candles, **k):
        path = Path(candles) / "CRYPTO_ETHUSDT.csv"
        path.write_text(path.read_text() + "\n")
        assert stopped.wait(timeout=10), "watcher never fired"
        raise RuntimeError("stopped by test")

    vj.WATCH_SECONDS = 0.05
    try:
        job(world, run=slow, on_change=on_change)
    finally:
        vj.WATCH_SECONDS = 2.0

    assert seen and seen[0] == ["CRYPTO_ETHUSDT.csv"]


def test_a_file_added_to_the_candle_folder_is_detected(world):
    marker = {}

    def add(db_path, candles, **k):
        (Path(candles) / "extra.csv").write_text("x")
        marker["done"] = True
        raise RuntimeError("stop")

    assert job(world, run=add) == 3


def test_no_network_during_the_run_and_restored_afterwards(world):
    original = socket.socket.connect
    attempts = []

    def probe(db_path, candles, **k):
        try:
            socket.create_connection(("203.0.113.1", 80), timeout=1)
        except RuntimeError as error:
            attempts.append(str(error))
        try:
            socket.socket().connect(("203.0.113.1", 80))
        except RuntimeError as error:
            attempts.append(str(error))
        raise RuntimeError("stop")

    job(world, run=probe)
    assert attempts == ["network access is disabled in this job"] * 2
    assert socket.socket.connect is original


def test_scratch_files_stay_inside_the_run_folder(world):
    seen = {}

    def probe(db_path, candles, **k):
        import tempfile
        seen["tmp"] = tempfile.mkdtemp()
        raise RuntimeError("stop")

    job(world, run=probe)
    assert Path(seen["tmp"]).resolve().is_relative_to(
        (world.work / "r1").resolve())


def test_no_bot_database_is_touched_or_created_elsewhere(world):
    assert job(world) == 0
    created = [p for p in world.tmp.rglob("*")
               if p.name.endswith((".db", "-wal", "-shm"))]
    assert created and all(
        (world.work / "r1") in p.parents for p in created), created


def test_the_job_never_loads_the_bot_modules():
    code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r);"
            "import validation_job;"
            "print('LOADED', [m for m in ('main', 'signal_tracker', "
            "'export_service', 'requests', 'telegram') "
            "if m in sys.modules])" % (str(ROOT / "tests" / "stubs"),
                                       str(ROOT)))
    result = subprocess.run([sys.executable, "-I", "-c", code],
                            capture_output=True, text=True, cwd=str(ROOT),
                            timeout=60)
    assert "LOADED []" in result.stdout, result.stderr


def test_source_has_no_network_telegram_or_forex_code():
    text = (ROOT / "validation_job.py").read_text()
    for word in ("import requests", "urllib", "telegram", "forex",
                 "TWELVE_DATA", "http_client", "market_data"):
        assert word not in text, word


def test_logging_is_restored_after_the_run(world):
    import logging
    assert logging.root.manager.disable == 0
    assert job(world) == 0
    assert logging.root.manager.disable == 0
    assert job(world, "--run-name", "r2", run=lambda *a, **k: 1 / 0) == 4
    assert logging.root.manager.disable == 0
