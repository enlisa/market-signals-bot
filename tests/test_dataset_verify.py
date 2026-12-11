"""Dataset verification before validation runs."""

import json

import pandas as pd
import pytest

import dataset_verify as dv
import market_data_collector as mc
from tests.test_market_data_collector import (
    FakeTwelve, fake_binance, minutes)

NOW = pd.Timestamp("2026-12-20T12:00:30+00:00")


def crypto(tmp_path, symbol="BTCUSDT", first="2026-12-01T00:00:00+00:00",
           count=60 * 24 * 12, drop=()):
    start = pd.Timestamp(first)
    mc.run("CRYPTO", [symbol], tmp_path, start,
           start + pd.Timedelta(minutes=count), "new", False,
           crypto_get=fake_binance(first, count, drop=drop), now=NOW,
           log=lambda *_: None)


def entry(tmp_path, name):
    return [r for r in dv.verify_dir(tmp_path, 30)
            if r["file"] == name][0]


def test_missing_files_are_not_accepted(tmp_path):
    results = dv.verify_dir(tmp_path)
    assert len(results) == 8 and not any(r["suitable"] for r in results)
    assert all(r["reasons"] == ["file is missing"] for r in results)
    assert dv.main(["--candles-dir", str(tmp_path)]) == 1


def test_complete_crypto_history_is_suitable(tmp_path):
    crypto(tmp_path, count=60 * 24 * 30)
    r = entry(tmp_path, "CRYPTO_BTCUSDT.csv")
    assert r["suitable"], r["reasons"]
    assert r["candles"] == 60 * 24 * 30 and r["days_after_warmup"] > 27


def test_short_history_is_rejected(tmp_path):
    crypto(tmp_path, count=60 * 24 * 5)
    r = entry(tmp_path, "CRYPTO_BTCUSDT.csv")
    assert not r["suitable"]
    assert any("warm-up" in x for x in r["reasons"])
    assert any("expected 30 d" in x for x in r["reasons"])


def test_gaps_lower_coverage_and_are_flagged(tmp_path):
    crypto(tmp_path, count=60 * 24 * 12,
           drop=set(range(5000, 5200)))               # 200 min hole
    r = entry(tmp_path, "CRYPTO_BTCUSDT.csv")
    assert any("unexplained gap of 200" in x for x in r["reasons"])
    assert r["unexplained_minutes"] == 200


def test_tampered_file_fails_the_sha_check(tmp_path):
    crypto(tmp_path, count=60 * 24 * 12)
    path = tmp_path / "CRYPTO_BTCUSDT.csv"
    path.write_text(path.read_text().replace("100.0", "100.1", 1))
    r = entry(tmp_path, "CRYPTO_BTCUSDT.csv")
    assert not r["suitable"]
    assert any("SHA-256" in x for x in r["reasons"])


def test_file_without_manifest_entry_is_not_trusted(tmp_path):
    crypto(tmp_path, count=60 * 24 * 12)
    (tmp_path / "manifest.json").write_text(
        json.dumps({"datasets": {}}))
    r = entry(tmp_path, "CRYPTO_BTCUSDT.csv")
    assert any("no manifest" in x for x in r["reasons"])


def test_duplicates_in_the_file_are_detected(tmp_path):
    crypto(tmp_path, count=60 * 24 * 12)
    path = tmp_path / "CRYPTO_BTCUSDT.csv"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines + [lines[5]]) + "\n")
    r = entry(tmp_path, "CRYPTO_BTCUSDT.csv")
    assert r["duplicates"] == 1 and not r["suitable"]


def test_forex_weekends_do_not_count_against_coverage(tmp_path):
    start = pd.Timestamp("2026-11-30T00:00:00+00:00")     # Monday
    times = minutes(start, 5 * 24 * 60 - 125)          # to Fri 21:54
    times += minutes(start + pd.Timedelta(days=6, hours=22, minutes=5),
                     5 * 24 * 60 - 125 + 120)          # Sun 22:05 on
    mc.run("FOREX", ["EUR/USD"], tmp_path, start,
           start + pd.Timedelta(days=13), "new", False,
           twelve_client=FakeTwelve(times), now=NOW, log=lambda *_: None)
    r = entry(tmp_path, "FOREX_EURUSD.csv")
    assert r["coverage_pct"] < 99
    assert r["coverage_excluding_weekend_closure_pct"] >= 99
    assert r["missing_gaps"] >= 1
