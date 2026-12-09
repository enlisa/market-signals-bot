"""
/performance dashboard, Quality Score bands, new notification states and
the read-only historical audit.
"""
import asyncio
import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import audit_history as audit
import config
import db
import notifications as nt
import signal_tracker as st
from helpers import (
    EVENT_PRICE_EVENTS, EVENT_PRICES, build_legacy_db, sample_signal,
)


@pytest.fixture(autouse=True)
def setup(tmp_db, monkeypatch):
    for market in ("CRYPTO", "FOREX"):
        monkeypatch.setitem(config.COOLDOWN_MINUTES, market, 0)


def add(market, symbol, outcome, score=85, direction="LONG", minute=0):
    """Insert one signal in a given final state through the tracker."""
    entry, risk = (100.0, 1.0) if market == "CRYPTO" else (1.1, 0.001)
    cndl = f"2026-12-08T10:{minute:02d}:00+00:00"
    sig = sample_signal(symbol, direction, entry, risk, cndl, score)
    mode = "MARKET" if market == "CRYPTO" else "PAPER_REFERENCE"
    sid, _ = st.register_signal_ex(
        sig, market, execution_price=entry,
        entry_time="2026-12-08T10:00:01+00:00", entry_mode=mode)

    def c(m, hi, lo):
        st.update_signal(sid, high=entry + hi * risk, low=entry + lo * risk,
                         candle_time=f"2026-12-08T11:{m:02d}:00+00:00")

    if outcome == "tp3":
        c(1, 4.5, 0.5)
    elif outcome == "sl":
        c(1, 0.5, -1.5)
    elif outcome == "be":
        c(1, 2.5, 0.5)
        c(2, 2.5, -1.5)
    elif outcome == "partial":
        c(1, 2.5, 0.5)
        c(2, 3.5, 1.5)
        c(3, 3.5, -1.5)
    elif outcome == "tp1_open":
        c(1, 2.5, 0.5)
    elif outcome == "open":
        pass
    elif outcome == "pending":
        con = db.connect()
        con.execute("DELETE FROM signal_events WHERE signal_id=?", (sid,))
        con.execute("UPDATE tracked_signals SET status='PENDING_ENTRY', "
                    "entry_time=NULL WHERE id=?", (sid,))
        con.close()
    elif outcome == "expired":
        con = db.connect()
        con.execute("UPDATE tracked_signals SET status='EXPIRED', "
                    "result='EXPIRED' WHERE id=?", (sid,))
        con.close()
    elif outcome == "ambiguous":
        con = db.connect()
        con.execute("UPDATE tracked_signals SET status='CLOSED', "
                    "result='AMBIGUOUS' WHERE id=?", (sid,))
        con.close()
    return sid


def populate():
    add("CRYPTO", "BTCUSDT", "tp3", 92, minute=0)
    add("CRYPTO", "ETHUSDT", "sl", 85, minute=1)
    add("CRYPTO", "SOLUSDT", "be", 81, minute=2)
    add("CRYPTO", "XRPUSDT", "partial", 66, minute=3)
    add("CRYPTO", "ADAUSDT", "expired", 83, minute=4)
    add("CRYPTO", "BNBUSDT", "pending", 70, minute=5)
    add("FOREX", "EUR/USD", "sl", 82, minute=6)
    add("FOREX", "GBP/USD", "tp1_open", 75, minute=7)
    add("FOREX", "USD/JPY", "ambiguous", 55, minute=8)
    add("FOREX", "AUD/USD", "expired", 88, minute=9)


# ---------------------------------------------------------------
# dashboard maths
# ---------------------------------------------------------------

def test_dashboard_counts_each_signal_exactly_once_and_reconciles():
    populate()

    for scope in (None, "CRYPTO", "FOREX"):
        d = st.get_dashboard(scope)
        assert d["reconciles"], scope
        assert d["published"] == (
            d["pending"] + d["active"] + d["closed"]
            + d["not_filled"] + d["ambiguous"])

    d = st.get_dashboard()
    assert d["published"] == 10
    assert (d["pending"], d["active"], d["closed"]) == (1, 1, 5)
    assert (d["not_filled"], d["ambiguous"]) == (2, 1)
    assert d["activated"] == d["active"] + d["closed"] == 6


def test_expired_and_unfilled_are_never_losses():
    populate()
    d = st.get_dashboard()

    # only the two real stops count: ETH (-1R) and EUR/USD (-1R)
    assert d["stop_losses"] == 2
    assert d["break_even"] == 1 and d["partial_profit_stops"] == 1
    assert d["full_wins"] == 1
    assert d["not_filled"] == 2 and d["ambiguous"] == 1


def test_r_totals_are_correct():
    populate()
    d = st.get_dashboard("CRYPTO")

    # tp3 +3, sl -1, be 0, partial +1.3333
    assert d["r_n"] == 4
    assert d["net_r"] == pytest.approx(3.33, abs=0.01)
    assert d["avg_r"] == pytest.approx((3 - 1 + 0 + 4 / 3) / 4, abs=0.001)
    # crypto only: fee estimate is lower than gross
    assert d["net_r_est"] is not None and d["net_r_est"] < d["net_r"]


def test_tp_counts_are_partial_milestones_not_wins():
    populate()
    d = st.get_dashboard()

    # reached TP1: BTC(tp3) SOL(be) XRP(partial) GBP(open after TP1) = 4
    assert d["tp1_reached"] == 4
    assert d["tp2_reached"] == 2             # BTC, XRP
    assert d["tp3_reached"] == d["full_wins"] == 1   # TP1/TP2 not wins


def test_full_win_rate_definition_and_sample_guard():
    populate()
    d = st.get_dashboard()
    rate = d["full_win_rate"]

    # decided = 1 full win + 2 losses; BE, partial, timeouts excluded
    assert (rate["numerator"], rate["denominator"]) == (1, 3)
    assert rate["pct"] == 33.3
    assert rate["meaningful"] is False and rate["ci"] is None
    assert d["profit_factor"] is None
    assert "needs" in d["profit_factor_note"]


def test_profit_factor_only_with_enough_trades():
    for i in range(20):
        add("CRYPTO", f"W{i}USDT", "tp3", 85, minute=i % 50)
    for i in range(12):
        add("CRYPTO", f"L{i}USDT", "sl", 85, minute=i % 50)

    d = st.get_dashboard("CRYPTO")

    assert d["r_n"] == 32
    assert d["profit_factor"] == pytest.approx(60 / 12)
    assert d["full_win_rate"]["meaningful"] is True
    assert d["full_win_rate"]["ci"] is not None


def test_crypto_and_forex_are_independent():
    populate()
    crypto = st.get_dashboard("CRYPTO")
    forex = st.get_dashboard("FOREX")
    total = st.get_dashboard()

    assert crypto["published"] + forex["published"] == total["published"]
    assert crypto["full_wins"] == 1 and forex["full_wins"] == 0
    assert forex["stop_losses"] == 1 and forex["net_r_est"] is None
    assert forex["ambiguous"] == 1 and crypto["ambiguous"] == 0


def test_quality_score_bands():
    populate()
    d = st.get_dashboard()
    bands = d["bands"]

    assert bands["90-100"]["signals"] == 1 and bands["90-100"]["tp3"] == 1
    assert bands["80-89"]["signals"] == 5        # ETH SOL ADA EUR AUD
    assert bands["80-89"]["activated"] == 3      # ADA, AUD expired
    assert bands["80-89"]["sl"] == 2 and bands["80-89"]["other_exits"] == 1
    assert bands["60-69"]["other_exits"] == 1    # XRP partial profit
    assert bands["0-59"]["signals"] == 1 and bands["0-59"]["activated"] == 0
    assert bands["70-79"]["signals"] == 2        # BNB pending, GBP active
    assert all(not b["meaningful"] for b in bands.values())  # < 30 decided
    assert sum(b["signals"] for b in bands.values()) == d["published"]


def test_time_to_fill_needs_enough_samples():
    populate()

    assert st.get_dashboard()["fill_time"]["median"] is None


# ---------------------------------------------------------------
# dashboard messages
# ---------------------------------------------------------------

def test_dashboard_messages_layout_and_wording():
    populate()
    texts = [
        nt.format_dashboard_message(
            "ALL MARKETS", st.get_dashboard(), include_definitions=True),
        nt.format_dashboard_message("CRYPTO", st.get_dashboard("CRYPTO")),
        nt.format_dashboard_message("FOREX", st.get_dashboard("FOREX")),
    ]

    all_text = texts[0]
    for needle in ("📊", "PERFORMANCE UPDATE · ALL MARKETS", "Published: 10",
                   "Pending entry: 1", "Entries activated: 6",
                   "Entry not filled / expired: 2", "(not losses)",
                   "Ambiguous", "TP1 reached", "TP2 reached",
                   "TP3 / full wins", "Stop-loss losses", "Break-even",
                   "Timeouts", "Average R", "Net R", "Full-win rate",
                   "Profit factor: n/a", "insufficient data",
                   "Definitions", "not proof of future profitability",
                   "NOT modelled", "Quality Score is a heuristic"):
        assert needle in all_text, needle
    assert "Net R after est. Crypto fees" in texts[1]
    assert "Net R after est." not in texts[2]
    assert "spread and slippage are NOT modelled" in texts[2]
    assert all(len(t) < 4096 for t in texts)


def test_performance_command_sends_three_messages(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    populate()
    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(message=msg,
                             effective_chat=SimpleNamespace(id=5),
                             effective_user=SimpleNamespace(id=5))

    asyncio.run(main.performance_command(update, SimpleNamespace()))

    assert msg.reply_text.await_count == 3
    assert all(c.kwargs.get("parse_mode") == "HTML"
               for c in msg.reply_text.await_args_list)


def test_empty_database_dashboard_is_safe():
    d = st.get_dashboard()

    assert d["published"] == 0 and d["reconciles"]
    text = nt.format_dashboard_message("ALL MARKETS", d)
    assert "n/a" in text and "Published: 0" in text


# ---------------------------------------------------------------
# notification states added for the lifecycle
# ---------------------------------------------------------------

def ev(kind, **signal):
    base = {"id": 1, "market": "CRYPTO", "symbol": "SOLUSDT",
            "direction": "LONG", "entry": 60.81, "stop_loss": 60.71192,
            "tp1": 61.00616, "tp2": 61.10424, "tp3": 61.20232,
            "status": "ACTIVE", "tp1_hit": 0, "tp2_hit": 0, "tp3_hit": 0}
    base.update(signal)
    return {"type": kind, "signal": base}


def test_pending_signal_message(monkeypatch):
    monkeypatch.setattr(config, "ENTRY_MODEL", "PENDING")
    sig = sample_signal("SOLUSDT", "LONG", 60.81, 0.09808)
    sig.update({"market": "CRYPTO", "rsi": 55, "entry_mode": "LIMIT"})

    text = nt.format_signal_message(sig, "CRYPTO")

    assert "🔵 📡 SIGNAL PUBLISHED — PENDING ENTRY" in text
    assert "Position: PENDING — not active yet" in text
    assert "opens only if price trades up to the entry within 15 min" in text
    assert "no position, no loss" in text
    assert "60.81000" in text and "60.71192" in text
    sig["direction"] = "SHORT"
    assert "trades down to" in nt.format_signal_message(sig, "CRYPTO")
    assert "within 30 min" in nt.format_signal_message(sig, "FOREX")


def test_entry_activated_message_shows_state():
    text = nt.format_event_message(ev("ENTRY_REACHED"))

    assert "🟢 ✅ ENTRY ACTIVATED" in text
    assert "Position: ACTIVE" in text and "result:" not in text
    assert "SOLUSDT" in text and "📈 LONG" in text


def test_partial_and_final_are_labelled():
    tp1 = nt.format_event_message(ev("TP1", tp1_hit=1))
    stop = nt.format_event_message(ev(
        "STOP_LOSS", status="CLOSED", result="SL", realized_r=-1.0))

    assert "result: PARTIAL (final result pending)" in tp1
    assert "result: FINAL" in stop and "STOP LOSS — LOSS" in stop
    assert "Position: CLOSED" in stop


@pytest.mark.parametrize("reason,words", [
    ("entry_not_reached", "was not reached before the deadline"),
    ("stop_level_reached_before_entry", "invalidated"),
    ("expired_without_complete_data", "incomplete"),
])
def test_expiry_messages_by_reason(reason, words):
    text = nt.format_event_message(ev(
        "EXPIRED", status="EXPIRED", result="EXPIRED",
        expiry_reason=reason))

    assert "⚪ ⏳ ENTRY NOT FILLED / EXPIRED" in text
    assert words in text and "Position: NOT OPENED" in text
    assert "not a loss" in text
    assert "LOSS" not in text.replace("not a loss", "")
    assert "💰" not in text and "R " not in text.split("Event time")[0][-40:]


def test_ambiguous_message():
    text = nt.format_event_message(ev(
        "AMBIGUOUS", status="CLOSED", result="AMBIGUOUS"))

    assert "ORDER UNKNOWN" in text
    assert "not a win and not a loss" in text
    assert "💰" not in text


def test_html_is_escaped():
    text = nt.format_event_message(ev("TP1", symbol="A<B>&C", tp1_hit=1))

    assert "A&lt;B&gt;&amp;C" in text and "<B>" not in text
    assert nt.strip_tags("<b>x &amp; y</b>") == "x & y"


def test_broadcast_falls_back_to_plain_text_if_html_rejected(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    monkeypatch.setattr(main, "BROADCAST_DELAY_SECONDS", 0)
    db.ensure_ready()
    db.save_subscriber(1)

    class BadRequest(Exception):
        pass

    calls = []

    async def send(chat_id, text, **kw):
        calls.append((text, kw))
        if kw.get("parse_mode"):
            raise BadRequest("Can't parse entities")

    app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
    asyncio.run(main.broadcast(app, "<b>hello</b> &amp; bye"))

    assert len(calls) == 2
    assert calls[1] == ("hello & bye", {})


# ---------------------------------------------------------------
# pending-mode publication end to end
# ---------------------------------------------------------------

def test_publish_crypto_market_entry_is_active_immediately(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    monkeypatch.setattr(main, "BROADCAST_DELAY_SECONDS", 0)
    monkeypatch.setattr(main, "get_book_ticker", lambda s: {
        "bid": 99.9, "ask": 100.0, "spread": 0.1})
    db.ensure_ready()
    db.save_subscriber(1)
    app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    sig = sample_signal("BTCUSDT", "LONG", 100.0, 1.0,
                        "2026-12-08T10:00:00+00:00")
    sig["market"] = "CRYPTO"

    asyncio.run(main.publish_new_signals(app, [sig], "CRYPTO"))

    text = app.bot.send_message.call_args.kwargs["text"]
    assert "CRYPTO PAPER MARKET ENTRY" in text
    assert "PENDING ENTRY" not in text and "ENTRY ACTIVE" in text
    row = st.get_open_signals()[0]
    assert row["status"] == "ACTIVE" and row["entry_mode"] == "MARKET"
    assert row["entry"] == 100.0           # simulated ask
    d = st.get_dashboard()
    assert d["pending"] == 0 and d["activated"] == 1


# ---------------------------------------------------------------
# historical compatibility and the read-only audit
# ---------------------------------------------------------------

def test_dashboard_on_legacy_event_price_database(tmp_db):
    build_legacy_db(tmp_db, events_sql=EVENT_PRICE_EVENTS, with_open=True,
                    event_prices=EVENT_PRICES)
    db.migrate(tmp_db)

    d = st.get_dashboard()

    assert d["reconciles"] and d["published"] >= 3
    assert d["full_wins"] == 1 and d["break_even"] == 1   # k1 TP3, k2 TP1+SL
    assert d["stop_losses"] == 0


def make_audit_db(path):
    con = sqlite3.connect(str(path))
    con.executescript("""
    CREATE TABLE tracked_signals (
        id INTEGER PRIMARY KEY, symbol TEXT, market TEXT, direction TEXT,
        entry REAL, stop_loss REAL, tp1 REAL, tp2 REAL, tp3 REAL,
        status TEXT, result TEXT, entry_mode TEXT, entry_time TEXT,
        exit_time TEXT, tp1_hit INTEGER DEFAULT 0, tp2_hit INTEGER DEFAULT 0,
        tp3_hit INTEGER DEFAULT 0, realized_r REAL, quality_score REAL,
        created_at TEXT);
    CREATE TABLE signal_events (
        id INTEGER PRIMARY KEY, signal_id INTEGER, event_type TEXT,
        event_time TEXT, event_price REAL);
    """)
    rows = [
        # 1: LEGACY row closed on SL with no ENTRY event -> category A
        (1, "SOLUSDT", "CRYPTO", "LONG", 60.81, 60.71, 61, 61.1, 61.2,
         "CLOSED", "SL", "LEGACY", "2026-12-01T10:00:00+00:00",
         "2026-12-01T10:30:00+00:00", 0, 0, 0, None, 85),
        # 2: assumed fill stopped after 1 minute -> category B
        (2, "BTCUSDT", "CRYPTO", "LONG", 100, 99, 102, 103, 104,
         "CLOSED", "SL", "MARKET", "2026-12-01T11:00:00+00:00",
         "2026-12-01T11:01:00+00:00", 0, 0, 0, -1.0, 80),
        # 3: stop after TP1 stored as full loss (old R model) -> category D
        (3, "ETHUSDT", "CRYPTO", "LONG", 100, 99, 102, 103, 104,
         "CLOSED", "SL", "MARKET", "2026-12-01T12:00:00+00:00",
         "2026-12-01T14:00:00+00:00", 1, 0, 0, -1.0, 80),
        # 4: expired but with a stop event -> category C
        (4, "XRPUSDT", "CRYPTO", "LONG", 1, 0.9, 1.2, 1.3, 1.4,
         "EXPIRED", "EXPIRED", "LEGACY", None, None, 0, 0, 0, None, 80),
        # 5: clean TP3 with an ENTRY event
        (5, "ADAUSDT", "CRYPTO", "LONG", 1, 0.9, 1.2, 1.3, 1.4,
         "CLOSED", "TP3", "LEGACY", "2026-12-02T10:00:00+00:00",
         "2026-12-02T11:00:00+00:00", 1, 1, 1, 3.0, 90),
    ]
    con.executemany(
        "INSERT INTO tracked_signals (id,symbol,market,direction,entry,"
        "stop_loss,tp1,tp2,tp3,status,result,entry_mode,entry_time,"
        "exit_time,tp1_hit,tp2_hit,tp3_hit,realized_r,quality_score) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.executemany(
        "INSERT INTO signal_events (signal_id,event_type,event_time,"
        "event_price) VALUES (?,?,?,?)",
        [(2, "ENTRY", "x", 100), (2, "SL", "x", 99),
         (4, "SL", "x", 0.9),
         (5, "ENTRY", "x", 1), (5, "TP3", "x", 1.4),
         (5, "TP3", "x", 1.4)])                 # duplicate event
    con.commit()
    con.close()


def test_audit_finds_the_documented_problems(tmp_path):
    path = tmp_path / "copy.db"
    make_audit_db(path)

    signals, events = audit.load(str(path))
    found = audit.audit(signals, events)

    assert [f["id"] for f in found["A_no_fill_evidence"]] == [1]
    assert [f["id"] for f in found["B_assumed_fill_quick_stop"]] == [2]
    assert [f["id"] for f in found["C_events_contradict_status"]] == [4]
    assert [f["id"] for f in found["D_old_r_model"]] == [3]
    assert [f["id"] for f in found["E_duplicate_events"]] == [5]

    report = audit.render(str(path), signals, events, found)
    assert "Without A (no fill evidence)" in report
    assert "Nothing was changed" in report
    assert "Proposed correction" in report


def test_audit_shows_effect_on_statistics(tmp_path):
    path = tmp_path / "copy.db"
    make_audit_db(path)
    signals, events = audit.load(str(path))
    found = audit.audit(signals, events)

    as_stored = st._summarise(signals, [])
    ids = {f["id"] for f in found["A_no_fill_evidence"]}
    fixed = st._summarise(
        [dict(s, status="EXPIRED", result="EXPIRED") if s["id"] in ids
         else s for s in signals], [])

    # rows 1, 2 and 3 are stored as stops
    assert as_stored["stop_losses"] == 3
    # removing row 1 (no fill evidence) -> not filled, never a loss
    assert fixed["stop_losses"] == 2 and fixed["not_filled"] == 2
    # row 3 keeps its stored -1R: the old-R-model fix is reported by
    # the audit (category D) but never applied silently
    assert as_stored["break_even"] == 0


def test_audit_is_strictly_read_only(tmp_path):
    path = tmp_path / "copy.db"
    make_audit_db(path)
    before = hashlib.sha256(Path(path).read_bytes()).hexdigest()

    audit.main([str(path), "--out", str(tmp_path / "report.md")])

    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == before
    assert (tmp_path / "report.md").exists()
    with pytest.raises(sqlite3.OperationalError):
        audit.open_read_only(str(path)).execute(
            "DELETE FROM tracked_signals")
    assert not list(tmp_path.glob("*-wal")) and \
        not list(tmp_path.glob("*-shm"))


def test_audit_works_on_the_event_price_layout(tmp_db):
    build_legacy_db(tmp_db, events_sql=EVENT_PRICE_EVENTS, with_open=True,
                    event_prices=EVENT_PRICES)

    signals, events = audit.load(str(tmp_db))

    assert len(signals) >= 3 and len(events) == 4
    assert "Historical trade audit" in audit.render(
        str(tmp_db), signals, events, audit.audit(signals, events))
