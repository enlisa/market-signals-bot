import pandas as pd
import pytest
import requests

import config
import forex_data
import http_client
import market_data
from helpers import make_1m


class Resp:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is ValueError:
            raise ValueError("bad json")
        return self._payload


def script(monkeypatch, steps, calls=None):
    """requests.get returns/raises the scripted steps in order."""
    seq = list(steps)
    log = calls if calls is not None else []

    def fake(url, params=None, headers=None, timeout=None):
        log.append(url)
        step = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(http_client.requests, "get", fake)
    return log


# ---------------------------------------------------------------
# request_json
# ---------------------------------------------------------------

def test_retries_server_errors_then_succeeds(monkeypatch):
    calls = script(monkeypatch, [Resp(500), Resp(502), Resp(200, {"ok": 1})])

    assert http_client.request_json("http://x", max_attempts=4) == {"ok": 1}
    assert len(calls) == 3


def test_retries_timeouts_and_connection_errors(monkeypatch):
    script(monkeypatch, [requests.Timeout("t"),
                         requests.ConnectionError("c"),
                         Resp(200, [1])])

    assert http_client.request_json("http://x") == [1]


def test_exhausted_retries_raise_transient(monkeypatch):
    calls = script(monkeypatch, [Resp(503)])

    with pytest.raises(http_client.TransientApiError):
        http_client.request_json("http://x", max_attempts=3)

    assert len(calls) == 3


def test_429_honours_retry_after_and_backoff(monkeypatch):
    waits = []
    monkeypatch.setattr(http_client, "_sleep", waits.append)
    script(monkeypatch, [Resp(429, headers={"Retry-After": "7"}),
                         Resp(200, {"ok": True})])

    assert http_client.request_json("http://x") == {"ok": True}
    assert waits == [7.0]


def test_429_exhausted_raises_rate_limit_error(monkeypatch):
    script(monkeypatch, [Resp(429)])

    with pytest.raises(http_client.RateLimitError):
        http_client.request_json("http://x", max_attempts=2)


def test_backoff_grows_exponentially_and_is_capped(monkeypatch):
    waits = []
    monkeypatch.setattr(http_client, "_sleep", waits.append)
    script(monkeypatch, [Resp(500)])

    with pytest.raises(http_client.ApiError):
        http_client.request_json("http://x", max_attempts=5,
                                base_delay=1, max_delay=4)

    assert waits == [1, 2, 4, 4]


@pytest.mark.parametrize("status", [451, 403])
def test_geo_block_is_not_retried(monkeypatch, status):
    calls = script(monkeypatch, [Resp(status)])

    with pytest.raises(http_client.GeoBlockedError):
        http_client.request_json("http://x", max_attempts=4)

    assert len(calls) == 1


def test_client_errors_are_not_retried(monkeypatch):
    calls = script(monkeypatch, [Resp(400)])

    with pytest.raises(http_client.ApiError):
        http_client.request_json("http://x")

    assert len(calls) == 1


def test_invalid_json_raises(monkeypatch):
    script(monkeypatch, [Resp(200, ValueError)])

    with pytest.raises(http_client.ApiError):
        http_client.request_json("http://x")


def test_body_level_rate_limit_is_retried(monkeypatch):
    calls = script(monkeypatch, [
        Resp(200, {"status": "error", "code": 429}),
        Resp(200, {"values": []})])

    out = http_client.request_json(
        "http://x", body_check=forex_data._is_rate_limited)

    assert out == {"values": []}
    assert len(calls) == 2


def test_errors_never_contain_url_or_secret(monkeypatch):
    secret = "SUPERSECRETKEY123"
    script(monkeypatch, [requests.ConnectionError(
        f"https://api.x.com/?apikey={secret}")])

    with pytest.raises(http_client.ApiError) as exc:
        http_client.request_json(
            "https://api.x.com/", params={"apikey": secret},
            headers={"Authorization": f"apikey {secret}"},
            max_attempts=2)

    assert secret not in str(exc.value)
    assert "api.x.com" not in str(exc.value)


def test_rate_limiter_blocks_when_window_full():
    now = [0.0]
    slept = []

    def sleeper(s):
        slept.append(s)
        now[0] += s

    limiter = http_client.RateLimiter(
        2, 60.0, clock=lambda: now[0], sleeper=sleeper)

    limiter.acquire()
    limiter.acquire()
    assert slept == []

    limiter.acquire()          # third call must wait for the window
    assert sum(slept) == pytest.approx(60.0, abs=0.5)


# ---------------------------------------------------------------
# Binance failover
# ---------------------------------------------------------------

def klines_payload(n=300, symbol_price=100.0):
    df = make_1m(n=n, base=symbol_price)
    out = []
    for _, r in df.iterrows():
        ot = int(r.open_time.timestamp() * 1000)
        out.append([ot, str(r.open), str(r.high), str(r.low),
                    str(r.close), str(r.volume), ot + 59_999,
                    "0", 0, "0", "0", "0"])
    return out


@pytest.fixture(autouse=True)
def fresh_hosts():
    market_data.reset_host_preference()
    yield
    market_data.reset_host_preference()


def host_router(monkeypatch, behaviour):
    """behaviour: {host_substring: [responses...]}"""
    calls = []

    def fake(url, params=None, headers=None, timeout=None):
        calls.append(url)
        for key, steps in behaviour.items():
            if key in url:
                step = steps.pop(0) if len(steps) > 1 else steps[0]
                if isinstance(step, Exception):
                    raise step
                return step
        raise AssertionError(url)

    monkeypatch.setattr(http_client.requests, "get", fake)
    return calls


def test_primary_used_when_healthy(monkeypatch):
    calls = host_router(monkeypatch, {
        "api.binance.com": [Resp(200, klines_payload())]})

    df = market_data.get_market_data("BTCUSDT", "1m", 300)

    assert len(df) > 200
    assert all("api.binance.com" in c for c in calls)


def test_fails_over_to_data_api_on_451(monkeypatch):
    calls = host_router(monkeypatch, {
        "api.binance.com": [Resp(451)],
        "data-api.binance.vision": [Resp(200, klines_payload())]})

    df = market_data.get_market_data("BTCUSDT", "1m", 300)

    assert len(df) > 200
    assert any("data-api.binance.vision" in c for c in calls)

    # next call goes straight to the fallback (preference window)
    calls.clear()
    market_data.get_market_data("BTCUSDT", "1m", 300)
    assert "data-api.binance.vision" in calls[0]


def test_fails_over_after_repeated_server_errors(monkeypatch):
    calls = host_router(monkeypatch, {
        "api.binance.com": [Resp(500)],
        "data-api.binance.vision": [Resp(200, klines_payload())]})

    assert len(market_data.get_market_data("BTCUSDT", "1m", 300)) > 200
    assert sum("api.binance.com" in c for c in calls) == 2  # fast failover


def test_both_hosts_down_raises_runtime_error(monkeypatch):
    host_router(monkeypatch, {
        "api.binance.com": [Resp(500)],
        "data-api.binance.vision": [Resp(503)]})

    with pytest.raises(RuntimeError):
        market_data.get_market_data("BTCUSDT", "1m", 300)


def test_primary_probed_again_after_preference_expires(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(market_data, "_monotonic", lambda: clock[0])
    host_router(monkeypatch, {
        "api.binance.com": [Resp(451), Resp(200, klines_payload())],
        "data-api.binance.vision": [Resp(200, klines_payload())]})

    market_data.get_market_data("BTCUSDT", "1m", 300)   # primary 451
    clock[0] = market_data.GEO_BLOCK_PREFERENCE_SECONDS + 1
    assert market_data._ordered_hosts()[0].endswith("api.binance.com")


def test_unsupported_symbol_and_interval_rejected():
    with pytest.raises(ValueError):
        market_data.get_market_data("DOGEUSDT", "1m", 10)
    with pytest.raises(ValueError):
        market_data.get_market_data("BTCUSDT", "7m", 10)
    with pytest.raises(ValueError):
        market_data.get_market_data("BTCUSDT", "1m", 5000)


def test_unfinished_candle_is_dropped(monkeypatch):
    payload = klines_payload(300)
    now_ms = int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)
    payload[-1][0] = now_ms - 10_000
    payload[-1][6] = now_ms + 50_000          # closes in the future
    host_router(monkeypatch, {"api.binance.com": [Resp(200, payload)]})

    df = market_data.get_market_data("BTCUSDT", "1m", 300)
    assert len(df) == 299


def test_binance_error_object_is_rejected(monkeypatch):
    host_router(monkeypatch, {"api.binance.com": [
        Resp(200, {"code": -1121, "msg": "Invalid symbol."})]})

    with pytest.raises(ValueError):
        market_data.get_market_data("BTCUSDT", "1m", 300)


def test_book_ticker(monkeypatch):
    host_router(monkeypatch, {"api.binance.com": [
        Resp(200, {"bidPrice": "99.9", "askPrice": "100.0"})]})

    q = market_data.get_book_ticker("BTCUSDT")
    assert q == {"bid": 99.9, "ask": 100.0,
                 "spread": pytest.approx(0.1)}


def test_book_ticker_rejects_crossed_quote(monkeypatch):
    host_router(monkeypatch, {"api.binance.com": [
        Resp(200, {"bidPrice": "101", "askPrice": "100"})]})

    with pytest.raises(ValueError):
        market_data.get_book_ticker("BTCUSDT")


# ---------------------------------------------------------------
# Twelve Data
# ---------------------------------------------------------------

def forex_payload(n=300):
    df = make_1m(n=n, base=1.1, vol=0.00005)
    values = [{
        "datetime": r.open_time.strftime("%Y-%m-%d %H:%M:%S"),
        "open": f"{r.open:.6f}", "high": f"{r.high:.6f}",
        "low": f"{r.low:.6f}", "close": f"{r.close:.6f}"}
        for _, r in df.iloc[::-1].iterrows()]
    return {"meta": {}, "values": values, "status": "ok"}


@pytest.fixture
def td_key(monkeypatch):
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "TDKEY-SECRET-123456")
    monkeypatch.setattr(forex_data, "_limiter",
                        http_client.RateLimiter(1000, 60))


def test_forex_missing_key_raises(monkeypatch):
    monkeypatch.delenv("TWELVE_DATA_API_KEY", raising=False)

    with pytest.raises(ValueError, match="TWELVE_DATA_API_KEY"):
        forex_data.get_forex_data("EUR/USD", "1min", 100)


def test_forex_success(monkeypatch, td_key):
    script(monkeypatch, [Resp(200, forex_payload())])

    df = forex_data.get_forex_data("EUR/USD", "1min", 300)

    assert len(df) >= 299 and (df["volume"] == 0).all()
    assert list(df.columns) == ["open_time", "open", "high",
                                "low", "close", "volume"]


def test_forex_body_429_retried_then_succeeds(monkeypatch, td_key):
    calls = script(monkeypatch, [
        Resp(200, {"status": "error", "code": 429,
                   "message": "run out of API credits"}),
        Resp(200, forex_payload())])

    assert len(forex_data.get_forex_data("EUR/USD", "1min", 300)) > 200
    assert len(calls) == 2


def test_forex_http_429_exhausted_gives_clear_error_without_key(
        monkeypatch, td_key):
    script(monkeypatch, [Resp(429)])

    with pytest.raises(RuntimeError) as exc:
        forex_data.get_forex_data("EUR/USD", "1min", 300)

    assert "rate limited" in str(exc.value)
    assert "TDKEY-SECRET-123456" not in str(exc.value)


def test_forex_api_error_payload(monkeypatch, td_key):
    script(monkeypatch, [Resp(200, {"status": "error", "code": 400,
                                    "message": "bad symbol"})])

    with pytest.raises(ValueError, match="bad symbol"):
        forex_data.get_forex_data("EUR/USD", "1min", 300)


def test_forex_unsupported_symbol(monkeypatch, td_key):
    with pytest.raises(ValueError):
        forex_data.get_forex_data("XAU/USD", "1min", 100)


def test_forex_request_accounting_counts(monkeypatch, td_key):
    forex_data._usage.update(day=None, count=0)
    script(monkeypatch, [Resp(200, forex_payload())])
    forex_data.get_forex_data("EUR/USD", "1min", 300)
    forex_data.get_forex_data("GBP/USD", "1min", 300)

    assert forex_data._usage["count"] == 2


def test_resample_requires_complete_buckets():
    full = make_1m(n=60, base=1.1)
    missing = full["open_time"].iloc[30]
    df = full.drop(index=[30]).reset_index(drop=True)  # break one bucket

    out = forex_data.resample_forex_data(df, "5min")
    starts = set(out["open_time"])

    assert missing.floor("5min") not in starts
    # all other fully present buckets survive
    assert len(out) >= 9
