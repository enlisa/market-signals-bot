"""
15M-ONLY experimental strategy: analysis, levels, score, entry window,
duplicates, Telegram text, look-ahead and the LEGACY freeze guard.
"""
import hashlib
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import config
import db
import entry_rules_15m as rules
import signal_engine_15m as eng
import signal_tracker as st
import strategy_15m as strat
from helpers import make_1m, resample

ROOT = Path(__file__).resolve().parent.parent
LAST_OPEN = pd.Timestamp("2026-12-08T10:00:00+00:00")      # candle 10:00-10:15
CLOSE = LAST_OPEN + pd.Timedelta(minutes=15)
NOW = CLOSE + pd.Timedelta(minutes=1)                         # 10:16


@pytest.fixture(autouse=True)
def clean_engine(tmp_db):
    eng.reset_state()
    yield
    eng.reset_state()


def crafted(direction="LONG", n=300, close=100.0, atr=2.0, volume_ratio=1.6,
            rsi=None, momentum=2.0):
    """Indicator frame with full control over the last candle."""
    sign = 1 if direction == "LONG" else -1
    rsi = rsi if rsi is not None else (60.0 if sign == 1 else 40.0)
    times = pd.date_range(end=LAST_OPEN, periods=n, freq="15min")
    base = close - sign * np.arange(n)[::-1] * 0.2
    df = pd.DataFrame({
        "open_time": times, "open": base - sign * 0.3, "high": base + 1,
        "low": base - 1, "close": base, "volume": 100.0,
    })
    df["ema20"] = df["close"] - sign * 0.8
    df["ema50"] = df["close"] - sign * 3
    df["ema200"] = df["close"] - sign * 8
    df["rsi14"] = rsi
    df["rsi_momentum"] = sign * momentum
    df["atr14"] = atr
    df["volume_ratio"] = volume_ratio
    df["trend"] = "BULLISH" if direction == "LONG" else "BEARISH"
    return df


def with_crafted(monkeypatch, df):
    monkeypatch.setattr(strat, "prepare", lambda frame, now=None,
                        min_candles=None: df)


FIXED_END = pd.Timestamp("2026-12-08T09:59:00+00:00")   # aligned: no clock


def raw_frame(n=420, seed=3):
    return resample(make_1m(n * 15 + 40, seed=seed, end=FIXED_END), 15)


# ------------------------------------------------------------------
# 1. Only 15m candles are read
# ------------------------------------------------------------------

def test_analysis_modules_never_name_other_timeframes():
    pattern = re.compile(
        r"""["'](1m|3m|5m|30m|1h|2h|4h|1d|1min|5min|30min|1h)["']""")

    for name in ("strategy_15m.py", "signal_engine_15m.py",
                 "forex_data_15m.py", "entry_rules_15m.py"):
        text = (ROOT / name).read_text()
        assert not pattern.search(text), name


def test_crypto_scan_requests_only_15m(monkeypatch):
    import market_data

    seen = []

    def fake(symbol, interval="15m", limit=250):
        seen.append(interval)
        return raw_frame()

    monkeypatch.setattr(market_data, "get_market_data", fake)
    eng.scan_market_15m(now=NOW)
    assert seen and set(seen) == {"15m"}


def test_forex_scan_requests_only_15min(monkeypatch):
    import forex_data
    import forex_data_15m

    params_seen = []
    legacy_calls = []

    def fake_request(url, params=None, **kw):
        params_seen.append(params["interval"])
        frame = raw_frame()
        values = [{"datetime": t.strftime("%Y-%m-%d %H:%M:%S"),
                   "open": o, "high": h, "low": l, "close": c}
                  for t, o, h, l, c in zip(
                      frame["open_time"], frame["open"], frame["high"],
                      frame["low"], frame["close"])]
        return {"status": "ok", "values": values[::-1]}

    monkeypatch.setenv("TWELVE_DATA_API_KEY", "test-key")
    monkeypatch.setattr(forex_data_15m, "request_json", fake_request)
    monkeypatch.setattr(forex_data, "get_forex_data",
                        lambda *a, **k: legacy_calls.append(1))
    eng.scan_forex_market_15m(now=NOW)
    assert params_seen and set(params_seen) == {"15min"}
    assert not legacy_calls


# ------------------------------------------------------------------
# 2. SL / TP from ATR(15m)
# ------------------------------------------------------------------

@pytest.mark.parametrize("direction,sign", [("LONG", 1), ("SHORT", -1)])
def test_levels_use_15m_atr_and_2_3_4_r(monkeypatch, direction, sign):
    with_crafted(monkeypatch, crafted(direction, close=100.0, atr=2.0))
    signal, reason, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT",
                                          "CRYPTO", NOW)
    assert reason == "qualified"
    risk = 2.0 * config.ATR_MULTIPLIER
    assert signal["entry"] == pytest.approx(100.0)
    assert signal["risk_distance"] == pytest.approx(risk)
    assert signal["stop_loss"] == pytest.approx(100 - sign * risk)
    assert signal["tp1"] == pytest.approx(100 + sign * 2 * risk)
    assert signal["tp2"] == pytest.approx(100 + sign * 3 * risk)
    assert signal["tp3"] == pytest.approx(100 + sign * 4 * risk)
    assert signal["timeframe"] == "15m"
    assert signal["strategy"] == config.M15_STRATEGY_ID


def test_entry_is_the_close_of_the_confirmed_candle(monkeypatch):
    df = crafted("LONG", close=123.45)
    with_crafted(monkeypatch, df)
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    assert signal["entry"] == pytest.approx(float(df["close"].iloc[-1]))
    assert signal["candle_open"] == LAST_OPEN.isoformat()
    assert signal["candle_close"] == CLOSE.isoformat()
    assert pd.Timestamp(signal["valid_until"]) == CLOSE + pd.Timedelta(
        minutes=15)


# ------------------------------------------------------------------
# 3. Quality score
# ------------------------------------------------------------------

def test_weights_sum_to_100_and_threshold_is_not_the_legacy_one():
    assert sum(config.M15_SCORE_WEIGHTS.values()) == 100
    assert config.M15_MIN_SCORE != config.MIN_SCORE


def test_full_score_for_ideal_crypto_candle():
    result = strat.score_15m("LONG", crypto_ideal(), "CRYPTO")
    assert result["score"] == 100.0
    assert set(result["score_breakdown"]) == set(config.M15_SCORE_WEIGHTS)


def crypto_ideal():
    df = crafted("LONG", close=100.0, atr=0.4, volume_ratio=1.6, rsi=60,
                 momentum=2)
    df["ema20"] = df["close"] - 0.2          # extension 0.5 ATR
    return df


def test_forex_has_no_volume_and_is_rescaled_to_100():
    result = strat.score_15m("LONG", crypto_ideal(), "FOREX")
    assert "volume" not in result["score_breakdown"]
    assert result["max_points"] == 90.0 and result["normalised"] is True
    assert result["score"] == 100.0


def test_score_components_are_configurable(monkeypatch):
    weights = dict(config.M15_SCORE_WEIGHTS)
    weights["trend"] = 0
    weights["extension"] = 35
    monkeypatch.setattr(config, "M15_SCORE_WEIGHTS", weights)
    result = strat.score_15m("LONG", crypto_ideal(), "CRYPTO")
    assert result["score_breakdown"]["trend"] == 0
    assert result["score"] == 100.0


def test_wrong_side_scores_low():
    df = crafted("SHORT", close=100.0, atr=0.4)
    assert strat.score_15m("LONG", df, "CRYPTO")["score"] < 40


def test_score_below_threshold_gives_no_signal(monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))
    monkeypatch.setattr(config, "M15_MIN_SCORE", 100.1)
    signal, reason, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT",
                                          "CRYPTO", NOW)
    assert signal is None and reason == "score_below_threshold"


# ------------------------------------------------------------------
# 4. Duplicates
# ------------------------------------------------------------------

def test_one_signal_key_per_symbol_direction_and_candle(monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))
    a, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    b, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    c, _, _ = strat.analyze_15m(pd.DataFrame(), "ETHUSDT", "CRYPTO", NOW)
    assert a["signal_key"] == b["signal_key"] != c["signal_key"]
    assert a["signal_key"].startswith(config.M15_STRATEGY_ID)


def test_scanner_evaluates_a_candle_once(monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))
    calls = []

    def fetch(symbol):
        calls.append(symbol)
        return pd.DataFrame()

    first = eng._scan("CRYPTO", ["BTCUSDT"], fetch, NOW)
    second = eng._scan("CRYPTO", ["BTCUSDT"], fetch, NOW)
    assert len(first) == 1 and second == [] and calls == ["BTCUSDT"]


@pytest.mark.pending_model
def test_second_registration_of_same_candle_is_rejected(tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: NOW.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG"))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    quote = lambda s: {"bid": 99.9, "ask": 99.95, "spread": 0.05}
    first = publish_15m.register_m15_signal(signal, "CRYPTO", NOW, quote)
    second = publish_15m.register_m15_signal(signal, "CRYPTO", NOW, quote)
    assert first["status"] == "registered"
    assert second["status"] == "rejected"
    assert second["reason"] in (
        "already_decided", "duplicate_key", "open_signal_exists")


# ------------------------------------------------------------------
# 5. Minimum 2 minutes
# ------------------------------------------------------------------

def test_reaction_boundary():
    deadline = CLOSE + pd.Timedelta(minutes=15)             # 10:30
    assert rules.reaction_ok(deadline - pd.Timedelta(minutes=2),
                             deadline)[0] is True
    assert rules.reaction_ok(deadline - pd.Timedelta(seconds=119),
                             deadline)[0] is False


def test_late_scan_does_not_emit_a_signal(monkeypatch):
    with_crafted(monkeypatch, crafted("LONG"))
    late = CLOSE + pd.Timedelta(minutes=13, seconds=30)      # 1.5 min left
    out = eng._scan("CRYPTO", ["BTCUSDT"], lambda s: pd.DataFrame(), late)
    assert out == []
    assert eng.DECISIONS[-1]["reason"] == rules.REASON_NO_REACTION


@pytest.mark.pending_model
def test_publication_refused_below_two_minutes(tmp_db, monkeypatch):
    import publish_15m

    with_crafted(monkeypatch, crafted("LONG"))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    late = CLOSE + pd.Timedelta(minutes=14)                   # 1 min left
    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", late,
        lambda s: {"bid": 99.9, "ask": 99.95, "spread": 0.05})
    assert result == {"status": "rejected",
                      "reason": rules.REASON_NO_REACTION}


def test_first_fill_candle_opens_at_least_two_minutes_after_publication():
    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    cutoff = rules.activation_cutoff(published)
    first_open = cutoff + pd.Timedelta(minutes=1)
    assert first_open >= published + pd.Timedelta(minutes=2)


# ------------------------------------------------------------------
# 6. Entry passed / reached / expired / cancelled
# ------------------------------------------------------------------

def candles(rows, start="2026-12-08T10:19:00+00:00"):
    t0 = pd.Timestamp(start)
    return pd.DataFrame([
        {"open_time": t0 + pd.Timedelta(minutes=i), "open": o, "high": h,
         "low": l, "close": c} for i, (o, h, l, c) in enumerate(rows)])


PUB = pd.Timestamp("2026-12-08T10:16:00+00:00")
DEADLINE = pd.Timestamp("2026-12-08T10:30:00+00:00")


@pytest.mark.parametrize("direction,price,ok", [
    ("LONG", 99.9, True), ("LONG", 100.0, True), ("LONG", 100.1, False),
    ("SHORT", 100.1, True), ("SHORT", 100.0, True), ("SHORT", 99.9, False),
])
def test_price_passed_entry_before_publication(direction, price, ok):
    result, reason = rules.approach_ok(direction, 100.0, price)
    assert result is ok
    assert reason == (None if ok else rules.REASON_PRICE_PASSED)


def test_missing_current_price_is_refused():
    assert rules.approach_ok("LONG", 100.0, None) == (
        False, rules.REASON_NO_PRICE)


def test_entry_reached():
    data = candles([(99.0, 99.5, 98.8, 99.2), (99.2, 100.2, 99.1, 100.0)])
    state, reason, when = rules.evaluate_entry(
        "LONG", 100.0, 97.0, data, PUB, DEADLINE,
        pd.Timestamp("2026-12-08T10:25:00+00:00"))
    assert state == rules.ENTERED and reason is None
    assert when == "2026-12-08T10:20:00+00:00"


def test_candle_inside_reaction_window_cannot_fill():
    early = candles([(99.0, 101.0, 98.9, 100.5)],
                    start="2026-12-08T10:17:00+00:00")    # opens +1 min
    state, _, _ = rules.evaluate_entry(
        "LONG", 100.0, 97.0, early, PUB, DEADLINE,
        pd.Timestamp("2026-12-08T10:25:00+00:00"))
    assert state == rules.PENDING


def test_entry_expires_at_the_deadline():
    data = candles([(99.0, 99.5, 98.8, 99.2)] * 3)
    state, reason, _ = rules.evaluate_entry(
        "LONG", 100.0, 97.0, data, PUB, DEADLINE,
        pd.Timestamp("2026-12-08T10:30:00+00:00"))
    assert (state, reason) == (rules.EXPIRED, rules.REASON_NOT_REACHED)


def test_entry_pending_before_the_deadline():
    data = candles([(99.0, 99.5, 98.8, 99.2)])
    state, _, _ = rules.evaluate_entry(
        "LONG", 100.0, 97.0, data, PUB, DEADLINE,
        pd.Timestamp("2026-12-08T10:22:00+00:00"))
    assert state == rules.PENDING


def test_stop_before_entry_cancels():
    data = candles([(99.0, 99.5, 96.5, 97.0)])
    state, reason, _ = rules.evaluate_entry(
        "LONG", 100.0, 97.0, data, PUB, DEADLINE,
        pd.Timestamp("2026-12-08T10:25:00+00:00"))
    assert (state, reason) == (rules.CANCELLED, rules.REASON_STOP_FIRST)


def test_entry_and_stop_in_one_candle_is_cancelled():
    data = candles([(99.0, 100.5, 96.5, 99.0)])
    state, reason, _ = rules.evaluate_entry(
        "LONG", 100.0, 97.0, data, PUB, DEADLINE,
        pd.Timestamp("2026-12-08T10:25:00+00:00"))
    assert (state, reason) == (rules.CANCELLED, rules.REASON_AMBIGUOUS)


def test_short_is_mirrored():
    data = candles([(101.0, 101.2, 100.5, 100.8),
                    (100.8, 101.0, 99.9, 100.0)])
    state, _, when = rules.evaluate_entry(
        "SHORT", 100.0, 103.0, data, PUB, DEADLINE,
        pd.Timestamp("2026-12-08T10:25:00+00:00"))
    assert state == rules.ENTERED and when.endswith("10:20:00+00:00")


@pytest.mark.pending_model
def test_publication_cancelled_when_price_already_passed_entry(
        tmp_db, monkeypatch):
    import publish_15m

    with_crafted(monkeypatch, crafted("LONG", close=100.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", NOW,
        lambda s: {"bid": 100.4, "ask": 100.5, "spread": 0.1})
    assert result == {"status": "rejected",
                      "reason": rules.REASON_PRICE_PASSED}
    assert eng.DECISIONS[-1]["reason"] == rules.REASON_PRICE_PASSED
    assert st.can_register(signal, "CRYPTO")[0]       # nothing was stored


@pytest.mark.pending_model
def test_tracker_lifecycle_matches_the_pure_rules(tmp_db, monkeypatch):
    """Real tracker: fixed entry, 2-minute activation cutoff, deadline."""
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    monkeypatch.setattr(st, "utc_now", lambda: published.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    quote = lambda s: {"bid": 99.8, "ask": 99.9, "spread": 0.1}
    result = publish_15m.register_m15_signal(signal, "CRYPTO", published,
                                             quote)
    assert result["status"] == "registered"
    sid = result["signal_id"]

    row = db_row(sid)
    assert row["status"] == "PENDING_ENTRY"
    assert row["entry"] == pytest.approx(100.0)          # fixed, not refreshed
    assert row["stop_loss"] == pytest.approx(97.0)
    assert pd.Timestamp(row["expires_at"]) == DEADLINE   # candle close + 15
    assert pd.Timestamp(row["last_candle_time"]) == pd.Timestamp(
        "2026-12-08T10:18:00+00:00")                     # cutoff

    # A candle that opens inside the reaction window is never used.
    assert st.update_signal(sid, high=101.0, low=99.0,
                            candle_time="2026-12-08T10:17:00+00:00",
                            open_price=99.5) == []
    assert db_row(sid)["status"] == "PENDING_ENTRY"

    events = st.update_signal(sid, high=100.3, low=99.0,
                              candle_time="2026-12-08T10:19:00+00:00",
                              open_price=99.5)
    assert [e["type"] for e in events] == ["ENTRY_REACHED"]
    assert db_row(sid)["status"] == "ACTIVE"
    assert db_row(sid)["entry"] == pytest.approx(100.0)


@pytest.mark.pending_model
def test_tracker_expires_at_the_15m_deadline_and_records_reason(
        tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: NOW.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG", close=100.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", NOW,
        lambda s: {"bid": 99.7, "ask": 99.8, "spread": 0.1})
    sid = result["signal_id"]
    event = st.expire_overdue(
        sid, now=DEADLINE.to_pydatetime() + pd.Timedelta(minutes=50))
    assert event is not None and event["type"] == "EXPIRED"
    assert db_row(sid)["status"] == "EXPIRED"


def db_row(sid):
    con = db.connect()
    try:
        return dict(con.execute(
            "SELECT * FROM tracked_signals WHERE id=?", (sid,)).fetchone())
    finally:
        con.close()


# ------------------------------------------------------------------
# 7. Look-ahead bias
# ------------------------------------------------------------------

def test_unfinished_candle_is_ignored():
    frame = raw_frame()
    last_open = frame["open_time"].iloc[-1]
    now = last_open + pd.Timedelta(minutes=15)              # last candle closed
    base = strat.analyze_15m(frame, "BTCUSDT", "CRYPTO", now)

    spike = pd.DataFrame([{
        "open_time": now, "open": 1.0, "high": 1e6, "low": 0.5,
        "close": 1e6, "volume": 1e9}])
    extended = pd.concat([frame, spike], ignore_index=True)
    again = strat.analyze_15m(extended, "BTCUSDT", "CRYPTO", now)
    assert base[1] == again[1] and base[2] == again[2]

    if base[0] is not None:
        assert base[0]["entry"] == again[0]["entry"]


def test_decision_at_t_does_not_change_when_future_candles_exist():
    frame = raw_frame(n=520)
    cut = len(frame) - 30
    now = frame["open_time"].iloc[cut - 1] + pd.Timedelta(minutes=15)
    truncated = frame.iloc[:cut]
    full = strat.analyze_15m(frame, "BTCUSDT", "CRYPTO", now)
    part = strat.analyze_15m(truncated, "BTCUSDT", "CRYPTO", now)
    assert full[1] == part[1]
    assert full[2] == part[2]

    if full[0] is not None:
        for key in ("entry", "stop_loss", "tp1", "tp3", "quality_score",
                    "signal_key"):
            assert full[0][key] == part[0][key]


def test_indicators_use_closed_candles_only():
    frame = raw_frame()
    now = frame["open_time"].iloc[-1] + pd.Timedelta(minutes=14)
    closed = strat.closed_candles(frame, now)
    assert closed["open_time"].iloc[-1] < frame["open_time"].iloc[-1]
    assert (closed["open_time"] + strat.CANDLE <= now).all()


def test_insufficient_history_is_not_a_signal():
    frame = raw_frame(n=420).iloc[:100]
    now = frame["open_time"].iloc[-1] + pd.Timedelta(minutes=15)
    signal, reason, _ = strat.analyze_15m(frame, "EURUSD", "FOREX", now)
    assert signal is None and reason == "INSUFFICIENT_DATA"
    out = eng._scan("FOREX", ["EURUSD"], lambda s: frame, now)
    assert out == [] and eng.DECISIONS[-1]["reason"] == "INSUFFICIENT_DATA"


def test_stale_feed_is_not_evaluated():
    frame = raw_frame()
    now = frame["open_time"].iloc[-1] + pd.Timedelta(minutes=40)
    out = eng._scan("CRYPTO", ["BTCUSDT"], lambda s: frame, now)
    assert out == [] and eng.DECISIONS[-1]["reason"] == "data_not_updated"


# ------------------------------------------------------------------
# 8. Telegram text and mode switch
# ------------------------------------------------------------------

def test_telegram_message_states_15m_and_fixed_levels(monkeypatch):
    from notifications_15m import format_m15_signal

    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    signal["time"] = NOW.isoformat()
    text = format_m15_signal(signal, "CRYPTO")

    for needle in ("15M", "BTCUSDT", "Entry", "Stop Loss", "TP1", "TP2",
                   "TP3", "Created", "Valid until", "FIXED",
                   "2026-12-08 10:30:00 UTC", "PAPER ONLY", "PENDING"):
        assert needle in text, needle


def test_default_mode_is_legacy_and_scanners_are_the_legacy_ones(monkeypatch):
    import main
    from signal_engine import scan_market
    from forex_signal_engine import scan_forex_market

    assert config.STRATEGY_MODE == "LEGACY"
    assert main.crypto_scanner() is scan_market
    assert main.forex_scanner() is scan_forex_market

    monkeypatch.setattr(config, "STRATEGY_MODE", "M15_ONLY")
    assert main.crypto_scanner() is eng.scan_market_15m
    assert main.forex_scanner() is eng.scan_forex_market_15m


def test_legacy_signal_message_is_unchanged(monkeypatch):
    import main
    from notifications import format_signal_message
    from helpers import sample_signal

    signal = sample_signal()
    signal.update({"entry_mode": "MARKET", "spread": 0.1})
    assert main.format_signal(signal, "CRYPTO") == format_signal_message(
        signal, "CRYPTO")


@pytest.mark.pending_model
def test_m15_signal_is_stored_with_strategy_identity(tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: NOW.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG"))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", NOW,
        lambda s: {"bid": 99.8, "ask": 99.9, "spread": 0.1})
    row = db_row(result["signal_id"])
    assert row["signal_key"].startswith(config.M15_STRATEGY_ID)
    assert config.M15_STRATEGY_ID in row["score_breakdown"]
    assert '"timeframe": "15m"' in row["score_breakdown"]
    assert row["entry_mode"] == "LIMIT"


def test_entry_model_immediate_blocks_m15_publication(monkeypatch):
    import publish_15m

    monkeypatch.setattr(config, "ENTRY_MODEL", "IMMEDIATE")
    with_crafted(monkeypatch, crafted("LONG"))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    result = publish_15m.register_m15_signal(signal, "CRYPTO", NOW)
    assert result["reason"] == "entry_model_not_pending"


# ------------------------------------------------------------------
# 9. LEGACY freeze guard
# ------------------------------------------------------------------

LEGACY_SHA256 = {
    "signal_engine.py":
        "42ea2c3a1624a1743fa6687344030a49e7be2d66ef5ddbadc53e193f33c5bfe9",
    "forex_signal_engine.py":
        "02c27e1692a7ea2243a85da5e9d3488f54d4cb30ec8c28ba4ddc10c6c76914db",
    "indicators.py":
        "808196942f89422f917bba82a5fe792631dc3333ee5e43a3efbf42c1d2b35460",
    "entry_quality.py":
        "e7b54e479198655d91f8454cf671577a13322744ad16efbe28c829a17a227242",
    "notifications.py":
        "e0df7f1d518ff860bcf8e4cb06c513e5a5e294d7bb2f3a313f9eb3612ff94917",
    "forex_data.py":
        "d35b08ef64650a0e36d955c4a194dc4c4e82085d776ff27494eac6274bf005bc",
    "market_data.py":
        "ee13a482d1dd804afabe5d56bfa409218407e1bfc553a3cb851104d7bb55d563",
}


@pytest.mark.parametrize("name", sorted(LEGACY_SHA256))
def test_legacy_strategy_files_are_byte_identical_to_04992ff(name):
    digest = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
    assert digest == LEGACY_SHA256[name], name


def test_legacy_strategy_constants_are_unchanged():
    assert config.MIN_SCORE == 80
    assert config.ATR_MULTIPLIER == 1.5
    assert config.TP_MULTIPLES == (2.0, 3.0, 4.0)
    assert config.EMA_PERIODS == [20, 50, 200]
    assert config.RSI_PERIOD == 14 and config.ATR_PERIOD == 14


# ------------------------------------------------------------------
# 10. Real indicator pipeline (synthetic candles, not market data)
# ------------------------------------------------------------------

def test_real_indicators_end_to_end_signal_uses_15m_atr():
    frame = resample(make_1m(420 * 15 + 40, seed=0, drift=0.0, vol=0.0006,
                             end=FIXED_END), 15)
    part = frame.iloc[:len(frame) - 6]
    now = part["open_time"].iloc[-1] + pd.Timedelta(minutes=15)
    signal, reason, _ = strat.analyze_15m(part, "BTCUSDT", "CRYPTO", now)
    assert reason == "qualified" and signal["direction"] == "LONG"
    assert signal["entry"] == pytest.approx(
        float(part["close"].iloc[-1]), abs=1e-6)
    assert signal["risk_distance"] == pytest.approx(
        signal["atr"] * config.ATR_MULTIPLIER, rel=1e-6)
    assert signal["tp3"] == pytest.approx(
        signal["entry"] + 4 * signal["risk_distance"], rel=1e-6)
    assert signal["quality_score"] >= config.M15_MIN_SCORE


# ------------------------------------------------------------------
# 10. Direction gate and threshold boundaries (review before commit)
# ------------------------------------------------------------------

@pytest.mark.parametrize("direction,rsi,expected", [
    ("LONG", 50.0, None), ("LONG", 50.01, "LONG"), ("LONG", 69.99, "LONG"),
    ("LONG", 70.0, None), ("LONG", 49.0, None), ("LONG", 75.0, None),
    ("SHORT", 50.0, None), ("SHORT", 49.99, "SHORT"),
    ("SHORT", 30.01, "SHORT"), ("SHORT", 30.0, None),
    ("SHORT", 51.0, None), ("SHORT", 25.0, None),
])
def test_rsi_gate_boundaries(monkeypatch, direction, rsi, expected):
    df = crafted(direction, rsi=rsi)
    assert strat.decide_direction(df.iloc[-1]) == expected


def test_direction_gate_needs_trend_and_ema20_side():
    long_df = crafted("LONG")
    row = long_df.iloc[-1].copy()
    assert strat.decide_direction(row) == "LONG"

    wrong_trend = row.copy()
    wrong_trend["trend"] = "NEUTRAL"
    assert strat.decide_direction(wrong_trend) is None

    opposite_trend = row.copy()
    opposite_trend["trend"] = "BEARISH"
    assert strat.decide_direction(opposite_trend) is None

    below_ema = row.copy()
    below_ema["ema20"] = float(row["close"]) + 0.1
    assert strat.decide_direction(below_ema) is None

    short_row = crafted("SHORT").iloc[-1].copy()
    assert strat.decide_direction(short_row) == "SHORT"
    short_row["ema20"] = float(short_row["close"]) - 0.1
    assert strat.decide_direction(short_row) is None


def test_threshold_is_inclusive_and_configured_at_70(monkeypatch):
    assert config.M15_MIN_SCORE == 70.0
    with_crafted(monkeypatch, crafted("LONG", volume_ratio=1.1,
                                      atr=0.05, momentum=-1.0))
    frame = pd.DataFrame()
    quality = strat.score_15m("LONG", crafted(
        "LONG", volume_ratio=1.1, atr=0.05, momentum=-1.0))
    score = quality["score"]
    assert 40 < score < 100

    monkeypatch.setattr(config, "M15_MIN_SCORE", score)
    signal, reason, _ = strat.analyze_15m(frame, "BTCUSDT", "CRYPTO", NOW)
    assert signal is not None and reason == "qualified"       # score == min

    monkeypatch.setattr(config, "M15_MIN_SCORE", score + 0.01)
    signal, reason, _ = strat.analyze_15m(frame, "BTCUSDT", "CRYPTO", NOW)
    assert signal is None and reason == "score_below_threshold"


def test_gate_already_guarantees_trend_and_position_points():
    """Documented property used in the report: every candle that passes the
    direction gate already has trend (25) and ema_position (10) points, so
    the effective extra requirement of the 70 threshold is 35 of the other
    65 points (Crypto) or 28 of 55 (Forex, rescaled)."""
    for direction in ("LONG", "SHORT"):
        df = crafted(direction)
        assert strat.decide_direction(df.iloc[-1]) == direction
        breakdown = strat.score_15m(direction, df)["score_breakdown"]
        assert breakdown["trend"] == config.M15_SCORE_WEIGHTS["trend"]
        assert breakdown["ema_position"] == \
            config.M15_SCORE_WEIGHTS["ema_position"]
