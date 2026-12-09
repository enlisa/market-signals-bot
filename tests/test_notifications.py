"""
Notification design: statuses, result logic, delayed alerts, duplicate
protection and compatibility with existing databases. Presentation only:
strategy, entries, stops, targets, scores and R:R are never recalculated.
"""
import asyncio
import copy
import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import db
import notifications as nt
import signal_tracker as st
from helpers import (
    EVENT_PRICE_EVENTS, EVENT_PRICES, build_legacy_db, sample_signal,
)

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
MARKETS = ["CRYPTO", "FOREX"]
BADGE = {"CRYPTO": "🪙 CRYPTO", "FOREX": "💱 FOREX"}


@pytest.fixture
def bot(tmp_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    monkeypatch.setattr(main, "BROADCAST_DELAY_SECONDS", 0)
    main.NOTIFICATION_GUARD = nt.NotificationGuard()
    return main


@pytest.fixture(autouse=True)
def no_cooldown(tmp_db, monkeypatch):
    # tmp_db is requested here so EVERY test uses a temporary database
    for market in ("CRYPTO", "FOREX"):
        monkeypatch.setitem(config.COOLDOWN_MINUTES, market, 0)


def new_signal(market, symbol=None, direction="LONG"):
    symbol = symbol or ("BTCUSDT" if market == "CRYPTO" else "EUR/USD")
    entry = 100.0 if market == "CRYPTO" else 1.10000
    risk = 1.0 if market == "CRYPTO" else 0.0010
    sig = sample_signal(symbol, direction, entry, risk,
                        "2026-12-08T10:00:00+00:00")
    sid, created = st.register_signal_ex(
        sig, market, execution_price=entry,
        entry_time="2026-12-08T10:00:01+00:00",
        entry_mode="MARKET" if market == "CRYPTO" else "PAPER_REFERENCE")
    assert created
    return sid, sig


def candle(sid, minute, high, low):
    events = st.update_signal(
        sid, high=high, low=low,
        candle_time=f"2026-12-08T10:{minute:02d}:00+00:00")
    for e in events:
        e["event_time"] = f"2026-12-08T10:{minute:02d}:00+00:00"
    return events


def levels(market):
    """entry, risk for the sample signal of this market."""
    return (100.0, 1.0) if market == "CRYPTO" else (1.1, 0.001)


def run_path(market, steps):
    """steps: list of (minute, rr_high, rr_low) in R units from entry."""
    sid, _ = new_signal(market)
    entry, risk = levels(market)
    out = []
    for minute, hi, lo in steps:
        out += candle(sid, minute, entry + hi * risk, entry + lo * risk)
    return sid, out


def msg(event, **kw):
    return nt.format_event_message(event, now=NOW, **kw)


# ---------------------------------------------------------------
# new signal message, both markets
# ---------------------------------------------------------------

@pytest.mark.parametrize("market", MARKETS)
def test_signal_active_message(market, bot):
    entry, risk = levels(market)
    sig = sample_signal("BTCUSDT" if market == "CRYPTO" else "EUR/USD",
                        "LONG", entry, risk)
    sig.update({"market": market, "rsi": 61.2, "spread": 0.01,
                "cost_to_risk": 0.12})
    text = bot.format_signal(sig, market)

    assert BADGE[market] in text and "MARKETSCOPE" in text
    assert "🔵 📡 SIGNAL PUBLISHED — ENTRY ACTIVE" in text
    assert "PAPER ONLY" in text and "No automatic trading" in text
    assert "Risk/Reward to TP3: 1:4" in text
    for key in ("entry", "stop_loss", "tp1", "tp2", "tp3"):
        assert bot.format_price(sig[key]) in text      # numbers unchanged
    assert "not a probability of profit" in text
    if market == "FOREX":
        assert "Spread and slippage are not included" in text


@pytest.mark.parametrize("market", MARKETS)
def test_entry_reached_message(market):
    sid, sig = new_signal(market)
    # force a pending signal reaching its entry
    con = db.connect()
    con.execute("DELETE FROM signal_events WHERE signal_id=?", (sid,))
    con.execute("UPDATE tracked_signals SET status='PENDING_ENTRY', "
                "entry_time=NULL, last_candle_time=NULL WHERE id=?", (sid,))
    con.close()
    entry, risk = levels(market)
    events = candle(sid, 1, entry + 0.1 * risk, entry - 0.1 * risk)

    assert [e["type"] for e in events] == ["ENTRY_REACHED"]
    text = msg(events[0])
    assert "🟢 ✅ ENTRY ACTIVATED" in text and BADGE[market] in text


# ---------------------------------------------------------------
# TP1 / TP2 / TP3
# ---------------------------------------------------------------

@pytest.mark.parametrize("market", MARKETS)
def test_tp1_is_partial_not_a_win(market):
    _, events = run_path(market, [(1, 2.5, 0.5)])
    text = msg(events[0])

    assert [e["type"] for e in events] == ["TP1"]
    assert "🟢 🎯 TP1 REACHED" in text and BADGE[market] in text
    assert "Not a full win" in text and "still open" in text
    assert "FULL WIN" not in text and "LOSS" not in text
    assert "💰" not in text                      # no final result yet


@pytest.mark.parametrize("market", MARKETS)
def test_tp2_is_partial_not_a_win(market):
    _, events = run_path(market, [(1, 2.5, 0.5), (2, 3.5, 1.5)])
    text = msg(events[-1])

    assert [e["type"] for e in events] == ["TP1", "TP2"]
    assert "🥈 💚 TP2 REACHED" in text
    assert "Not a full win" in text
    assert "FULL WIN" not in text and "💰" not in text


@pytest.mark.parametrize("market", MARKETS)
def test_tp3_full_win_only_when_tracking_confirms(market):
    _, events = run_path(
        market, [(1, 2.5, 0.5), (2, 3.5, 1.5), (3, 4.5, 2.0)])
    text = msg(events[-1])

    assert [e["type"] for e in events] == ["TP1", "TP2", "TP3"]
    assert "🏆 🚀 TP3 REACHED — FULL WIN" in text
    assert "💰 PROFIT: +3.00R" in text and "before costs" in text
    assert BADGE[market] in text

    # same event, but the tracker has NOT closed the signal -> no FULL WIN
    unconfirmed = copy.deepcopy(events[-1])
    unconfirmed["signal"]["status"] = "ACTIVE"
    unconfirmed["signal"]["result"] = None
    text = msg(unconfirmed)
    assert "FULL WIN" not in text and "💰" not in text
    assert "not confirmed" in text


def test_single_candle_jump_keeps_event_order():
    _, events = run_path("CRYPTO", [(1, 4.5, 0.5)])

    assert [e["type"] for e in events] == ["TP1", "TP2", "TP3"]
    assert "FULL WIN" not in msg(events[0])
    assert "FULL WIN" not in msg(events[1])
    assert "FULL WIN" in msg(events[2])


# ---------------------------------------------------------------
# stop loss and break even
# ---------------------------------------------------------------

@pytest.mark.parametrize("market", MARKETS)
def test_stop_loss_is_loss_only_when_confirmed_and_negative(market):
    _, events = run_path(market, [(1, 0.5, -1.5)])
    text = msg(events[0])

    assert [e["type"] for e in events] == ["STOP_LOSS"]
    assert "🔴 🛑 STOP LOSS — LOSS" in text
    assert "💰 RESULT: -1.00R" in text and "PROFIT" not in text
    assert "WIN" not in text and BADGE[market] in text

    # stop touched but not confirmed closed -> never labelled LOSS
    unconfirmed = copy.deepcopy(events[0])
    unconfirmed["signal"]["status"] = "ACTIVE"
    unconfirmed["signal"]["result"] = None
    text = msg(unconfirmed)
    assert "LOSS" not in text and "STOP LEVEL TOUCHED" in text


@pytest.mark.parametrize("market", MARKETS)
def test_break_even_is_reported_separately(market):
    _, events = run_path(market, [(1, 2.5, 0.5), (2, 2.5, -1.5)])
    text = msg(events[-1])

    assert [e["type"] for e in events] == ["TP1", "STOP_LOSS"]
    assert "🟡 🤝 BREAK EVEN" in text
    assert "💰 RESULT: +0.00R" in text
    assert "LOSS" not in text and "FULL WIN" not in text


@pytest.mark.parametrize("market", MARKETS)
def test_stop_after_tp1_and_tp2_is_partial_profit_not_loss(market):
    _, events = run_path(
        market, [(1, 2.5, 0.5), (2, 3.5, 1.5), (3, 3.5, -1.5)])
    text = msg(events[-1])

    assert [e["type"] for e in events] == ["TP1", "TP2", "STOP_LOSS"]
    assert "PARTIAL PROFIT" in text
    assert "💰 PROFIT: +1.33R" in text
    assert "LOSS" not in text and "FULL WIN" not in text


def test_legacy_row_without_realized_r_is_classified_from_flags():
    stop_only = {"id": 1, "market": "CRYPTO", "symbol": "BTCUSDT",
                 "direction": "LONG", "entry": 100, "stop_loss": 99,
                 "tp1": 102, "tp2": 103, "tp3": 104, "status": "CLOSED",
                 "result": "SL", "tp1_hit": 0, "tp2_hit": 0, "tp3_hit": 0,
                 "realized_r": None}
    assert nt.classify_event(
        {"type": "STOP_LOSS", "signal": stop_only})["key"] == "STOP_LOSS_LOSS"

    after_tp1 = dict(stop_only, tp1_hit=1)
    assert nt.classify_event(
        {"type": "STOP_LOSS", "signal": after_tp1})["key"] == "BREAK_EVEN"


def test_timeout_and_expired_are_neither_win_nor_loss():
    base = {"id": 1, "market": "CRYPTO", "symbol": "BTCUSDT",
            "direction": "LONG", "entry": 100, "stop_loss": 99,
            "tp1": 102, "tp2": 103, "tp3": 104, "status": "CLOSED",
            "tp1_hit": 0, "tp2_hit": 0, "tp3_hit": 0}
    timeout = msg({"type": "TIMEOUT", "signal": dict(
        base, result="TIMEOUT", realized_r=-0.2, exit_price=99.8)})
    expired = msg({"type": "EXPIRED", "signal": dict(
        base, result="EXPIRED")})

    assert "MAXIMUM HOLDING TIME" in timeout and "WIN" not in timeout
    assert "LOSS" not in timeout and "Neither a win nor a stop-out" in timeout
    assert "⚪ ⏳ ENTRY NOT FILLED / EXPIRED" in expired
    assert "not a loss" in expired
    assert "💰" not in expired and "WIN" not in expired and "LOSS" not in expired


# ---------------------------------------------------------------
# no invented numbers
# ---------------------------------------------------------------

@pytest.mark.parametrize("market", MARKETS)
def test_no_invented_profit_amounts_or_percentages(market):
    paths = [
        [(1, 2.5, 0.5)],
        [(1, 2.5, 0.5), (2, 3.5, 1.5), (3, 4.5, 2.0)],
        [(1, 0.5, -1.5)],
        [(1, 2.5, 0.5), (2, 2.5, -1.5)],
    ]

    for steps in paths:
        sid, events = run_path(market, steps)
        for event in events:
            text = msg(event)
            assert "%" not in text and "$" not in text
            assert not re.search(r"\d\s?(USD|EUR|CHF|USDT)\b", text)
            # every R figure equals what the tracker stored
            for value in re.findall(r"([+-]\d+\.\d\d)R", text):
                assert float(value) == pytest.approx(
                    event["signal"]["realized_r"], abs=0.005)
            if event["type"] in ("TP1", "TP2"):
                assert "R (paper" not in text
        db.reset_ready_cache()
        con = db.connect()
        con.execute("DELETE FROM signal_events")
        con.execute("DELETE FROM tracked_signals")
        con.close()


def test_formatting_never_mutates_the_event():
    _, events = run_path("CRYPTO", [(1, 2.5, 0.5)])
    before = copy.deepcopy(events[0])

    msg(events[0])

    assert events[0] == before


# ---------------------------------------------------------------
# delayed alerts
# ---------------------------------------------------------------

@pytest.mark.parametrize("market", MARKETS)
def test_delayed_alert_shows_event_time_and_notification_time(market):
    _, events = run_path(market, [(1, 2.5, 0.5)])
    event = events[0]
    event["late"] = True                       # event_time 2026-12-08 10:01

    text = msg(event)

    assert "⚠️ ⏰ DELAYED ALERT" in text
    assert "🟢 🎯 TP1 REACHED" in text          # status still visible
    assert "NOT a live update" in text
    assert "Event time: 2026-12-08 10:01 UTC (11:01" in text
    assert "Notified: 2026-12-09 10:00 UTC (11:00" in text
    assert "≈23 h 59 min later" in text
    # the delay banner comes before the status, so it is read first
    assert text.index("DELAYED ALERT") < text.index("TP1 REACHED")


def test_delayed_alert_accepts_legacy_candle_time_string():
    _, events = run_path("CRYPTO", [(1, 0.5, -1.5)])
    event = events[0]
    event.pop("event_time")
    event["late"] = True
    event["candle_time"] = "2026-12-09 08:15 UTC"

    text = msg(event)

    assert "Event time: 2026-12-09 08:15 UTC" in text
    assert "≈1 h 45 min later" in text


def test_delayed_alert_without_event_time_is_honest():
    _, events = run_path("CRYPTO", [(1, 2.5, 0.5)])
    event = events[0]
    event.pop("event_time")
    event["late"] = True

    text = msg(event)

    assert "DELAYED ALERT" in text and "Event time: unavailable" in text
    assert "Notified: 2026-12-09 10:00 UTC" in text


def test_live_event_is_not_marked_delayed():
    _, events = run_path("CRYPTO", [(1, 2.5, 0.5)])

    text = msg(events[0])

    assert "DELAYED" not in text and "NOT a live update" not in text
    assert "Event time:" in text


def test_monitor_adds_event_time_and_flags_late(bot, monkeypatch):
    import pandas as pd
    db.ensure_ready()
    now = pd.Timestamp.now(tz="UTC").floor("min")
    start = now - pd.Timedelta(minutes=120)
    sig = sample_signal("BTCUSDT", "LONG", 100.0, 1.0, start.isoformat())
    sig["time"] = start.isoformat()
    st.register_signal_ex(
        sig, "CRYPTO", execution_price=100.0,
        entry_time=start.isoformat(), entry_mode="MARKET")
    rows = [{"open_time": start + pd.Timedelta(minutes=i), "open": 100,
             "high": 102.5 if i == 40 else 100.4, "low": 99.6,
             "close": 100, "volume": 1} for i in range(1, 100)]
    monkeypatch.setattr(bot, "get_market_data",
                        lambda **k: pd.DataFrame(rows))

    events = bot.monitor_crypto_sync()
    text = bot.format_event(events[0])

    assert [e["type"] for e in events] == ["TP1"]
    assert events[0]["late"] and events[0]["event_time"]
    assert "⚠️ ⏰ DELAYED ALERT" in text
    assert (start + pd.Timedelta(minutes=40)).strftime(
        "%Y-%m-%d %H:%M") in text


# ---------------------------------------------------------------
# duplicate notification prevention
# ---------------------------------------------------------------

def ev(signal_id, event_type):
    return {"type": event_type, "signal": {"id": signal_id}}


def test_guard_drops_exact_duplicates_and_keeps_order():
    guard = nt.NotificationGuard()
    batch = [ev(1, "TP1"), ev(1, "TP1"), ev(2, "TP1"), ev(1, "TP2"),
             ev(2, "TP1"), ev(1, "TP2")]

    out = guard.filter_new(batch)

    assert [(e["signal"]["id"], e["type"]) for e in out] == [
        (1, "TP1"), (2, "TP1"), (1, "TP2")]
    # a later batch repeating old events sends nothing
    assert guard.filter_new([ev(1, "TP1"), ev(2, "TP1")]) == []


def test_guard_blocks_events_after_a_final_one():
    guard = nt.NotificationGuard()

    out = guard.filter_new(
        [ev(1, "TP1"), ev(1, "STOP_LOSS"), ev(1, "TP2"), ev(1, "TP3")])

    assert [e["type"] for e in out] == ["TP1", "STOP_LOSS"]
    assert guard.filter_new([ev(2, "TP1")])      # other signals unaffected


def test_guard_is_bounded():
    guard = nt.NotificationGuard(capacity=10)

    guard.filter_new([ev(i, "TP1") for i in range(100)])

    assert len(guard._seen) <= 10


@pytest.mark.parametrize("job", ["crypto_monitor_job", "forex_monitor_job"])
def test_monitor_job_sends_each_event_once(bot, monkeypatch, job):
    db.ensure_ready()
    db.save_subscriber(111)
    monkeypatch.setattr(bot, "TWELVE_DATA_API_KEY", "td-key-123456")
    market = "CRYPTO" if job.startswith("crypto") else "FOREX"
    _, events = run_path(market, [(1, 2.5, 0.5), (2, 3.5, 1.5)])
    fn = "monitor_crypto_sync" if market == "CRYPTO" else "monitor_forex_sync"
    # the same two events delivered by two consecutive monitor runs
    monkeypatch.setattr(bot, fn, lambda: copy.deepcopy(events))
    send = AsyncMock()
    context = SimpleNamespace(application=SimpleNamespace(
        bot=SimpleNamespace(send_message=send)))

    asyncio.run(getattr(bot, job)(context))
    asyncio.run(getattr(bot, job)(context))

    texts = [c.kwargs["text"] for c in send.await_args_list]
    assert len(texts) == 2                              # TP1, TP2 once each
    assert "TP1 REACHED" in texts[0] and "TP2 REACHED" in texts[1]


def test_tracker_itself_never_repeats_an_event():
    sid, _ = new_signal("CRYPTO")
    first = candle(sid, 1, 102.5, 100.5)
    again = st.update_signal(
        sid, high=102.5, low=100.5,
        candle_time="2026-12-08T10:01:00+00:00")
    later = st.update_signal(
        sid, high=102.6, low=100.5,
        candle_time="2026-12-08T10:02:00+00:00")

    assert [e["type"] for e in first] == ["TP1"]
    assert again == [] and later == []


# ---------------------------------------------------------------
# compatibility with existing databases and strategy
# ---------------------------------------------------------------

def test_messages_on_existing_event_price_database(tmp_db):
    build_legacy_db(tmp_db, events_sql=EVENT_PRICE_EVENTS, with_open=True,
                    event_prices=EVENT_PRICES)
    db.migrate(tmp_db)
    digest_before = {
        t: [tuple(r) for r in db.connect().execute(f"SELECT * FROM {t}")]
        for t in ("tracked_signals", "signal_events", "subscribers")}

    con = db.connect()
    con.row_factory = __import__("sqlite3").Row
    rows = {r["signal_key"]: dict(r) for r in con.execute(
        "SELECT * FROM tracked_signals")}
    con.close()

    # historical closed rows: TP3 win, and TP1-then-stop (flat)
    win = msg({"type": "TP3", "signal": rows["k1"]})
    flat = msg({"type": "STOP_LOSS", "signal": rows["k2"]})
    assert "FULL WIN" in win
    assert "BREAK EVEN" in flat and "LOSS" not in flat

    # live tracking still works on that database and reads fine
    sid, _ = new_signal("CRYPTO", "ETHUSDT")
    events = candle(sid, 1, 102.5, 100.5)
    assert "TP1 REACHED" in msg(events[0])

    # formatting changed no historical record
    for table, rows_before in digest_before.items():
        now_rows = [tuple(r) for r in db.connect().execute(
            f"SELECT * FROM {table}")]
        assert now_rows[:len(rows_before)] == rows_before


def test_notifications_module_has_no_strategy_or_io_dependencies():
    source = Path(nt.__file__).read_text()

    for forbidden in ("signal_engine", "forex_signal_engine", "market_data",
                      "forex_data", "requests", "httpx", "sqlite3",
                      "send_message", "place_order", "create_order",
                      "new_order", "execute_order", "broker"):
        assert forbidden not in source, forbidden


def test_strategy_constants_unchanged():
    assert config.MIN_SCORE == 80
    assert config.ATR_MULTIPLIER == 1.5
    assert (config.TP1_R, config.TP2_R, config.TP3_R) == (2, 3, 4)
    assert config.PAPER_TRADING is True
    assert config.AUTOMATIC_TRADING is False
