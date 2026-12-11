"""Historical candle collector: pagination, retries, duplicates, gaps,
timezones, unfinished candles, manifest, overwrite safety, CSV format."""

import json
import re
from pathlib import Path

import pandas as pd
import pytest
import requests

import config
import http_client
import market_data
import market_data_collector as mc
import shadow_validate

NOW = pd.Timestamp("2026-12-08T12:00:30+00:00")   # 12:00 is unfinished
KEY = "SECRET-KEY-123456"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(http_client, "_sleep", lambda s: None)
    monkeypatch.setattr(http_client, "_random", lambda: 0.0)
    monkeypatch.setattr(market_data, "reset_host_preference",
                        market_data.reset_host_preference)
    market_data.reset_host_preference()


def ms(stamp):
    return int(pd.Timestamp(stamp).timestamp() * 1000)


def kline(stamp, price=100.0, high=None, low=None):
    return [ms(stamp), str(price), str(high or price + 0.5),
            str(low or price - 0.5), str(price), "10", ms(stamp) + 59999,
            "0", 1, "0", "0", "0"]


def fake_binance(first, count, drop=(), extra=()):
    """A Binance that serves `count` 1m candles from `first`."""
    times = [pd.Timestamp(first) + pd.Timedelta(minutes=i)
             for i in range(count) if i not in drop]
    calls = []

    def get(path, params, label):
        calls.append(dict(params))
        lo, hi = params["startTime"], params["endTime"]
        rows = [kline(t) for t in times if lo <= ms(t) <= hi]
        rows += [r for r in extra if lo <= r[0] <= hi]
        return rows[:params["limit"]]

    get.calls = calls
    return get


def td_row(stamp, price=1.1):
    return {"datetime": pd.Timestamp(stamp).strftime("%Y-%m-%d %H:%M:%S"),
            "open": str(price), "high": str(price + 0.0002),
            "low": str(price - 0.0002), "close": str(price)}


class FakeTwelve:
    """Stands in for TwelveDataClient.window()."""

    def __init__(self, times, limit=mc.TWELVE_PAGE, empty_message=None):
        self.times = sorted(times)
        self.limit = limit
        self.calls = []

    def window(self, symbol, start, end_inclusive):
        self.calls.append((start, end_inclusive))
        rows = [t for t in self.times if start <= t <= end_inclusive]
        rows = rows[: self.limit]
        frame = pd.DataFrame([td_row(t) for t in rows])

        if frame.empty:
            return pd.DataFrame(columns=mc.COLUMNS)

        frame = frame.rename(columns={"datetime": "open_time"})
        frame["volume"] = 0.0
        return frame[mc.COLUMNS]


def minutes(first, count, step=1):
    return [pd.Timestamp(first) + pd.Timedelta(minutes=i * step)
            for i in range(count)]


# ---------------------------------------------------------------------
# Binance: pagination, unfinished candles, gaps
# ---------------------------------------------------------------------

def test_binance_paginates_beyond_one_thousand(tmp_path):
    start = pd.Timestamp("2026-12-06T00:00:00+00:00")
    get = fake_binance(start, 3200)
    results, failures = mc.run(
        "CRYPTO", ["BTCUSDT"], tmp_path, start, None, "new", False,
        crypto_get=get, now=NOW, log=lambda *_: None)
    assert not failures
    report = results["BTCUSDT"]
    assert report["candles"] == 3200
    assert len(get.calls) == 4                      # 1000+1000+1000+200
    assert all(c["limit"] == 1000 and c["interval"] == "1m"
               for c in get.calls)
    starts = [c["startTime"] for c in get.calls]
    assert starts == sorted(starts) and len(set(starts)) == 4
    assert report["missing_intervals"]["gaps"] == 0


def test_unfinished_candle_is_never_written(tmp_path):
    start = NOW.floor("min") - pd.Timedelta(minutes=5)
    # the provider (wrongly) also returns the still-open 12:00 candle
    get = fake_binance(start, 6, extra=[kline(NOW.floor("min"))])
    results, _ = mc.run("CRYPTO", ["BTCUSDT"], tmp_path, start, None,
                        "new", False, crypto_get=get, now=NOW,
                        log=lambda *_: None)
    frame = mc.read_dataset(tmp_path / "CRYPTO_BTCUSDT.csv")
    assert frame["open_time"].max() == pd.Timestamp(
        "2026-12-08T11:59:00+00:00")
    assert results["BTCUSDT"]["last_candle"].startswith("2026-12-08T11:59")
    # and the request itself never asked for the open minute
    assert all(c["endTime"] < ms(NOW.floor("min")) for c in get.calls)


def test_missing_intervals_are_reported_and_never_filled(tmp_path):
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    get = fake_binance(start, 60, drop=set(range(20, 25)) | {40})
    results, _ = mc.run("CRYPTO", ["ETHUSDT"], tmp_path, start, None,
                        "new", False, crypto_get=get, now=NOW,
                        log=lambda *_: None)
    r = results["ETHUSDT"]
    assert r["candles"] == 54
    gaps = r["missing_intervals"]
    assert gaps["gaps"] == 2 and gaps["missing_minutes"] == 6
    assert gaps["unexplained_gaps"] == 2
    assert [g["minutes"] for g in gaps["listed"]] == [5, 1]
    frame = mc.read_dataset(tmp_path / "CRYPTO_ETHUSDT.csv")
    assert len(frame) == 54 and r["gaps_filled"] is False


def test_binance_error_payload_and_malformed_rows_fail_cleanly(tmp_path):
    with pytest.raises(mc.CollectorError, match="Binance error"):
        mc.fetch_binance(
            "BTCUSDT", pd.Timestamp("2026-12-07", tz="UTC"),
            pd.Timestamp("2026-12-08", tz="UTC"),
            get=lambda *a: {"code": -1121, "msg": "Invalid symbol."})

    with pytest.raises(mc.CollectorError, match="malformed"):
        mc.fetch_binance(
            "BTCUSDT", pd.Timestamp("2026-12-07", tz="UTC"),
            pd.Timestamp("2026-12-08", tz="UTC"),
            get=lambda *a: [["bad"]])


def test_paging_that_does_not_advance_is_stopped():
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    stuck = [kline(pd.Timestamp("2026-12-07T09:00:00+00:00"))] * 1000

    with pytest.raises(mc.CollectorError, match="did not advance"):
        mc.fetch_binance("BTCUSDT", start, start + pd.Timedelta(days=1),
                         get=lambda *a: stuck)


# ---------------------------------------------------------------------
# Retries and rate limits (real http_client, fake network)
# ---------------------------------------------------------------------

class Resp:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


def test_binance_retries_transient_errors_and_fails_over(monkeypatch):
    seen = []
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    sequence = [Resp(500), requests.ConnectionError("x"),
                Resp(200, [kline(start)])]

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append(url.split("/api")[0])
        item = sequence.pop(0)

        if isinstance(item, Exception):
            raise item

        return item

    monkeypatch.setattr(requests, "get", fake_get)
    frame = mc.fetch_binance("BTCUSDT", start,
                             start + pd.Timedelta(minutes=1))
    assert len(frame) == 1 and len(seen) == 3
    assert len(set(seen)) == 2                      # failed over to 2nd host


def test_binance_rate_limit_is_waited_out(monkeypatch):
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    waits = []
    monkeypatch.setattr(http_client, "_sleep", waits.append)
    sequence = [Resp(429, headers={"Retry-After": "3"}),
                Resp(200, [kline(start)])]
    monkeypatch.setattr(requests, "get", lambda *a, **k: sequence.pop(0))
    frame = mc.fetch_binance("BTCUSDT", start,
                             start + pd.Timedelta(minutes=1))
    assert len(frame) == 1 and waits and waits[0] >= 3


def test_binance_gives_up_after_the_attempt_limit(monkeypatch):
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp(503))

    with pytest.raises(RuntimeError):
        mc.fetch_binance("BTCUSDT", start,
                         start + pd.Timedelta(minutes=1))


def client_with(monkeypatch, responses, **kw):
    queue = list(responses)
    sent = []

    def fake_get(url, params=None, headers=None, timeout=None):
        sent.append({"params": dict(params), "headers": dict(headers)})
        return queue.pop(0)

    monkeypatch.setattr(requests, "get", fake_get)
    client = mc.TwelveDataClient(
        api_key=KEY, limiter=http_client.RateLimiter(1000, 60.0), **kw)
    client.sent = sent
    return client


def test_twelve_data_rate_limit_body_and_http_are_retried(monkeypatch):
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    client = client_with(monkeypatch, [
        Resp(429),
        Resp(200, {"status": "error", "code": 429, "message": "limit"}),
        Resp(200, {"values": [td_row(start)]}),
    ])
    frame = client.window("EUR/USD", start, start)
    assert len(frame) == 1 and client.requests == 3
    sent = client.sent[-1]
    assert sent["params"]["timezone"] == "UTC"
    assert sent["params"]["order"] == "ASC"
    assert sent["params"]["start_date"] == "2026-12-07 10:00:00"
    assert KEY not in json.dumps(sent["params"])


def test_api_key_is_never_leaked(monkeypatch, capsys, caplog, tmp_path):
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    client = client_with(monkeypatch, [Resp(401, {})])

    with pytest.raises(mc.CollectorError) as info:
        client.window("EUR/USD", start, start)

    assert KEY not in str(info.value)
    client = client_with(monkeypatch, [Resp(200, {
        "status": "error", "code": 401,
        "message": f"bad key {KEY}"})])

    with pytest.raises(mc.CollectorError) as info:
        client.window("EUR/USD", start, start)

    assert KEY not in str(info.value) and "***" in str(info.value)
    assert KEY not in capsys.readouterr().out + caplog.text


def test_missing_key_is_refused_without_a_request(monkeypatch, tmp_path,
                                                  capsys):
    monkeypatch.delenv("TWELVE_DATA_API_KEY", raising=False)
    code = mc.main(["forex", "--out-dir", str(tmp_path), "--days", "1"],
                   now=NOW)
    assert code == mc.EXIT_REFUSED
    assert "TWELVE_DATA_API_KEY" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_request_budget_is_enforced(monkeypatch):
    start = pd.Timestamp("2026-12-07T10:00:00+00:00")
    client = client_with(monkeypatch, [
        Resp(200, {"values": [td_row(start)]})] * 5, max_requests=2)
    client.window("EUR/USD", start, start)
    client.window("EUR/USD", start, start)

    with pytest.raises(mc.CollectorError, match="budget"):
        client.window("EUR/USD", start, start)


def test_twelve_data_no_data_window_is_empty_not_an_error(monkeypatch):
    start = pd.Timestamp("2026-12-05T10:00:00+00:00")   # Saturday
    client = client_with(monkeypatch, [Resp(200, {
        "status": "error", "code": 400,
        "message": "No data is available on the specified dates."})])
    assert client.window("EUR/USD", start, start).empty


# ---------------------------------------------------------------------
# Twelve Data: windows, truncation, weekends, holidays
# ---------------------------------------------------------------------

def test_twelve_data_walks_windows_and_resumes_truncated_pages():
    start = pd.Timestamp("2026-12-07T00:00:00+00:00")        # Monday
    times = minutes(start, 12000)
    fake = FakeTwelve(times, limit=4000)       # provider cuts pages short
    end = start + pd.Timedelta(minutes=12000)
    frame = mc.fetch_twelve("EUR/USD", start, end, fake)
    cleaned, counts = mc.clean(frame, end)
    assert len(cleaned) == 12000 and counts["duplicates"] == 0
    assert len(fake.calls) >= 3
    spans = [(b - a) / mc.ONE_MINUTE + 1 for a, b in fake.calls]
    assert max(spans) <= mc.TWELVE_PAGE


def test_forex_weekend_is_explained_and_nothing_is_invented(tmp_path):
    friday = pd.Timestamp("2026-12-04T21:00:00+00:00")
    week1 = minutes(friday, 55)                              # to 21:54
    week2 = minutes(pd.Timestamp("2026-12-06T22:05:00+00:00"), 60)
    fake = FakeTwelve(week1 + week2)
    results, failures = mc.run(
        "FOREX", ["EUR/USD"], tmp_path, friday,
        pd.Timestamp("2026-12-07T00:00:00+00:00"), "new", False,
        twelve_client=fake, now=NOW, log=lambda *_: None)
    assert not failures
    r = results["EUR/USD"]
    assert r["candles"] == 115
    assert r["missing_intervals"]["gaps"] == 1
    gap = r["missing_intervals"]["listed"][0]
    assert gap["explained_by_weekend_closure"] is True
    assert r["missing_intervals"]["unexplained_gaps"] == 0
    frame = mc.read_dataset(tmp_path / "FOREX_EURUSD.csv")
    assert not ((frame["open_time"].dt.dayofweek == 5).any())


def test_holiday_style_gap_midweek_is_unexplained_and_unfilled(tmp_path):
    start = pd.Timestamp("2026-12-09T10:00:00+00:00")   # Wednesday
    times = minutes(start, 30) + minutes(start + pd.Timedelta(hours=3), 30)
    fake = FakeTwelve(times)
    results, _ = mc.run(
        "FOREX", ["GBP/USD"], tmp_path, start,
        pd.Timestamp("2026-12-09T14:00:00+00:00"), "new", False,
        twelve_client=fake, now=pd.Timestamp("2026-12-10T00:00:00+00:00"),
        log=lambda *_: None)
    r = results["GBP/USD"]
    assert r["candles"] == 60
    assert r["missing_intervals"]["unexplained_gaps"] == 1
    assert r["missing_intervals"]["unexplained_minutes"] == 150


# ---------------------------------------------------------------------
# Cleaning: duplicates, invalid OHLC, timezones
# ---------------------------------------------------------------------

def test_duplicates_and_invalid_rows_are_counted_and_removed():
    t = pd.Timestamp("2026-12-07T10:00:00+00:00")
    rows = [
        (t, 1, 2, 0.5, 1.5, 1),
        (t + mc.ONE_MINUTE, 1, 2, 0.5, 1.5, 1),
        (t + mc.ONE_MINUTE, 1, 3, 0.5, 1.6, 2),         # duplicate, last wins
        (t + 2 * mc.ONE_MINUTE, 1, 0.9, 0.5, 1.5, 1),   # high < open
        (t + 3 * mc.ONE_MINUTE, -1, 2, 0.5, 1.5, 1),    # negative price
        (t + 4 * mc.ONE_MINUTE, 1, 2, 3, 1.5, 1),       # low > high
        (t + 5 * mc.ONE_MINUTE, "x", 2, 0.5, 1.5, 1),   # unparseable
    ]
    frame = pd.DataFrame(rows, columns=mc.COLUMNS)
    out, counts = mc.clean(frame, t + pd.Timedelta(hours=1))
    assert len(out) == 2
    assert counts["duplicates"] == 1
    assert counts["invalid_ohlc"] == 3
    assert counts["unparseable"] == 1
    assert out["high"].tolist()[1] == 3.0


def test_timestamps_are_converted_to_utc():
    assert mc.to_utc("2026-12-07T10:00:00+01:00") == pd.Timestamp(
        "2026-12-07T09:00:00+00:00")
    assert mc.to_utc("2026-12-07 10:00:00") == pd.Timestamp(
        "2026-12-07T10:00:00+00:00")
    frame = pd.DataFrame({
        "open_time": ["2026-12-07 10:00:00", "2026-12-07T11:01:00+01:00"],
        "open": [1, 1], "high": [2, 2], "low": [0.5, 0.5],
        "close": [1, 1], "volume": [0, 0]})
    out, _ = mc.clean(frame, pd.Timestamp("2026-12-08", tz="UTC"))
    assert str(out["open_time"].dt.tz) == "UTC"
    assert out["open_time"].tolist() == [
        pd.Timestamp("2026-12-07T10:00:00+00:00"),
        pd.Timestamp("2026-12-07T10:01:00+00:00")]


def test_cli_start_with_offset_is_sent_as_utc(tmp_path):
    get = fake_binance("2026-12-07T08:00:00+00:00", 120)
    code = mc.main(
        ["crypto", "--out-dir", str(tmp_path), "--symbols", "BTCUSDT",
         "--start", "2026-12-07T10:00:00+02:00",
         "--end", "2026-12-07T09:00:00+00:00"],
        crypto_get=get, now=NOW, log=lambda *_: None)
    assert code == 0
    assert get.calls[0]["startTime"] == ms("2026-12-07T08:00:00+00:00")
    frame = mc.read_dataset(tmp_path / "CRYPTO_BTCUSDT.csv")
    assert frame["open_time"].iloc[0] == pd.Timestamp(
        "2026-12-07T08:00:00+00:00")
    assert frame["open_time"].iloc[-1] == pd.Timestamp(
        "2026-12-07T08:59:00+00:00")


# ---------------------------------------------------------------------
# CSV compatibility, manifest, overwrite and incremental safety
# ---------------------------------------------------------------------

def make(tmp_path, count=120, first="2026-12-07T08:00:00+00:00", **kw):
    get = fake_binance(first, count + 500)
    start = pd.Timestamp(first)
    return mc.run("CRYPTO", ["BTCUSDT"], tmp_path, start,
                  start + pd.Timedelta(minutes=count), kw.pop("mode", "new"),
                  kw.pop("confirmed", False), crypto_get=get, now=NOW,
                  log=lambda *_: None)


def test_csv_is_exactly_what_shadow_validate_reads(tmp_path):
    make(tmp_path)
    text = (tmp_path / "CRYPTO_BTCUSDT.csv").read_text().splitlines()
    assert text[0] == "open_time,open,high,low,close,volume"
    assert re.fullmatch(r"2026-12-07T08:00:00\+00:00,.*", text[1])
    store = shadow_validate.CandleStore(tmp_path)
    assert store.has("CRYPTO", "BTCUSDT") and not store.problems
    frame = store.frames[("CRYPTO", "BTCUSDT")]
    assert len(frame) == 120
    assert frame["open_time"].iloc[0] == pd.Timestamp(
        "2026-12-07T08:00:00+00:00")
    assert store.coverage()["CRYPTO:BTCUSDT"]["gaps"] == 0


def test_forex_csv_name_matches_the_validator(tmp_path):
    start = pd.Timestamp("2026-12-09T10:00:00+00:00")
    mc.run("FOREX", ["EUR/CHF"], tmp_path, start,
           start + pd.Timedelta(minutes=40), "new", False,
           twelve_client=FakeTwelve(minutes(start, 40)),
           now=pd.Timestamp("2026-12-10T00:00:00+00:00"),
           log=lambda *_: None)
    assert (tmp_path / "FOREX_EURCHF.csv").exists()
    store = shadow_validate.CandleStore(tmp_path)
    assert store.has("FOREX", "EUR/CHF")


def test_manifest_records_range_source_and_hash(tmp_path):
    results, _ = make(tmp_path)
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    entry = manifest["datasets"]["CRYPTO_BTCUSDT.csv"]
    assert entry["sha256"] == mc.sha256_file(
        tmp_path / "CRYPTO_BTCUSDT.csv")
    assert entry["source"] == mc.CRYPTO_SOURCE
    assert entry["first_candle"] and entry["last_candle"]
    assert entry["symbol"] == "BTCUSDT" and entry["market"] == "CRYPTO"
    assert entry["downloaded_at"].endswith("+00:00")
    assert entry["requested_start"] and entry["requested_end"]
    assert not list(tmp_path.glob("*.tmp"))
    blob = (tmp_path / "manifest.json").read_text().lower()
    assert "api" not in blob.replace("api/v3", "") or "key" not in blob


def test_existing_dataset_is_not_overwritten_without_permission(tmp_path):
    make(tmp_path)
    before = mc.sha256_file(tmp_path / "CRYPTO_BTCUSDT.csv")
    _, failures = make(tmp_path)
    assert failures["BTCUSDT"][0] == "REFUSED"
    _, failures = make(tmp_path, mode="overwrite", confirmed=False)
    assert failures["BTCUSDT"][0] == "REFUSED"
    assert mc.sha256_file(tmp_path / "CRYPTO_BTCUSDT.csv") == before
    results, failures = make(tmp_path, count=60, mode="overwrite",
                             confirmed=True)
    assert not failures and results["BTCUSDT"]["candles"] == 60


def test_cli_overwrite_needs_yes_and_refuses_conflicting_modes(tmp_path):
    get = fake_binance("2026-12-07T08:00:00+00:00", 300)
    args = ["crypto", "--out-dir", str(tmp_path), "--symbols", "BTCUSDT",
            "--start", "2026-12-07T08:00:00+00:00",
            "--end", "2026-12-07T09:00:00+00:00"]
    assert mc.main(args, crypto_get=get, now=NOW,
                   log=lambda *_: None) == mc.EXIT_OK
    assert mc.main(args, crypto_get=get, now=NOW,
                   log=lambda *_: None) == mc.EXIT_REFUSED
    assert mc.main(args + ["--overwrite"], crypto_get=get, now=NOW,
                   log=lambda *_: None) == mc.EXIT_REFUSED
    assert mc.main(args + ["--overwrite", "--yes"], crypto_get=get,
                   now=NOW, log=lambda *_: None) == mc.EXIT_OK
    assert mc.main(args + ["--overwrite", "--incremental"],
                   now=NOW) == mc.EXIT_REFUSED


def test_incremental_appends_only_new_closed_candles(tmp_path):
    first = "2026-12-07T08:00:00+00:00"
    make(tmp_path, count=120)
    old_lines = (tmp_path / "CRYPTO_BTCUSDT.csv").read_text().splitlines()
    get = fake_binance(first, 400)
    results, failures = mc.run(
        "CRYPTO", ["BTCUSDT"], tmp_path, None,
        pd.Timestamp(first) + pd.Timedelta(minutes=200), "incremental",
        False, crypto_get=get, now=NOW, log=lambda *_: None)
    assert not failures
    new_lines = (tmp_path / "CRYPTO_BTCUSDT.csv").read_text().splitlines()
    assert new_lines[:len(old_lines)] == old_lines      # untouched history
    assert results["BTCUSDT"]["candles"] == 200
    assert results["BTCUSDT"]["new_candles_added"] == 80
    # the last stored candle was re-fetched to detect revisions
    assert get.calls[0]["startTime"] == ms(
        pd.Timestamp(first) + pd.Timedelta(minutes=119))
    assert results["BTCUSDT"]["sha256"] == json.loads(
        (tmp_path / "manifest.json").read_text())["datasets"][
        "CRYPTO_BTCUSDT.csv"]["sha256"]


def test_incremental_refuses_a_file_changed_behind_its_back(tmp_path):
    make(tmp_path)
    path = tmp_path / "CRYPTO_BTCUSDT.csv"
    path.write_text(path.read_text().replace("100.0", "101.0", 1))
    first = "2026-12-07T08:00:00+00:00"
    _, failures = mc.run(
        "CRYPTO", ["BTCUSDT"], tmp_path, None, None, "incremental", False,
        crypto_get=fake_binance(first, 400), now=NOW, log=lambda *_: None)
    assert failures["BTCUSDT"][0] == "REFUSED"
    assert "modified" in failures["BTCUSDT"][1]


def test_incremental_without_manifest_is_refused(tmp_path):
    make(tmp_path)
    (tmp_path / "manifest.json").unlink()
    _, failures = mc.run(
        "CRYPTO", ["BTCUSDT"], tmp_path, None, None, "incremental", False,
        crypto_get=fake_binance("2026-12-07T08:00:00+00:00", 400),
        now=NOW, log=lambda *_: None)
    assert failures["BTCUSDT"][0] == "REFUSED"


def test_incremental_refuses_when_the_provider_revises_history(tmp_path):
    first = "2026-12-07T08:00:00+00:00"
    make(tmp_path, count=120)
    path = tmp_path / "CRYPTO_BTCUSDT.csv"
    before = mc.sha256_file(path)
    revised = fake_binance(first, 400)

    def get(p, params, label):
        rows = revised(p, params, label)

        for row in rows:
            row[4] = "250.0"                   # changed close
            row[2] = "300.0"

        return rows

    _, failures = mc.run(
        "CRYPTO", ["BTCUSDT"], tmp_path, None, None, "incremental", False,
        crypto_get=get, now=NOW, log=lambda *_: None)
    assert failures["BTCUSDT"][0] == "FAILED"
    assert "differs" in failures["BTCUSDT"][1]
    assert mc.sha256_file(path) == before


def test_failed_download_leaves_no_partial_file(tmp_path):
    def broken(path, params, label):
        raise RuntimeError("network down")

    with pytest.raises(RuntimeError):
        mc.run("CRYPTO", ["BTCUSDT"], tmp_path,
               pd.Timestamp("2026-12-07", tz="UTC"), None, "new", False,
               crypto_get=broken, now=NOW, log=lambda *_: None)

    assert not list(tmp_path.glob("*.csv"))
    assert not list(tmp_path.glob("*.tmp"))


def test_start_not_before_end_and_bad_arguments(tmp_path, capsys):
    code = mc.main(["crypto", "--out-dir", str(tmp_path), "--days", "1",
                    "--symbols", "DOGEUSDT"], now=NOW)
    assert code == mc.EXIT_REFUSED
    code = mc.main(["crypto", "--out-dir", str(tmp_path)], now=NOW)
    assert code == mc.EXIT_REFUSED
    assert "--start or --days" in capsys.readouterr().err
    code = mc.main(["crypto", "--out-dir", str(tmp_path), "--start",
                    "not-a-date"], now=NOW)
    assert code == mc.EXIT_REFUSED


def test_default_symbols_are_the_bots_instruments(tmp_path):
    assert config.CRYPTO_SYMBOLS == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert config.FOREX_SYMBOLS == [
        "EUR/USD", "GBP/USD", "EUR/GBP", "USD/CHF", "EUR/CHF"]


# ---------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------

def test_collector_has_no_database_or_telegram_access():
    text = Path(mc.__file__).read_text()
    code = "\n".join(l for l in text.splitlines()
                     if not l.lstrip().startswith("#"))

    for forbidden in ("import db", "from db", "DATABASE_PATH",
                      "sqlite3", "telegram", "TELEGRAM", "shadow_ledger",
                      "signal_tracker", "notifications"):
        assert forbidden not in code, forbidden

    for module in ("main.py", "notifications.py", "signal_tracker.py",
                   "signal_engine.py", "forex_signal_engine.py"):
        assert "market_data_collector" not in Path(module).read_text()


def test_running_the_collector_does_not_need_the_database(tmp_path,
                                                          monkeypatch):
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    make(tmp_path)
    assert (tmp_path / "CRYPTO_BTCUSDT.csv").exists()


def test_coverage_file_describes_every_dataset_and_excludes_weekends(
        tmp_path):
    get = fake_binance("2026-12-07T08:00:00+00:00", 300)
    mc.main(["crypto", "--out-dir", str(tmp_path), "--symbols", "BTCUSDT",
             "--start", "2026-12-07T08:00:00+00:00",
             "--end", "2026-12-07T09:00:00+00:00"],
            crypto_get=get, now=NOW, log=lambda *_: None)
    friday = pd.Timestamp("2026-12-04T21:00:00+00:00")
    times = minutes(friday, 55) + minutes("2026-12-06T22:05:00+00:00", 60)
    mc.main(["forex", "--out-dir", str(tmp_path), "--symbols", "EUR/USD",
             "--start", "2026-12-04T21:00:00+00:00",
             "--end", "2026-12-07T00:00:00+00:00"],
            twelve_client=FakeTwelve(times), now=NOW, log=lambda *_: None)
    text = (tmp_path / "COVERAGE.md").read_text()
    assert "CRYPTO BTCUSDT" in text and "FOREX EUR/USD" in text
    entry = json.loads((tmp_path / "manifest.json").read_text())[
        "datasets"]["FOREX_EURUSD.csv"]
    assert entry["coverage_pct"] < 10
    assert entry["coverage_excluding_weekend_closure_pct"] == 100.0
