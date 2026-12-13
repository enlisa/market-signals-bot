"""
Runner of the 15M validation: manifest, SHA-256 and COMPLETE/FAILED status.

SYNTHETIC candles in temporary folders only. No real data, no network, no
database of the bot. These tests exercise the runner's guarantees; they do
not produce, and must not be read as, a market result.
"""
import hashlib
import json
import socket
from pathlib import Path

import pandas as pd
import pytest

import config
import validation_job as vj
import validation_runner_15m as vr
from helpers import make_1m

ROOT = Path(__file__).resolve().parent.parent
SYMBOLS = ("BTCUSDT", "ETHUSDT")
END = pd.Timestamp("2026-12-12 13:55", tz="UTC")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class World:
    pass


@pytest.fixture
def world(tmp_path):
    w = World()
    w.candles = tmp_path / "data" / "candles"
    w.work = tmp_path / "data" / "validation"
    w.candles.mkdir(parents=True)
    w.work.mkdir(parents=True)
    datasets = {}

    for i, symbol in enumerate(SYMBOLS):
        df = make_1m(n=4300, seed=40 + i, drift=0.00002 * (i + 1),
                     vol=0.0006, base=100.0 * (i + 1), end=END)
        df["open_time"] = df["open_time"].map(lambda t: t.isoformat())
        path = w.candles / f"CRYPTO_{symbol}.csv"
        df.to_csv(path, index=False)
        datasets[path.name] = {"sha256": sha(path), "candles": len(df),
                               "source": "SYNTHETIC test source"}

    (w.candles / "manifest.json").write_text(
        json.dumps({"datasets": datasets}, indent=2))

    return w


def go(world, *extra, environ=None, **kw):
    args = ["--run-name", "r1", "--data-label", "SYNTHETIC",
            "--approval-ref", "TEST-REF-1", "--latency-seconds", "0,30",
            *extra]

    return vr.main(args, environ={} if environ is None else environ,
                   candles_dir=world.candles, work_root=world.work,
                   on_change=lambda names: None, **kw)


def run_dir(world):
    return world.work / "r1"


def status(world):
    return json.loads((run_dir(world) / "STATUS.json").read_text())


def tree(folder):
    return {str(p.relative_to(folder)): (sha(p), p.stat().st_mtime_ns)
            for p in sorted(Path(folder).rglob("*")) if p.is_file()}


# ------------------------------------------------------------ happy path

def test_complete_run_writes_report_manifest_and_sums(world, capsys):
    assert go(world) == 0
    out = capsys.readouterr().out
    assert "STATUS: COMPLETE" in out and "SYNTHETIC" in out
    assert "not a market result" in out

    st = status(world)
    assert st["status"] == "COMPLETE" and st["candles_unchanged"] is True
    report = run_dir(world) / "report"
    names = {p.name for p in report.iterdir()}
    assert {"report.json", "report.md", "manifest.json", "SHA256SUMS",
            "MANIFEST.sha256", "results_latency_0.json",
            "results_latency_30.json"} <= names
    assert not (run_dir(world) / "report_tmp").exists()
    assert not (run_dir(world) / "tmp").exists()

    content = json.loads((report / "report.json").read_text())
    assert content["descriptive_only"] is True
    assert content["data_label"] == "SYNTHETIC"
    assert set(content["by_latency_seconds"]) == {"0", "30"}
    assert content["decisions"] > 0
    assert vr.verify_run(run_dir(world), world.candles) == []


def test_manifest_records_inputs_parameters_and_code(world):
    go(world)
    manifest = json.loads(
        (run_dir(world) / "report" / "manifest.json").read_text())

    assert manifest["complete"] is True
    assert manifest["approval_ref"] == "TEST-REF-1"
    assert manifest["data_label"] == "SYNTHETIC"
    assert manifest["latency_seconds"] == [0, 30]
    assert set(manifest["inputs"]) == {f"CRYPTO_{s}.csv" for s in SYMBOLS}

    for name, entry in manifest["inputs"].items():
        assert entry["sha256_before"] == entry["sha256_after"] == \
            sha(world.candles / name)
        assert entry["source"] == "SYNTHETIC test source"

    parameters = manifest["parameters_in_force"]
    assert parameters["M15_MIN_SCORE"] == config.M15_MIN_SCORE == 70.0
    assert parameters["ATR_MULTIPLIER"] == config.ATR_MULTIPLIER
    assert parameters["TP_MULTIPLES"] == list(config.TP_MULTIPLES)

    for name in ("strategy_15m.py", "config.py", "shadow_backfill_15m.py"):
        assert manifest["code_sha256"][name] == sha(ROOT / name)

    sums = vr.read_sums(run_dir(world) / "report")
    assert manifest["outputs_sha256"] == sums
    assert (run_dir(world) / "report" / "MANIFEST.sha256").read_text() \
        .split()[0] == hashlib.sha256(json.dumps(
            manifest, indent=2, sort_keys=True).encode()).hexdigest()


def test_candle_files_and_manifest_are_untouched(world):
    before = tree(world.candles)
    assert go(world) == 0
    assert tree(world.candles) == before                 # bytes and mtime


def test_there_is_no_way_to_change_strategy_parameters(world):
    for flag in ("--min-score", "--threshold", "--atr-multiplier"):
        with pytest.raises(SystemExit):
            go(world, flag, "10")

    assert not run_dir(world).exists()


# ------------------------------------------------------------- refusals



def refused(world, argv, capsys, environ=None):
    code = vr.main(argv, environ=environ or {}, candles_dir=world.candles,
                   work_root=world.work, on_change=lambda n: None)
    err = capsys.readouterr().err

    assert code == 2
    assert not (world.work / "r1").exists()          # nothing was created

    return err


def test_refuses_without_approval_reference(world, capsys):
    err = refused(world, ["--run-name", "r1", "--data-label", "REAL"], capsys)
    assert "approval-ref" in err
    err = refused(world, ["--run-name", "r1", "--data-label", "REAL",
                          "--approval-ref", "  "], capsys)
    assert "approval-ref" in err


def test_refuses_without_data_label_or_name(world, capsys):
    assert "data-label" in refused(
        world, ["--run-name", "r1", "--approval-ref", "x"], capsys)
    assert "run-name" in refused(
        world, ["--data-label", "REAL", "--approval-ref", "x"], capsys)


@pytest.mark.parametrize("value", ["-1", "601", "abc", ""])
def test_refuses_bad_latency(world, capsys, value):
    err = refused(world, ["--run-name", "r1", "--data-label", "SYNTHETIC",
                          "--approval-ref", "x", "--latency-seconds", value],
                  capsys)
    assert "latency" in err


def test_forex_is_not_accepted(world):
    with pytest.raises(SystemExit):
        vr.main(["--market", "FOREX", "--run-name", "r1"],
                candles_dir=world.candles, work_root=world.work)


def test_refuses_when_a_bot_variable_is_present(world, capsys):
    err = refused(world, ["--run-name", "r1", "--data-label", "SYNTHETIC",
                          "--approval-ref", "x"], capsys,
                  environ={"TELEGRAM_BOT_TOKEN": "x"})
    assert "bot variable" in err


def test_refuses_a_file_that_does_not_match_the_manifest(world, capsys):
    path = world.candles / "CRYPTO_BTCUSDT.csv"
    path.write_text(path.read_text() + "\n")
    err = refused(world, ["--run-name", "r1", "--data-label", "SYNTHETIC",
                          "--approval-ref", "x"], capsys)
    assert "does not match its manifest" in err


def test_refuses_to_reuse_a_run_folder(world, capsys):
    assert go(world) == 0
    snapshot = tree(run_dir(world))
    assert go(world) == 2
    assert tree(run_dir(world)) == snapshot            # nothing touched
    assert "already exists" in capsys.readouterr().err


# ------------------------------------------------------- FAILED is final

def assert_failed(world, code, text, capsys):
    assert code == 4
    assert status(world)["status"] == "FAILED"
    assert text in status(world)["reason"]
    assert not (run_dir(world) / "report").exists()    # no valid report
    assert "NO valid report" in capsys.readouterr().out
    problems = vr.verify_run(run_dir(world))
    assert problems and "not COMPLETE" in problems[0]


def fake(decisions=5, processed=("CRYPTO_BTCUSDT", "CRYPTO_ETHUSDT")):
    def run(candles_dir, latencies, days, market, label):
        report = {"decisions": decisions, "files_processed": list(processed),
                  "disclaimer": "d", "by_latency_seconds": {},
                  "strategy": "S", "data_label": label, "coverage": {}}
        return report, {}

    return run


def test_exception_in_the_replay_is_failed(world, capsys):
    def boom(*a):
        raise ValueError("replay broke")

    assert_failed(world, go(world, run=boom), "replay broke", capsys)


def test_no_decisions_is_failed(world, capsys):
    assert_failed(world, go(world, run=fake(decisions=0)),
                  "no decision", capsys)


def test_a_missing_input_file_is_failed(world, capsys):
    assert_failed(world, go(world, run=fake(processed=["CRYPTO_BTCUSDT"])),
                  "not processed", capsys)


def test_failure_after_the_report_was_written_leaves_no_valid_report(
        world, capsys, monkeypatch):
    def broken(folder, names):
        raise OSError("disk full")

    monkeypatch.setattr(vr, "write_sums", broken)
    assert_failed(world, go(world, run=fake()), "disk full", capsys)
    # the half-written report is set aside, never named report/
    assert (run_dir(world) / "report_INCOMPLETE").is_dir()


def test_failed_run_still_proves_the_candles_are_unchanged(world, capsys):
    before = tree(world.candles)
    go(world, run=fake(decisions=0))
    assert tree(world.candles) == before
    assert status(world)["candles_unchanged"] is True


def test_the_replay_has_no_network(world, capsys):
    def online(*a):
        socket.create_connection(("example.com", 80))

    assert_failed(world, go(world, run=online), "network access", capsys)


def test_changed_candles_are_never_complete(world, capsys):
    def tamper(candles_dir, latencies, days, market, label):
        path = Path(candles_dir) / "CRYPTO_BTCUSDT.csv"
        path.write_text(path.read_text() + "\n")
        return fake()(candles_dir, latencies, days, market, label)

    assert go(world, run=tamper) == 3
    assert status(world)["status"] == "CANDLES_CHANGED"
    assert not (run_dir(world) / "report").exists()
    assert "withheld" in capsys.readouterr().err


# ------------------------------------------------------------ verify

def corrupt_and_verify(world, mutate, expected):
    assert go(world) == 0
    mutate(run_dir(world) / "report")
    problems = vr.verify_run(run_dir(world), world.candles)
    assert any(expected in p for p in problems), problems


def test_verify_detects_a_changed_report(world):
    corrupt_and_verify(
        world, lambda r: (r / "report.md").write_text("edited"),
        "report.md does not match SHA256SUMS")


def test_verify_detects_a_changed_manifest(world):
    def edit(r):
        data = json.loads((r / "manifest.json").read_text())
        data["approval_ref"] = "someone else"
        (r / "manifest.json").write_text(json.dumps(data))

    corrupt_and_verify(world, edit, "MANIFEST.sha256")


def test_verify_detects_a_missing_file(world):
    corrupt_and_verify(world, lambda r: (r / "SHA256SUMS").unlink(),
                       "SHA256SUMS missing")


def test_verify_detects_changed_candles_later(world):
    assert go(world) == 0
    path = world.candles / "CRYPTO_ETHUSDT.csv"
    path.write_text(path.read_text() + "\n")
    problems = vr.verify_run(run_dir(world), world.candles)
    assert any("differs from the run's input" in p for p in problems)


def test_verify_rejects_complete_status_without_a_report(world):
    assert go(world) == 0
    import shutil
    shutil.rmtree(run_dir(world) / "report")
    assert vr.verify_run(run_dir(world)) == [
        "status COMPLETE but report/ is missing"]


def test_verify_command_line(world, capsys):
    assert go(world) == 0
    capsys.readouterr()
    assert vr.main(["--verify", str(run_dir(world))],
                   candles_dir=world.candles, work_root=world.work) == 0
    assert "VERIFIED" in capsys.readouterr().out
    (run_dir(world) / "report" / "report.md").write_text("x")
    assert vr.main(["--verify", str(run_dir(world))],
                   candles_dir=world.candles, work_root=world.work) == 4
    assert "NOT VALID" in capsys.readouterr().out


# ------------------------------------------------------ isolation

def test_runner_does_not_modify_the_legacy_runner():
    pinned = {"validation_job.py": "b31f51a05c6f700d",
              "shadow_validate.py": "c7969e15fb5b47c6"}

    for name, short in pinned.items():
        assert sha(ROOT / name).startswith(short)


def test_runner_source_has_no_network_or_token_or_database_access():
    source = (ROOT / "validation_runner_15m.py").read_text()

    for word in ("requests", "urllib", "TELEGRAM_BOT_TOKEN =", "sqlite3",
                 "get_book_ticker", "http"):
        assert word not in source.replace("FORBIDDEN_ENV", "")
