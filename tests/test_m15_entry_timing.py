"""
15M-ONLY: monitor cadence and entry timing, verified with the REAL tracker
and the REAL monitor path (main.process_signal_candles).

What the code guarantees (and what these tests prove):
  * a signal is published only if at least M15_MIN_REACTION_MINUTES remain
    before its fixed deadline (measured at registration time);
  * no 1m candle that opened before publication + minimum reaction time can
    fill the entry (so a fill is never earlier than that);
  * the deadline is candle close + validity and is never extended.

What the code can NOT guarantee: the time the person actually has to react.
Telegram delivery delay and the person's own latency are outside the code;
the reaction time is measured at registration, not at delivery.
"""
import pandas as pd
import pytest

import config
import db
import entry_rules_15m as rules
import signal_engine_15m as eng
import signal_tracker as st
import strategy_15m as strat
from test_m15_strategy import NOW, crafted, db_row, with_crafted

DEADLINE = pd.Timestamp("2026-12-08T10:30:00+00:00")   # close 10:15 + 15
M = pd.Timedelta(minutes=1)


@pytest.fixture(autouse=True)
def clean_engine(tmp_db):
    eng.reset_state()
    yield
    eng.reset_state()


# ------------------------------------------------------------------
# 1. Monitor cadence
# ------------------------------------------------------------------

@pytest.fixture
def bot(tmp_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeTokenValue")
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "td-key-123456")
    import main
    monkeypatch.setattr(main, "TELEGRAM_TOKEN", "123456789:AAFakeTokenValue")
    monkeypatch.setattr(main, "TWELVE_DATA_API_KEY", "td-key-123456")
    monkeypatch.setattr(main, "prepare_database", lambda: None)
    return main


def jobs():
    from telegram.ext import Application

    return {j["name"]: (j["interval"], j["first"])
            for j in Application.last.job_queue.jobs}


def test_m15_mode_monitors_forex_every_60_seconds(bot, monkeypatch):
    monkeypatch.setattr(config, "STRATEGY_MODE", "M15_ONLY")
    bot.main()

    assert jobs() == {
        "crypto_scan": (60, 10), "forex_scan": (60, 20),
        "crypto_monitor": (60, 30), "forex_monitor": (60, 45),
        "m15_outbox": (30, 5)}


def test_legacy_mode_forex_monitor_stays_at_900_seconds(bot, monkeypatch):
    monkeypatch.setattr(config, "STRATEGY_MODE", "LEGACY")
    bot.main()

    assert bot.FOREX_MONITOR_INTERVAL == 900
    assert jobs() == {
        "crypto_scan": (300, 10), "forex_scan": (900, 20),
        "crypto_monitor": (60, 30), "forex_monitor": (900, 450)}


def test_default_mode_is_legacy_for_the_monitor(bot):
    assert config.STRATEGY_MODE == "LEGACY"
    assert bot.forex_monitor_interval() == 900


# ------------------------------------------------------------------
# helpers
# ------------------------------------------------------------------

def publish(monkeypatch, published, direction="LONG", market="CRYPTO",
            price=None, quote_ok=True):
    """Analyse (crafted 15m frame, entry 100) and register for real."""
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "FOREX", 0)
    monkeypatch.setattr(st, "utc_now", lambda: published.to_pydatetime())
    with_crafted(monkeypatch, crafted(direction, close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", market, NOW)
    assert signal is not None and signal["entry"] == pytest.approx(100.0)

    if price is None:
        price = 99.8 if direction == "LONG" else 100.2

    quote = lambda s: {"bid": price, "ask": price, "spread": 0.0}

    return publish_15m.register_m15_signal(
        signal, market, published, quote), signal


def minute_frame(rows, start):
    t0 = pd.Timestamp(start)

    return pd.DataFrame([
        {"open_time": t0 + i * M, "open": o, "high": h, "low": l,
         "close": c} for i, (o, h, l, c) in enumerate(rows)])


def monitor(sid, frame):
    """The real monitor path: stored signal row + 1m candles."""
    import main

    return main.process_signal_candles(db_row(sid), frame)


QUIET = (99.0, 99.5, 98.8, 99.2)           # never reaches entry 100


# ------------------------------------------------------------------
# 2. Minimum 2 minutes before the entry can be activated
# ------------------------------------------------------------------

@pytest.mark.pending_model
@pytest.mark.parametrize("second", [0, 1, 30, 59])
def test_no_fill_earlier_than_two_minutes_after_publication(
        tmp_db, monkeypatch, second):
    published = pd.Timestamp("2026-12-08T10:16:00+00:00") \
        + pd.Timedelta(seconds=second)
    result, _ = publish(monkeypatch, published)
    sid = result["signal_id"]

    # Every candle touches the entry; the first usable one decides.
    touching = (99.5, 101.0, 99.0, 100.5)
    frame = minute_frame([touching] * 8, "2026-12-08T10:14:00+00:00")
    events = monitor(sid, frame)

    entry_events = [e for e in events if e["type"] == "ENTRY_REACHED"]
    assert len(entry_events) == 1
    filled_at = pd.Timestamp(entry_events[0]["event_time"])
    assert filled_at >= published + pd.Timedelta(minutes=2)
    # event_time is the OPEN of the fill candle (a lower bound; the touch
    # itself may be up to 1 minute later). Effective wait: 2:00 to 3:00.
    assert filled_at <= published + pd.Timedelta(minutes=3)


@pytest.mark.pending_model
def test_candles_before_and_inside_the_reaction_window_never_fill(
        tmp_db, monkeypatch):
    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    sid = publish(monkeypatch, published)[0]["signal_id"]

    touching = (99.5, 101.0, 99.0, 100.5)
    # 10:10..10:18 all touch the entry but open at or before the cutoff.
    frame = minute_frame([touching] * 9, "2026-12-08T10:10:00+00:00")
    assert monitor(sid, frame) == []
    assert db_row(sid)["status"] == "PENDING_ENTRY"


# ------------------------------------------------------------------
# 3. Entry is never filled with a historical price
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_historical_candle_touching_entry_does_not_fill(tmp_db, monkeypatch):
    """A 1m history full of prices at/above entry, all BEFORE publication."""
    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    sid = publish(monkeypatch, published)[0]["signal_id"]

    history = [(100.0, 101.5, 99.9, 101.0)] * 20          # 09:56..10:15
    after = [QUIET] * 5                                     # 10:16..10:20
    frame = minute_frame(history + after, "2026-12-08T09:56:00+00:00")

    assert monitor(sid, frame) == []
    assert db_row(sid)["status"] == "PENDING_ENTRY"
    assert db_row(sid)["entry"] == pytest.approx(100.0)


@pytest.mark.pending_model
def test_fill_uses_the_fixed_entry_not_the_fill_candle_price(
        tmp_db, monkeypatch):
    sid = publish(monkeypatch,
                  pd.Timestamp("2026-12-08T10:16:30+00:00"))[0]["signal_id"]
    frame = minute_frame([QUIET] * 3 + [(99.5, 103.0, 99.0, 102.0)],
                         "2026-12-08T10:17:00+00:00")        # 10:20 touches
    events = monitor(sid, frame)

    assert [e["type"] for e in events][:1] == ["ENTRY_REACHED"]
    assert db_row(sid)["entry"] == pytest.approx(100.0)


# ------------------------------------------------------------------
# 4. Cancellation when the price conditions no longer hold
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_stop_reached_before_entry_ends_the_signal_without_a_position(
        tmp_db, monkeypatch):
    sid = publish(monkeypatch,
                  pd.Timestamp("2026-12-08T10:16:30+00:00"))[0]["signal_id"]
    # stop is 97.0; candle 10:20 trades down to 96.5 without touching 100
    frame = minute_frame([QUIET, QUIET, QUIET, (98.0, 98.5, 96.5, 97.0)],
                         "2026-12-08T10:17:00+00:00")
    events = monitor(sid, frame)

    assert [e["type"] for e in events] == ["EXPIRED"]
    assert events[0]["signal"]["expiry_reason"] == \
        "stop_level_reached_before_entry"
    assert db_row(sid)["status"] == "EXPIRED"
    assert db_row(sid)["entry_time"] is None or \
        db_row(sid)["result"] == "EXPIRED"


@pytest.mark.pending_model
def test_entry_and_stop_in_one_candle_is_not_counted(tmp_db, monkeypatch):
    sid = publish(monkeypatch,
                  pd.Timestamp("2026-12-08T10:16:30+00:00"))[0]["signal_id"]
    wide = (98.0, 101.0, 96.0, 97.5)       # opens below entry, touches both
    frame = minute_frame([QUIET, QUIET, QUIET, wide],
                         "2026-12-08T10:17:00+00:00")
    events = monitor(sid, frame)

    assert [e["type"] for e in events] == ["AMBIGUOUS"]
    assert db_row(sid)["result"] == "AMBIGUOUS"


@pytest.mark.pending_model
@pytest.mark.parametrize("direction,price", [
    ("LONG", 100.2), ("SHORT", 99.8)])
def test_publication_cancelled_when_price_already_passed_entry(
        tmp_db, monkeypatch, direction, price):
    import publish_15m

    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: published.to_pydatetime())
    with_crafted(monkeypatch, crafted(direction, close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)
    quote = lambda s: {"bid": price, "ask": price, "spread": 0.0}

    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", published, quote)

    assert result == {"status": "rejected",
                      "reason": rules.REASON_PRICE_PASSED}
    assert eng.DECISIONS[-1]["reason"] == rules.REASON_PRICE_PASSED
    assert st.can_register(signal, "CRYPTO")[0]           # nothing stored


@pytest.mark.pending_model
def test_publication_cancelled_without_a_current_price(tmp_db, monkeypatch):
    import publish_15m

    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "BTCUSDT", "CRYPTO", NOW)

    def broken(symbol):
        raise RuntimeError("no network")

    result = publish_15m.register_m15_signal(
        signal, "CRYPTO", published, broken)

    assert result == {"status": "rejected", "reason": rules.REASON_NO_PRICE}


@pytest.mark.pending_model
def test_stale_forex_price_is_refused(tmp_db, monkeypatch):
    import publish_15m

    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "FOREX", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "EUR/USD", "FOREX", NOW)

    result = publish_15m.register_m15_signal(
        signal, "FOREX", published,
        get_forex_price=lambda s: (99.8, 600.0))

    assert result == {"status": "rejected", "reason": rules.REASON_NO_PRICE}


# ------------------------------------------------------------------
# 5. Expiry exactly at the deadline
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_registered_deadline_is_candle_close_plus_15_even_if_late(
        tmp_db, monkeypatch):
    # Published 2 minutes before the deadline (the latest allowed moment).
    published = DEADLINE - pd.Timedelta(minutes=2)
    result, _ = publish(monkeypatch, published)

    assert result["status"] == "registered"
    assert pd.Timestamp(db_row(result["signal_id"])["expires_at"]) == DEADLINE


@pytest.mark.pending_model
def test_publication_at_exactly_two_minutes_left_ok_one_second_less_refused(
        tmp_db, monkeypatch):
    ok_time = DEADLINE - pd.Timedelta(minutes=2)
    assert publish(monkeypatch, ok_time)[0]["status"] == "registered"

    import publish_15m

    eng.reset_state()
    late = DEADLINE - pd.Timedelta(minutes=2) + pd.Timedelta(seconds=1)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal, _, _ = strat.analyze_15m(pd.DataFrame(), "ETHUSDT", "CRYPTO", NOW)
    refused = publish_15m.register_m15_signal(
        signal, "CRYPTO", late,
        lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0})
    assert refused == {"status": "rejected",
                       "reason": rules.REASON_NO_REACTION}


@pytest.mark.pending_model
def test_last_candle_before_the_deadline_can_fill(tmp_db, monkeypatch):
    sid = publish(monkeypatch,
                  pd.Timestamp("2026-12-08T10:16:30+00:00"))[0]["signal_id"]
    # 10:29 candle ends exactly at the deadline 10:30 -> still allowed.
    frame = minute_frame([(99.5, 100.5, 99.0, 100.2)],
                         "2026-12-08T10:29:00+00:00")
    events = monitor(sid, frame)
    assert [e["type"] for e in events][:1] == ["ENTRY_REACHED"]


@pytest.mark.pending_model
def test_candle_ending_after_the_deadline_never_fills(tmp_db, monkeypatch):
    sid = publish(monkeypatch,
                  pd.Timestamp("2026-12-08T10:16:30+00:00"))[0]["signal_id"]
    # 10:30 candle ends 10:31 > deadline: expires instead of filling.
    frame = minute_frame([(99.5, 105.0, 99.0, 104.0)],
                         "2026-12-08T10:30:00+00:00")
    events = monitor(sid, frame)

    assert [e["type"] for e in events] == ["EXPIRED"]
    assert events[0]["signal"]["expiry_reason"] == "entry_not_reached"
    assert db_row(sid)["status"] == "EXPIRED"
    assert pd.Timestamp(db_row(sid)["exit_time"]) == DEADLINE


@pytest.mark.pending_model
def test_expiry_by_clock_happens_exactly_at_the_deadline(
        tmp_db, monkeypatch):
    sid = publish(monkeypatch,
                  pd.Timestamp("2026-12-08T10:16:30+00:00"))[0]["signal_id"]
    # All candles up to 10:29 were evaluated without a fill.
    frame = minute_frame([QUIET] * 12, "2026-12-08T10:18:00+00:00")
    assert monitor(sid, frame) == []                       # through 10:29
    assert db_row(sid)["last_candle_time"].startswith("2026-12-08T10:29")

    one_second_before = (DEADLINE - pd.Timedelta(seconds=1)).to_pydatetime()
    assert st.expire_overdue(sid, now=one_second_before) is None
    assert db_row(sid)["status"] == "PENDING_ENTRY"

    event = st.expire_overdue(sid, now=DEADLINE.to_pydatetime())
    assert event is not None and event["type"] == "EXPIRED"
    assert event["signal"]["expiry_reason"] == "entry_not_reached"
    assert pd.Timestamp(db_row(sid)["exit_time"]) == DEADLINE


@pytest.mark.pending_model
def test_expiry_waits_for_data_only_within_the_grace_period(
        tmp_db, monkeypatch):
    """Documented limit: with incomplete data the STATUS change can lag, but
    a fill can never happen after the deadline (previous test)."""
    sid = publish(monkeypatch,
                  pd.Timestamp("2026-12-08T10:16:30+00:00"))[0]["signal_id"]
    # No candle after the cutoff was ever evaluated.
    assert st.expire_overdue(sid, now=DEADLINE.to_pydatetime()) is None

    grace = pd.Timedelta(minutes=config.EXPIRY_DATA_GRACE_MINUTES["CRYPTO"])
    event = st.expire_overdue(
        sid, now=(DEADLINE + grace).to_pydatetime())
    assert event["signal"]["expiry_reason"] == "expired_without_complete_data"


# ------------------------------------------------------------------
# 6. Duplicates survive a restart (the database, not memory, guards them)
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_restart_cannot_register_the_same_candle_twice(tmp_db, monkeypatch):
    published = pd.Timestamp("2026-12-08T10:16:30+00:00")
    first, signal = publish(monkeypatch, published)
    assert first["status"] == "registered"

    eng.reset_state()                       # simulates a process restart
    import publish_15m

    again = publish_15m.register_m15_signal(
        dict(signal), "CRYPTO", published,
        lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0})

    assert again["status"] == "rejected"
    con = db.connect()
    try:
        count = con.execute(
            "SELECT COUNT(*) FROM tracked_signals").fetchone()[0]
    finally:
        con.close()
    assert count == 1


@pytest.mark.pending_model
def test_cancelled_candle_is_not_published_after_a_restart(
        tmp_db, monkeypatch):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    first_scan = pd.Timestamp("2026-12-08T10:16:10+00:00")

    # Scan 1: signal qualifies, but the price has already passed the entry.
    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), first_scan)
    assert signal is not None
    too_high = lambda s: {"bid": 100.5, "ask": 100.5, "spread": 0.0}
    assert publish_15m.register_m15_signal(
        signal, "CRYPTO", first_scan, too_high)["reason"] == \
        rules.REASON_PRICE_PASSED

    # Process restarts: in-memory state is gone.
    eng.reset_state()

    # Scan 2 (price back below entry, 4 minutes left): must stay cancelled.
    second_scan = pd.Timestamp("2026-12-08T10:26:00+00:00")
    again = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), second_scan)
    published = False

    if again is not None:
        monkeypatch.setattr(st, "utc_now",
                            lambda: second_scan.to_pydatetime())
        published = publish_15m.register_m15_signal(
            again, "CRYPTO", second_scan,
            lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0}
        )["status"] == "registered"

    assert not published
