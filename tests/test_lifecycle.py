"""
Paper-trade lifecycle: PENDING_ENTRY -> ACTIVE -> TP/SL, entry expiry,
ambiguous candles and restart safety. Runs with ENTRY_MODEL=PENDING (the
production default).

A position exists only after the entry level was reached. Before that no
TP, SL, profit or loss can exist.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import config
import db
import signal_tracker as st
from helpers import sample_signal

pytestmark = pytest.mark.pending_model

T0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)   # publication
ENTRY, RISK = 100.0, 1.0


def iso(minute, base=T0):
    return (base.replace(minute=0) + timedelta(minutes=minute)).isoformat()


@pytest.fixture(autouse=True)
def setup(tmp_db, monkeypatch):
    for market in ("CRYPTO", "FOREX"):
        monkeypatch.setitem(config.COOLDOWN_MINUTES, market, 0)
    monkeypatch.setattr(st, "utc_now", lambda: T0)


def publish(direction="LONG", market="CRYPTO", symbol="BTCUSDT", entry=ENTRY,
            risk=RISK):
    sig = sample_signal(symbol, direction, entry, risk, iso(0))
    sig["time"] = iso(0)
    sid, created = st.register_signal_ex(
        sig, market, execution_price=entry, entry_time=iso(0),
        entry_mode="MARKET" if market == "CRYPTO" else "PAPER_REFERENCE")
    assert created
    return sid


def row(sid):
    con = db.connect()
    try:
        return dict(con.execute(
            "SELECT * FROM tracked_signals WHERE id=?", (sid,)).fetchone())
    finally:
        con.close()


def event_types(sid):
    con = db.connect()
    try:
        return [r[0] for r in con.execute(
            "SELECT event_type FROM signal_events WHERE signal_id=? "
            "ORDER BY id", (sid,))]
    finally:
        con.close()


def feed(sid, minute, high, low, open_price=None):
    """One closed 1m candle that OPENS at 10:<minute>."""
    return st.update_signal(
        sid, high=high, low=low, candle_time=iso(minute),
        open_price=open_price if open_price is not None
        else (high + low) / 2)


def types(events):
    return [e["type"] for e in events]


# ---------------------------------------------------------------
# publication
# ---------------------------------------------------------------

@pytest.mark.parametrize("market,minutes", [("CRYPTO", 15), ("FOREX", 30)])
def test_new_signal_is_pending_with_persistent_expiry(market, minutes):
    sid = publish(market=market, symbol="BTCUSDT" if market == "CRYPTO"
                  else "EUR/USD")
    r = row(sid)

    assert r["status"] == "PENDING_ENTRY"
    assert r["entry_time"] is None                      # no fill yet
    assert st.parse_time(r["expires_at"]) == T0 + timedelta(minutes=minutes)
    assert st.parse_time(r["last_candle_time"]) == T0   # post-publication only
    assert event_types(sid) == []                       # no ENTRY event
    assert [s["id"] for s in st.get_open_signals()] == [sid]


def test_expiry_clock_starts_at_publication_not_at_signal_time(monkeypatch):
    # engine "time" is older than the publication moment
    sig = sample_signal("BTCUSDT", "LONG", ENTRY, RISK, iso(0))
    sig["time"] = (T0 - timedelta(minutes=9)).isoformat()
    monkeypatch.setattr(st, "utc_now", lambda: T0 + timedelta(minutes=2))

    sid, _ = st.register_signal_ex(
        sig, "CRYPTO", execution_price=ENTRY, entry_time=iso(2),
        entry_mode="MARKET")

    assert st.parse_time(row(sid)["expires_at"]) == \
        T0 + timedelta(minutes=17)


def test_immediate_mode_still_available(monkeypatch):
    monkeypatch.setattr(config, "ENTRY_MODEL", "IMMEDIATE")

    sid = publish(symbol="ETHUSDT")

    assert row(sid)["status"] == "ACTIVE"


# ---------------------------------------------------------------
# unfilled entries: never a trade, never a loss
# ---------------------------------------------------------------

def test_long_not_reached_stays_pending_without_events():
    sid = publish("LONG")

    assert feed(sid, 1, 99.8, 99.2) == []        # below entry, above stop
    assert feed(sid, 2, 99.9, 99.3) == []

    assert row(sid)["status"] == "PENDING_ENTRY"
    assert event_types(sid) == []


def test_short_not_reached_stays_pending_without_events():
    sid = publish("SHORT")

    assert feed(sid, 1, 100.8, 100.2) == []      # above entry, below stop
    assert row(sid)["status"] == "PENDING_ENTRY"
    assert event_types(sid) == []


def test_long_stop_level_reached_before_entry_is_not_a_loss():
    """The reported SOLUSDT case: price falls to the SL, entry never hit."""
    sid = publish("LONG")

    events = feed(sid, 1, 99.7, 98.9, open_price=99.6)   # low <= stop 99

    assert types(events) == ["EXPIRED"]
    r = row(sid)
    assert (r["status"], r["result"]) == ("EXPIRED", "EXPIRED")
    assert r["realized_r"] is None and r["entry_time"] is None
    assert event_types(sid) == ["EXPIRED"]               # no ENTRY / SL
    assert events[0]["signal"]["expiry_reason"] == \
        "stop_level_reached_before_entry"

    d = st.get_dashboard()
    assert d["stop_losses"] == 0 and d["not_filled"] == 1
    assert d["net_r"] is None and d["closed"] == 0


def test_short_stop_level_reached_before_entry_is_not_a_loss():
    sid = publish("SHORT")

    events = feed(sid, 1, 101.1, 100.3, open_price=100.4)  # high >= stop 101

    assert types(events) == ["EXPIRED"]
    assert row(sid)["result"] == "EXPIRED"
    assert st.get_dashboard()["stop_losses"] == 0


def test_no_tp_sl_or_close_events_for_pending_entries():
    sid = publish("LONG")
    # price far from the entry in both directions, but never filling
    for minute in range(1, 5):
        assert feed(sid, minute, 99.9, 99.5) == []

    assert event_types(sid) == []
    assert row(sid)["status"] == "PENDING_ENTRY"


# ---------------------------------------------------------------
# activation, then SL / TP
# ---------------------------------------------------------------

def test_long_entry_then_stop_loss_is_a_loss():
    sid = publish("LONG")

    activated = feed(sid, 1, 100.2, 99.6, open_price=99.8)   # high >= 100
    stopped = feed(sid, 2, 99.8, 98.9)

    assert types(activated) == ["ENTRY_REACHED"]
    assert types(stopped) == ["STOP_LOSS"]
    assert event_types(sid) == ["ENTRY", "SL"]
    r = row(sid)
    assert (r["status"], r["result"]) == ("CLOSED", "SL")
    assert r["realized_r"] == pytest.approx(-1.0)
    d = st.get_dashboard()
    assert d["stop_losses"] == 1 and d["activated"] == 1


def test_short_entry_then_stop_loss_is_a_loss():
    sid = publish("SHORT")

    assert types(feed(sid, 1, 100.4, 99.8, open_price=100.2)) == \
        ["ENTRY_REACHED"]
    assert types(feed(sid, 2, 101.1, 100.3)) == ["STOP_LOSS"]
    assert row(sid)["realized_r"] == pytest.approx(-1.0)


def test_entry_then_partial_and_final_targets():
    sid = publish("LONG")

    assert types(feed(sid, 1, 100.1, 99.7, open_price=99.9)) == \
        ["ENTRY_REACHED"]
    assert types(feed(sid, 2, 102.2, 100.5)) == ["TP1"]
    assert types(feed(sid, 3, 103.2, 101.5)) == ["TP2"]
    assert types(feed(sid, 4, 104.3, 102.0)) == ["TP3"]

    assert event_types(sid) == ["ENTRY", "TP1", "TP2", "TP3"]
    r = row(sid)
    assert (r["status"], r["result"]) == ("CLOSED", "TP3")
    assert r["realized_r"] == pytest.approx(3.0)


def test_activation_candle_can_also_reach_targets_in_order():
    sid = publish("LONG")

    # opens below the entry, rallies through it and TP1: entry came first
    events = feed(sid, 1, 102.4, 99.5, open_price=99.6)

    assert types(events) == ["ENTRY_REACHED", "TP1"]
    assert event_types(sid) == ["ENTRY", "TP1"]


def test_tp1_then_stop_is_break_even_not_loss():
    sid = publish("LONG")
    feed(sid, 1, 100.1, 99.7, open_price=99.9)
    feed(sid, 2, 102.2, 100.5)
    events = feed(sid, 3, 101.0, 98.9)

    assert types(events) == ["STOP_LOSS"]
    assert row(sid)["realized_r"] == pytest.approx(0.0)
    d = st.get_dashboard()
    assert d["break_even"] == 1 and d["stop_losses"] == 0


# ---------------------------------------------------------------
# entry and stop in one candle
# ---------------------------------------------------------------

def test_long_candle_opening_above_entry_then_falling_to_stop_is_a_loss():
    """Opened at/above the entry: the position existed before the stop."""
    sid = publish("LONG")

    events = feed(sid, 1, 100.6, 98.8, open_price=100.3)

    assert types(events) == ["ENTRY_REACHED", "STOP_LOSS"]
    assert row(sid)["realized_r"] == pytest.approx(-1.0)


def test_short_candle_opening_below_entry_then_rising_to_stop_is_a_loss():
    sid = publish("SHORT")

    events = feed(sid, 1, 101.2, 99.4, open_price=99.7)

    assert types(events) == ["ENTRY_REACHED", "STOP_LOSS"]


@pytest.mark.parametrize("direction,high,low,open_price", [
    ("LONG", 100.4, 98.8, 99.5),      # opened below entry, touched both
    ("SHORT", 101.2, 99.6, 100.5),    # opened above entry, touched both
])
def test_ambiguous_candle_is_not_a_win_or_a_loss(
        direction, high, low, open_price):
    sid = publish(direction)

    events = feed(sid, 1, high, low, open_price=open_price)

    assert types(events) == ["AMBIGUOUS"]
    r = row(sid)
    assert (r["status"], r["result"]) == ("CLOSED", "AMBIGUOUS")
    assert r["realized_r"] is None
    assert event_types(sid) == ["AMBIGUOUS"]           # no ENTRY, no SL
    d = st.get_dashboard()
    assert d["ambiguous"] == 1
    assert d["stop_losses"] == d["full_wins"] == d["activated"] == 0
    assert d["net_r"] is None
    assert feed(sid, 2, 105, 90) == []                 # stays closed


def test_ambiguous_when_open_price_is_unknown():
    """Without the candle open the order is unknowable: never guess."""
    sid = publish("LONG")

    events = st.update_signal(sid, high=100.4, low=98.8,
                              candle_time=iso(1))

    assert types(events) == ["AMBIGUOUS"]
    assert event_types(sid) == ["AMBIGUOUS"]


# ---------------------------------------------------------------
# expiry deadline
# ---------------------------------------------------------------

def test_entry_reached_just_before_expiry_activates():
    sid = publish("LONG")                           # deadline 10:15:00

    for minute in range(1, 14):
        assert feed(sid, minute, 99.9, 99.5) == []

    events = feed(sid, 14, 100.3, 99.8, open_price=99.9)   # ends 10:15:00

    assert types(events) == ["ENTRY_REACHED"]
    assert row(sid)["status"] == "ACTIVE"


def test_entry_exactly_at_the_deadline_is_not_filled():
    sid = publish("LONG")

    events = feed(sid, 15, 100.5, 99.9, open_price=99.95)  # opens AT 10:15

    assert types(events) == ["EXPIRED"]
    assert row(sid)["status"] == "EXPIRED"
    assert event_types(sid) == ["EXPIRED"]
    assert events[0]["signal"]["expiry_reason"] == "entry_not_reached"


def test_entry_after_expiry_is_ignored():
    sid = publish("LONG")

    events = feed(sid, 20, 105.0, 99.0, open_price=100.5)

    assert types(events) == ["EXPIRED"]
    assert row(sid)["status"] == "EXPIRED"
    assert "ENTRY" not in event_types(sid)
    assert row(sid)["entry_time"] is None


def test_expired_signal_never_becomes_active_or_trades():
    sid = publish("LONG")
    feed(sid, 15, 99.0, 98.0)                           # expires
    assert row(sid)["status"] == "EXPIRED"

    for minute in (16, 17, 18, 19):
        assert feed(sid, minute, 110.0, 90.0, open_price=100.0) == []

    assert event_types(sid) == ["EXPIRED"]
    assert row(sid)["status"] == "EXPIRED"


def test_expire_overdue_uses_clock_and_stored_deadline():
    sid = publish("LONG")

    assert st.expire_overdue(sid, now=T0 + timedelta(minutes=14)) is None

    # deadline passed but data stops at 10:05 -> wait for data (grace)
    feed(sid, 5, 99.9, 99.5)
    assert st.expire_overdue(sid, now=T0 + timedelta(minutes=16)) is None

    # all candles through the deadline evaluated -> expire, reason known
    for minute in range(6, 15):
        feed(sid, minute, 99.9, 99.5)
    event = st.expire_overdue(sid, now=T0 + timedelta(minutes=16))

    assert event["type"] == "EXPIRED"
    assert event["signal"]["expiry_reason"] == "entry_not_reached"
    assert st.parse_time(row(sid)["exit_time"]) == T0 + timedelta(minutes=15)
    assert st.expire_overdue(sid, now=T0 + timedelta(minutes=17)) is None


def test_expire_overdue_after_grace_without_complete_data():
    sid = publish("LONG")                              # no candles ever
    grace = config.EXPIRY_DATA_GRACE_MINUTES["CRYPTO"]

    assert st.expire_overdue(
        sid, now=T0 + timedelta(minutes=15 + grace - 1)) is None

    event = st.expire_overdue(sid, now=T0 + timedelta(minutes=15 + grace))

    assert event["signal"]["expiry_reason"] == \
        "expired_without_complete_data"
    assert row(sid)["result"] == "EXPIRED"


def test_expiry_does_not_touch_active_positions():
    sid = publish("LONG")
    feed(sid, 1, 100.2, 99.7, open_price=99.9)         # active

    assert st.expire_overdue(sid, now=T0 + timedelta(hours=3)) is None
    assert row(sid)["status"] == "ACTIVE"


# ---------------------------------------------------------------
# restart safety
# ---------------------------------------------------------------

def test_restart_while_pending_keeps_deadline_and_state():
    sid = publish("LONG")
    feed(sid, 1, 99.9, 99.5)
    before = row(sid)

    db.reset_ready_cache()                              # "bot restarted"

    after = row(sid)
    assert after["expires_at"] == before["expires_at"]   # not reset
    assert after["status"] == "PENDING_ENTRY"
    assert [s["id"] for s in st.get_open_signals()] == [sid]

    # processing resumes: the old candle is not re-applied, a later one is
    assert feed(sid, 1, 99.9, 99.5) == []
    assert types(feed(sid, 2, 100.3, 99.9, open_price=99.95)) == \
        ["ENTRY_REACHED"]


def test_restart_after_deadline_expires_instead_of_activating():
    sid = publish("LONG")
    db.reset_ready_cache()

    # the bot comes back 40 minutes later; late data would have filled
    event = st.expire_overdue(sid, now=T0 + timedelta(minutes=40))
    assert event["type"] == "EXPIRED"          # deadline was NOT reset

    assert feed(sid, 30, 120.0, 99.0, open_price=100.0) == []
    assert row(sid)["status"] == "EXPIRED"


def test_restart_while_active_continues_tracking():
    sid = publish("LONG")
    feed(sid, 1, 100.2, 99.7, open_price=99.9)
    feed(sid, 2, 102.3, 100.4)                          # TP1
    db.reset_ready_cache()

    assert feed(sid, 2, 102.3, 100.4) == []             # no duplicate TP1
    assert types(feed(sid, 3, 103.3, 101.0)) == ["TP2"]
    assert event_types(sid) == ["ENTRY", "TP1", "TP2"]


# ---------------------------------------------------------------
# duplicates and contradictions
# ---------------------------------------------------------------

def test_no_duplicate_or_contradictory_events():
    sid = publish("LONG")
    feed(sid, 1, 100.2, 99.7, open_price=99.9)
    feed(sid, 2, 99.8, 98.9)                            # stop

    for minute in (2, 3, 4):                            # replays / later
        assert feed(sid, minute, 110.0, 90.0) == []

    assert event_types(sid) == ["ENTRY", "SL"]
    con = db.connect()
    try:
        dup = con.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM signal_events "
            "GROUP BY signal_id, event_type HAVING COUNT(*) > 1)"
        ).fetchone()[0]
    finally:
        con.close()
    assert dup == 0


def test_one_open_signal_per_symbol_includes_pending():
    publish("LONG")

    with pytest.raises(st.SignalRejected):
        sig = sample_signal("BTCUSDT", "LONG", ENTRY, RISK, iso(3))
        st.register_signal_ex(sig, "CRYPTO", execution_price=ENTRY,
                              entry_time=iso(3), entry_mode="MARKET")


def test_cooldown_applies_after_expiry(monkeypatch):
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 30)
    sid = publish("LONG")
    feed(sid, 20, 99.0, 98.5)                           # expires 10:15

    sig = sample_signal("BTCUSDT", "LONG", ENTRY, RISK, iso(25))
    with pytest.raises(st.SignalRejected) as exc:
        st.register_signal_ex(sig, "CRYPTO", execution_price=ENTRY,
                              entry_time=iso(25), entry_mode="MARKET")

    assert exc.value.reason == "cooldown"


# ---------------------------------------------------------------
# the monitor (what production runs), with delayed data
# ---------------------------------------------------------------

@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    return main


def candles(start, spec):
    """spec: {minute: (open, high, low)}; other minutes are flat/boring."""
    rows = []
    for i in range(1, 100):
        t = start + pd.Timedelta(minutes=i)
        o, h, l = spec.get(i, (99.7, 99.9, 99.5))
        rows.append({"open_time": t, "open": o, "high": h, "low": l,
                     "close": o, "volume": 1})
    return pd.DataFrame(rows)


def monitored_signal(bot, monkeypatch, spec, direction="LONG"):
    now = pd.Timestamp.now(tz="UTC").floor("min")
    start = now - pd.Timedelta(minutes=180)
    monkeypatch.setattr(st, "utc_now", lambda: start.to_pydatetime())
    sig = sample_signal("BTCUSDT", direction, ENTRY, RISK,
                        start.isoformat())
    sig["time"] = start.isoformat()
    sid, _ = st.register_signal_ex(
        sig, "CRYPTO", execution_price=ENTRY,
        entry_time=start.isoformat(), entry_mode="MARKET")
    # publication is in the past; from here on the real clock applies
    monkeypatch.setattr(st, "utc_now", lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(bot, "get_market_data",
                        lambda **k: candles(start, spec))
    return sid, start


def test_monitor_activates_then_hits_target_in_order(bot, monkeypatch):
    sid, start = monitored_signal(bot, monkeypatch, {
        10: (99.9, 100.3, 99.8),        # entry reached
        12: (101.0, 102.4, 100.9),      # TP1
    })

    events = bot.monitor_crypto_sync()

    assert types(events) == ["ENTRY_REACHED", "TP1"]
    assert all(e["event_time"] for e in events)
    assert events[0]["event_time"] < events[1]["event_time"]   # order
    assert all(e.get("late") for e in events)                  # 3h old data
    assert row(sid)["status"] == "ACTIVE"


def test_monitor_expires_unfilled_signal_and_ignores_late_fill(
        bot, monkeypatch):
    # the only candle that touches the entry opens AFTER the deadline
    sid, start = monitored_signal(bot, monkeypatch, {
        40: (99.9, 100.5, 99.8),
    })

    events = bot.monitor_crypto_sync()

    assert types(events) == ["EXPIRED"]
    assert row(sid)["status"] == "EXPIRED"
    assert "ENTRY" not in event_types(sid)
    # event time is the DEADLINE, not the late candle or "now"
    assert events[0]["event_time"].startswith(
        (start + pd.Timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M"))
    text = bot.format_event(events[0])
    assert "ENTRY NOT FILLED / EXPIRED" in text and "not a loss" in text
    assert "DELAYED ALERT" in text

    # a second monitor run produces nothing more
    assert bot.monitor_crypto_sync() == []


def test_monitor_stop_before_entry_reports_unfilled_not_loss(
        bot, monkeypatch):
    sid, _ = monitored_signal(bot, monkeypatch, {
        5: (99.5, 99.6, 98.7),          # falls through the stop, no entry
    })

    events = bot.monitor_crypto_sync()
    text = bot.format_event(events[0])

    assert types(events) == ["EXPIRED"]
    assert "LOSS" not in text and "STOP LOSS" not in text
    assert "invalidated" in text and "not a loss" in text


def test_monitor_expires_by_clock_when_exchange_returns_no_data(
        bot, monkeypatch):
    sid, _ = monitored_signal(bot, monkeypatch, {})

    def boom(**kwargs):
        raise RuntimeError("exchange down")

    monkeypatch.setattr(bot, "get_market_data", boom)

    events = bot.monitor_crypto_sync()

    assert types(events) == ["EXPIRED"]
    assert events[0]["signal"]["expiry_reason"] == \
        "expired_without_complete_data"
