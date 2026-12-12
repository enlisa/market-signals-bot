"""
collector_job: SIMULATED. Candles come from an injected generator, never from
Binance; the report says so, and these tests pin that label.
"""
import hashlib
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import collector_job as job
import config

ROOT = Path(__file__).resolve().parent.parent
NOW = pd.Timestamp("2026-12-12 12:00", tz="UTC")
BASES = {"BTCUSDT": 90000.0, "ETHUSDT": 3100.0, "SOLUSDT": 140.0}


def make_get(skip=None):
    """Deterministic per absolute minute, so overlapping fetches agree."""
    def get(path, params, label):
        sym = params["symbol"]
        a, b = params["startTime"], params["endTime"]
        # like Binance: a page holds up to `limit` candles that EXIST in the
        # window (minutes without trades are skipped, not returned empty)
        t = a + np.arange((b - a) // 60000 + 1) * 60000
        if skip:
            t = t[~((t >= skip[0]) & (t < skip[1]))]
        t = t[:params["limit"]]
        n = len(t)
        idx = t // 60000

        def px(i):
            return np.round(BASES[sym] * (1 + 0.01 * np.sin(i / 500.0)
                                          + 0.0005 * np.sin(i / 7.0)), 2)

        c, o = px(idx), px(idx - 1)
        h = np.round(np.maximum(o, c) * 1.0002, 2)
        l = np.round(np.minimum(o, c) * 0.9998, 2)
        rows = [[int(t[i]), str(o[i]), str(h[i]), str(l[i]), str(c[i]),
                 "12.5", int(t[i]) + 59999, "0", 0, "0", "0", "0"]
                for i in range(n)]
        return rows
    return get


@pytest.fixture
def out(tmp_path):
    return tmp_path / "candles"


def run(out, capsys, days=30, environ=None, get=None):
    rc = job.main(["--out-dir", str(out), "--days", str(days)],
                  environ={} if environ is None else environ,
                  crypto_get=get or make_get(), now=NOW)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_full_30_day_run_is_verified_and_labelled_as_test_data(out, capsys):
    rc, text, _ = run(out, capsys)
    assert rc == 0
    assert "INJECTED TEST DATA (not market data)" in text
    assert "verdict: VERIFIED" in text
    for symbol in config.CRYPTO_SYMBOLS:
        assert f"CRYPTO_{symbol}.csv: SUITABLE" in text
    assert text.count("candles 43200") == len(config.CRYPTO_SYMBOLS)
    assert "coverage 100.0%" in text


def test_report_numbers_match_the_files_on_disk(out, capsys):
    rc, text, _ = run(out, capsys)
    total = 0
    for symbol in config.CRYPTO_SYMBOLS:
        path = out / f"CRYPTO_{symbol}.csv"
        total += path.stat().st_size
        assert f"size {path.stat().st_size} bytes" in text
        assert hashlib.sha256(path.read_bytes()).hexdigest() in text
    assert f"storage: {total} bytes" in text
    assert "volume:" in text and "bytes/candle" in text


def test_only_crypto_files_are_created_no_forex_no_database(out, capsys):
    run(out, capsys)
    names = sorted(p.name for p in out.iterdir())
    assert all(n.startswith("CRYPTO_") or n in ("manifest.json",
                                                "COVERAGE.md")
               for n in names), names
    assert not any(n.lower().endswith((".db", "-wal", "-shm"))
                   for n in names)


def test_report_is_compact_and_has_markers(out, capsys):
    _, text, _ = run(out, capsys)
    lines = text.splitlines()
    assert lines[0] == job.BEGIN and lines[-1] == job.END
    assert len(lines) < 30
    assert "open_time" not in text            # no candle rows are printed


def test_a_second_run_extends_without_rewriting_history(out, capsys):
    run(out, capsys)
    before = (out / "CRYPTO_BTCUSDT.csv").read_bytes()
    rc = job.main(["--out-dir", str(out), "--days", "30"], environ={},
                  crypto_get=make_get(), now=NOW + pd.Timedelta(days=1))
    assert rc == 0
    after = (out / "CRYPTO_BTCUSDT.csv").read_bytes()
    assert after.startswith(before.rsplit(b"\n", 2)[0])   # history intact
    assert len(after) > len(before)


def test_a_gap_is_reported_and_not_hidden(out, capsys):
    t0 = int((NOW - pd.Timedelta(days=10)).timestamp() * 1000)
    skip = (t0, t0 + 200 * 60000)              # 200 missing minutes
    rc, text, _ = run(out, capsys, get=make_get(skip=skip))
    assert rc == 4
    assert "NOT SUITABLE" in text and "verdict: NOT VERIFIED" in text
    assert "unexplained 200 min" in text


def test_a_modified_file_fails_the_sha256_check(out, capsys):
    run(out, capsys)
    path = out / "CRYPTO_ETHUSDT.csv"
    path.write_text(path.read_text().replace("3100", "3101", 1))
    rc, text, _ = run(out, capsys)
    # the collector refuses to extend a file that no longer matches its
    # manifest, and the independent re-verification flags it too
    assert rc == 2
    assert "NOT VERIFIED" in text and "SHA-256 differs" in text


@pytest.mark.parametrize("name", job.FORBIDDEN_ENV)
def test_refuses_to_run_with_any_bot_variable_present(out, capsys, name):
    rc, text, err = run(out, capsys, environ={name: "x-secret-value"})
    assert rc == 2 and text == ""
    assert name in err and "x-secret-value" not in err
    assert not out.exists()                    # nothing was collected


@pytest.mark.parametrize("days", [0, -1, 31, 365])
def test_days_are_limited_to_the_approved_30(out, capsys, days):
    rc, text, err = run(out, capsys, days=days)
    assert rc == 2 and "--days must be 1..30" in err
    assert not out.exists()


@pytest.mark.parametrize("name", ["signals.db", "x.sqlite", "signals.db-wal"])
def test_refuses_a_folder_that_holds_a_database(out, capsys, name):
    out.mkdir()
    (out / name).write_bytes(b"x")
    rc, _, err = run(out, capsys)
    assert rc == 2 and "SQLite database" in err
    assert sorted(p.name for p in out.iterdir()) == [name]


def test_the_job_never_loads_sqlite_or_the_db_layer():
    code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r);"
            "import collector_job;"
            "print('LOADED', [m for m in ('sqlite3', 'db', 'main', "
            "'signal_tracker', 'shadow_ledger', 'export_service') "
            "if m in sys.modules])"
            % (str(ROOT / "tests" / "stubs"), str(ROOT)))
    result = subprocess.run([sys.executable, "-I", "-c", code],
                            capture_output=True, text=True, cwd=str(ROOT),
                            timeout=60)
    assert "LOADED []" in result.stdout, result.stderr


def test_job_source_has_no_database_forex_or_network_code():
    text = (ROOT / "collector_job.py").read_text()
    for word in ("import sqlite3", "import db", "from db", "import requests",
                 "forex", "TWELVE_DATA"):
        assert word not in text, word


def test_report_never_contains_environment_secrets(out, capsys, monkeypatch):
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "td-secret-key-xyz")
    _, text, err = run(out, capsys)
    assert "td-secret-key-xyz" not in text + err
