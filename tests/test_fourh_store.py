"""4H PAPER strategy: storage, duplicates, lifecycle, scan, reports."""
import sqlite3

import pandas as pd
import pytest

import config
import db
import fourh_jobs as jobs
import fourh_store as store
import fourh_strategy as strat
import signal_tracker as tracker
from fourh_helpers import NOW, SIGNAL_OPEN, trend_frame, with_pullback_and_trigger
from helpers import sample_signal

H4 = pd.Timedelta(hours=4)


def make_signal(symbol="BTCUSDT", market="CRYPTO", direction="LONG",
                opened=SIGNAL_OPEN):
    sign = 1 if direction == "LONG" else -1
    return {
        "strategy": "FOURH_V1", "market": market, "symbol": symbol,
        "direction": direction, "entry": 100.0,
        "stop_loss": 100.0 - sign * 3.0, "tp1": 100.0 + sign * 4.5,
        "tp2": 100.0 + sign * 9.0, "risk_distance": 3.0, "atr": 2.0,
        "estimated_cost_r": 0.1, "conditions": {"trigger": True},
        "signal_candle_open": opened.isoformat(),
        "signal_candle_close": (opened + H4).isoformat(),
    }


def candles(rows, first_open=SIGNAL_OPEN + H4):
    out = []
    for i, (high, low, close) in enumerate(rows):
        out.append({"open_time": first_open + i * H4,
                    "open": (high + low) / 2, "high": high, "low": low,
                    "close": close, "volume": 1.0})
    return pd.DataFrame(out)


def active(sid=None):
    rows = store.get_active()
    return rows[0] if sid is None else next(r for r in rows if r["id"] == sid)


def db_row(path, sid):
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    r = dict(con.execute("SELECT * FROM fourh_signals WHERE id=?",
                         (sid,)).fetchone())
    con.close()
    return r


# ------------------------------------------------------------------
# separation from the existing strategies
# ------------------------------------------------------------------

def test_4h_is_disabled_by_default():
    assert config.FOURH_ENABLED is False


def test_4h_uses_its_own_tables_and_never_touches_existing_ones(tmp_db):
    db.ensure_ready()
    store.register(make_signal(), now=NOW)
    con = sqlite3.connect(str(tmp_db))
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"fourh_signals", "fourh_scan_log"} <= tables
    assert con.execute("SELECT COUNT(*) FROM tracked_signals").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM signal_events").fetchone()[0] == 0
    con.close()


def test_4h_rows_never_appear_in_existing_dashboard_or_performance(tmp_db):
    db.ensure_ready()
    before = (tracker.get_dashboard(), tracker.get_performance())
    sid, _ = store.register(make_signal(), now=NOW)
    store.apply_candles(active(sid), candles([(110, 100.5, 109)]),
                        now=NOW + 3 * H4)
    assert store.get_performance("CRYPTO")["closed"] == 1
    assert (tracker.get_dashboard(), tracker.get_performance()) == before


def test_existing_records_survive_creating_the_4h_tables(tmp_db):
    db.ensure_ready()
    sig = sample_signal("BTCUSDT", "LONG", 100.0, 1.0,
                        "2026-12-08T10:00:00+00:00")
    tracker.register_signal_ex(
        sig, "CRYPTO", execution_price=100.0,
        entry_time="2026-12-08T10:00:01+00:00", entry_mode="MARKET")
    before = sqlite3.connect(str(tmp_db)).execute(
        "SELECT * FROM tracked_signals").fetchall()
    store.register(make_signal(), now=NOW)
    after = sqlite3.connect(str(tmp_db)).execute(
        "SELECT * FROM tracked_signals").fetchall()
    assert before == after and len(after) == 1


# ------------------------------------------------------------------
# duplicate prevention
# ------------------------------------------------------------------

def test_same_candle_same_signal_is_idempotent(tmp_db):
    a, created_a = store.register(make_signal(), now=NOW)
    b, created_b = store.register(make_signal(), now=NOW)
    assert (created_a, created_b) == (True, False) and a == b


def test_one_active_signal_per_symbol(tmp_db):
    store.register(make_signal(), now=NOW)
    with pytest.raises(store.Rejected) as exc:
        store.register(make_signal(opened=SIGNAL_OPEN + H4), now=NOW)
    assert exc.value.reason == "open_signal_exists"


def test_max_open_per_market(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "FOURH_MAX_OPEN_PER_MARKET", 2)
    store.register(make_signal("BTCUSDT"), now=NOW)
    store.register(make_signal("ETHUSDT"), now=NOW)
    with pytest.raises(store.Rejected) as exc:
        store.register(make_signal("SOLUSDT"), now=NOW)
    assert exc.value.reason == "max_open_reached"
    # another market is unaffected
    store.register(make_signal("EUR/USD", "FOREX"), now=NOW)


def close_with_stop(sid, when):
    store.apply_candles(active(sid), candles([(101, 96, 97)]), now=when)


def test_cooldown_after_close_and_opposite_lockout(tmp_db):
    sid, _ = store.register(make_signal(), now=NOW)
    close_with_stop(sid, NOW + 2 * H4)
    closed = db_row(tmp_db, sid)
    assert closed["status"] == "CLOSED" and closed["result"] == "STOP"
    exit_time = pd.Timestamp(closed["exit_time"])

    inside = exit_time + H4                     # one candle later
    with pytest.raises(store.Rejected) as same:
        store.register(make_signal(opened=SIGNAL_OPEN + 3 * H4), now=inside)
    assert same.value.reason == "cooldown"

    with pytest.raises(store.Rejected) as opp:
        store.register(
            make_signal(direction="SHORT", opened=SIGNAL_OPEN + 3 * H4),
            now=exit_time + 3 * H4)             # beyond 2 candles, inside 4
    assert opp.value.reason == "opposite_lockout"

    later = exit_time + 5 * H4
    store.register(make_signal(opened=SIGNAL_OPEN + 6 * H4), now=later)


# ------------------------------------------------------------------
# monitoring: closed candles, order, persistence
# ------------------------------------------------------------------

def test_unclosed_candle_is_ignored(tmp_db):
    sid, _ = store.register(make_signal(), now=NOW)
    forming = candles([(110, 100.5, 109)])            # opens 08:00
    events = store.apply_candles(active(sid), forming, now=NOW)   # 08:30
    assert events == [] and db_row(tmp_db, sid)["status"] == "ACTIVE"


def test_candles_are_applied_in_order_once(tmp_db):
    sid, _ = store.register(make_signal(), now=NOW)
    rows = candles([(102, 99, 101), (105, 101, 104), (110, 102, 109)])
    events = store.apply_candles(active(sid), rows, now=NOW + 5 * H4)
    assert [e["type"] for e in events] == ["TP1", "TP2"]
    row = db_row(tmp_db, sid)
    assert row["status"] == "CLOSED" and row["result"] == "TP2"
    assert row["gross_r"] == pytest.approx(2.25)
    assert row["net_r"] == pytest.approx(2.25 - row["cost_r"])
    assert row["tp1_hit"] == 1 and row["candles_held"] == 3
    # replaying the same candles changes nothing
    assert store.get_active() == []


def test_partial_progress_is_saved_between_runs(tmp_db):
    sid, _ = store.register(make_signal(), now=NOW)
    store.apply_candles(active(sid), candles([(105, 101, 104)]),
                        now=NOW + 2 * H4)
    row = db_row(tmp_db, sid)
    assert row["status"] == "ACTIVE" and row["tp1_hit"] == 1
    # next run sees both old and new candles, applies only the new one
    both = candles([(105, 101, 104), (103, 99.5, 100)])
    store.apply_candles(active(sid), both, now=NOW + 3 * H4 + H4)
    assert db_row(tmp_db, sid)["result"] == "TP1_BE"


def test_timeout_after_max_hold(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "FOURH_MAX_HOLD_CANDLES", 3)
    sid, _ = store.register(make_signal(), now=NOW)
    rows = candles([(102, 99, 101)] * 3)
    store.apply_candles(active(sid), rows, now=NOW + 6 * H4)
    assert db_row(tmp_db, sid)["result"] == "TIMEOUT"


# ------------------------------------------------------------------
# scan job
# ------------------------------------------------------------------

def fake_fetch(direction="LONG"):
    depth = 0.05 if direction == "LONG" else 0.03
    h4 = with_pullback_and_trigger(
        trend_frame(direction=direction), direction, depth, 0.012)
    d1 = trend_frame(n=300, hours=24,
                     end_open=pd.Timestamp("2026-12-08", tz="UTC"),
                     direction=direction, seed=5)

    def fetch(symbol, interval):
        return (h4 if interval == "4h" else d1).copy()
    return fetch


def test_scan_registers_signal_once_per_closed_candle(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "CRYPTO_SYMBOLS", ["BTCUSDT"])
    monkeypatch.setattr(jobs, "symbols_for", lambda m: ["BTCUSDT"])
    first = jobs.scan_sync("CRYPTO", fetch=fake_fetch(), now=NOW)
    assert len(first) == 1 and first[0]["symbol"] == "BTCUSDT"
    again = jobs.scan_sync("CRYPTO", fetch=fake_fetch(), now=NOW)
    assert again == []                                   # scan log
    forced = jobs.scan_sync("CRYPTO", fetch=fake_fetch(), now=NOW,
                            force=True)
    assert forced == []                                  # signal key
    assert len(store.get_active()) == 1


def test_scan_with_data_failure_is_retried_not_marked_done(tmp_db,
                                                          monkeypatch):
    monkeypatch.setattr(jobs, "symbols_for", lambda m: ["BTCUSDT"])

    def broken(symbol, interval):
        raise RuntimeError("network down")

    assert jobs.scan_sync("CRYPTO", fetch=broken, now=NOW) == []
    assert not store.already_scanned(
        "CRYPTO", strat.latest_closed_open(NOW))
    assert len(jobs.scan_sync("CRYPTO", fetch=fake_fetch(), now=NOW)) == 1


def test_scan_stale_candle_is_not_marked_done(tmp_db, monkeypatch):
    monkeypatch.setattr(jobs, "symbols_for", lambda m: ["BTCUSDT"])
    later = NOW + H4        # provider has not published the newest candle
    assert jobs.scan_sync("CRYPTO", fetch=fake_fetch(), now=later) == []
    assert not store.already_scanned(
        "CRYPTO", strat.latest_closed_open(later))


def test_forex_scan_is_skipped_on_weekends(tmp_db, monkeypatch):
    monkeypatch.setattr(jobs, "symbols_for", lambda m: ["EUR/USD"])
    saturday = pd.Timestamp("2026-12-12 08:30", tz="UTC")
    calls = []
    assert jobs.scan_sync(
        "FOREX", fetch=lambda s, i: calls.append(1), now=saturday) == []
    assert calls == []


def test_monitor_closes_active_signal(tmp_db):
    sid, _ = store.register(make_signal(), now=NOW)
    rows = candles([(101, 96, 97)])
    events = jobs.monitor_sync(
        fetch=lambda s, i: rows, now=NOW + 3 * H4)
    assert [e["type"] for e in events] == ["STOP"]
    assert db_row(tmp_db, sid)["result"] == "STOP"


# ------------------------------------------------------------------
# messages
# ------------------------------------------------------------------

def test_messages_are_paper_only_and_make_no_profit_claims():
    sig = make_signal()
    sig["id"] = 1
    text = jobs.format_signal(sig)
    assert "4H PAPER SIGNAL" in text and "Paper trading only" in text
    for word in ("guarantee", "profit is", "risk-free", "sure"):
        assert word not in text.lower()

    ev = {"type": "STOP", "price": 97.0,
          "signal": dict(sig, gross_r=-1.0, net_r=-1.1, ambiguous=1)}
    msg = jobs.format_event(ev)
    assert "Stop hit" in msg and "conservatively" in msg


# ------------------------------------------------------------------
# performance report (4H only)
# ------------------------------------------------------------------

def test_performance_separates_markets_and_costs(tmp_db):
    a, _ = store.register(make_signal("BTCUSDT"), now=NOW)
    b, _ = store.register(make_signal("ETHUSDT"), now=NOW)
    c, _ = store.register(make_signal("EUR/USD", "FOREX"), now=NOW)
    store.apply_candles(active(a), candles([(110, 100.5, 109)]),
                        now=NOW + 4 * H4)                       # TP2
    store.apply_candles(active(b), candles([(101, 96, 97)]),
                        now=NOW + 4 * H4)                       # STOP
    perf = store.get_performance()
    assert perf["CRYPTO"]["closed"] == 2 and perf["FOREX"]["closed"] == 0
    assert perf["FOREX"]["active"] == 1
    assert perf["CRYPTO"]["results"] == {"TP2": 1, "STOP": 1}
    assert perf["CRYPTO"]["gross_r"] == pytest.approx(2.25 - 1.0)
    assert perf["CRYPTO"]["net_r"] == pytest.approx(
        perf["CRYPTO"]["gross_r"] - perf["CRYPTO"]["cost_r"])
    assert perf["CRYPTO"]["win_rate"] is None            # n < 30
    assert perf["CRYPTO"]["sample_meaningful"] is False
    assert perf["ALL"]["published"] == 3
    text = jobs.format_performance(perf)
    assert "not meaningful" in text and "4H PAPER" in text


def test_win_rate_only_shown_with_enough_closed_trades(tmp_db,
                                                       monkeypatch):
    monkeypatch.setattr(config, "FOURH_COOLDOWN_CANDLES", 0)
    monkeypatch.setattr(config, "MIN_SAMPLE_SIZE", 3)
    for i in range(3):
        opened = SIGNAL_OPEN + i * 10 * H4
        sid, _ = store.register(make_signal(opened=opened),
                                now=opened + H4)
        store.apply_candles(
            active(sid),
            candles([(110, 100.5, 109)], first_open=opened + H4),
            now=opened + 3 * H4)
    stats = store.get_performance("CRYPTO")
    assert stats["sample_meaningful"] and stats["win_rate"] == 1.0
    low, high = stats["win_rate_ci"]
    assert 0 < low < 1 and high == pytest.approx(1.0)
    assert stats["profit_factor"] is None            # no losing trades


def test_max_drawdown_is_tracked(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "FOURH_COOLDOWN_CANDLES", 0)
    outcomes = [(101, 96, 97), (101, 96, 97), (110, 100.5, 109)]
    for i, row in enumerate(outcomes):
        opened = SIGNAL_OPEN + i * 10 * H4
        sid, _ = store.register(make_signal(opened=opened),
                                now=opened + H4)
        store.apply_candles(
            active(sid), candles([row], first_open=opened + H4),
            now=opened + 3 * H4)
    stats = store.get_performance("CRYPTO")
    # two stops in a row: drawdown is the sum of their net losses
    stops = [-1.0 - stats["cost_r"] / 3] * 2
    assert stats["max_drawdown_r"] == pytest.approx(-sum(stops))
    assert stats["max_drawdown_r"] > 2.0


# ------------------------------------------------------------------
# Forex 4H data adapter (no network)
# ------------------------------------------------------------------

def test_fetch_forex_requests_native_4h_and_parses_candles(monkeypatch):
    import forex_data as fd
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "test-key-not-real")
    seen = {}

    def fake_request(url, params=None, **kw):
        seen.update(params)
        return {"status": "ok", "values": [
            {"datetime": "2026-12-09 04:00:00", "open": "1.1000",
             "high": "1.1050", "low": "1.0980", "close": "1.1030"},
            {"datetime": "2026-12-09 00:00:00", "open": "1.0990",
             "high": "1.1010", "low": "1.0960", "close": "1.1000"},
        ]}

    monkeypatch.setattr(fd, "request_json", fake_request)
    df = jobs.fetch_forex("EUR/USD", "4h")
    assert seen["interval"] == "4h" and seen["timezone"] == "UTC"
    assert list(df.columns) == [
        "open_time", "open", "high", "low", "close", "volume"]
    assert df["open_time"].is_monotonic_increasing
    assert (df["volume"] == 0).all()
    daily = jobs.fetch_forex("EUR/USD", "1d")
    assert seen["interval"] == "1day" and len(daily) == 2


def test_fetch_forex_requires_api_key_and_known_symbol(monkeypatch):
    monkeypatch.delenv("TWELVE_DATA_API_KEY", raising=False)
    with pytest.raises(ValueError):
        jobs.fetch_forex("EUR/USD", "4h")
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "test-key-not-real")
    with pytest.raises(ValueError):
        jobs.fetch_forex("XXX/YYY", "4h")
