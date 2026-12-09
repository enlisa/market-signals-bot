"""
MARKET / PAPER_REFERENCE entries are active at publication; only LIMIT
entries wait (PENDING_ENTRY) and expire. The two are kept separate in the
database, tracker, notifications and performance.
"""
from datetime import datetime, timedelta, timezone

import pytest

import config
import db
import notifications as nt
import signal_tracker as st
from helpers import sample_signal

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
ENTRY, RISK = 100.0, 1.0


def iso(m):
    return (T0 + timedelta(minutes=m)).isoformat()


@pytest.fixture(autouse=True)
def setup(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_MODEL", "PENDING")
    monkeypatch.setattr(st, "utc_now", lambda: T0)
    for m in ("CRYPTO", "FOREX"):
        monkeypatch.setitem(config.COOLDOWN_MINUTES, m, 0)


def register(mode, direction="LONG", market="CRYPTO", symbol="BTCUSDT"):
    sig = sample_signal(symbol, direction, ENTRY, RISK, iso(0))
    sid, _ = st.register_signal_ex(
        sig, market, execution_price=ENTRY, entry_time=iso(0),
        entry_mode=mode)
    return sid


def row(sid):
    return next(r for r in st.get_open_signals() if r["id"] == sid) \
        if any(r["id"] == sid for r in st.get_open_signals()) \
        else dict(db.connect().execute(
            "SELECT * FROM tracked_signals WHERE id=?", (sid,)).fetchone())


def events(sid):
    con = db.connect()
    try:
        return [r[0] for r in con.execute(
            "SELECT event_type FROM signal_events WHERE signal_id=? "
            "ORDER BY id", (sid,))]
    finally:
        con.close()


def candle(sid, m, high, low, open_=None):
    return st.update_signal(sid, high=high, low=low, candle_time=iso(m),
                            open_price=open_)


# ---------------- MARKET / PAPER_REFERENCE: immediate ----------------

@pytest.mark.parametrize("mode,market", [
    ("MARKET", "CRYPTO"), ("PAPER_REFERENCE", "FOREX")])
def test_market_style_entries_are_active_immediately(mode, market):
    sid = register(mode, market=market,
                   symbol="BTCUSDT" if market == "CRYPTO" else "EUR/USD")
    r = row(sid)

    assert r["status"] == "ACTIVE" and r["entry_mode"] == mode
    assert r["entry_time"] is not None
    assert events(sid) == ["ENTRY"]


def test_market_entry_never_expires_and_stop_is_a_real_loss():
    sid = register("MARKET")

    # long after any validity window the position is still ACTIVE
    candle(sid, 600, 100.2, 99.7)
    assert row(sid)["status"] == "ACTIVE"
    assert st.expire_overdue(sid, now=T0 + timedelta(hours=9)) in ([], None)
    assert row(sid)["status"] == "ACTIVE"

    out = candle(sid, 601, 100.1, 98.5)
    assert [e["type"] for e in out] == ["STOP_LOSS"]
    assert row(sid)["result"] == "SL"


def test_market_short_entry_and_tp3():
    sid = register("MARKET", "SHORT")
    out = candle(sid, 1, 99.8, 95.5)

    assert "TP3" in [e["type"] for e in out]
    assert row(sid)["result"] == "TP3"


# ---------------- LIMIT: waits, expires, never a false loss ----------------

@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_limit_entry_is_pending_with_expiry(direction):
    sid = register("LIMIT", direction)
    r = row(sid)

    assert r["status"] == "PENDING_ENTRY" and r["entry_mode"] == "LIMIT"
    assert r["entry_time"] is None and r["expires_at"]
    assert events(sid) == []


def test_unfilled_limit_expires_without_loss():
    sid = register("LIMIT", "LONG")

    out = candle(sid, 1, 99.6, 99.2)        # entry never reached
    assert out == []
    out = candle(sid, 20, 99.6, 99.2)       # past deadline
    assert [e["type"] for e in out] == ["EXPIRED"]
    r = row(sid)
    assert r["status"] == "EXPIRED" and r["result"] == "EXPIRED"
    assert "STOP_LOSS" not in events(sid)
    d = st.get_dashboard()
    assert d["not_filled"] == 1 and d["stop_losses"] == 0


@pytest.mark.parametrize("direction,hi,lo", [
    ("LONG", 99.5, 98.5), ("SHORT", 101.5, 100.5)])
def test_limit_stop_touched_before_entry_is_not_a_loss(direction, hi, lo):
    sid = register("LIMIT", direction)

    out = candle(sid, 1, hi, lo)

    assert [e["type"] for e in out] == ["EXPIRED"]
    assert row(sid)["result"] == "EXPIRED"
    assert st.get_dashboard()["stop_losses"] == 0


def test_limit_fill_then_stop_is_a_real_loss():
    sid = register("LIMIT", "LONG")

    candle(sid, 1, 100.2, 99.7)             # entry reached
    assert row(sid)["status"] == "ACTIVE"
    out = candle(sid, 2, 100.1, 98.5)

    assert [e["type"] for e in out] == ["STOP_LOSS"]
    assert events(sid)[0] == "ENTRY"


def test_limit_restart_keeps_pending_and_deadline():
    sid = register("LIMIT")
    before = row(sid)["expires_at"]
    db.reset_ready_cache()

    assert row(sid)["status"] == "PENDING_ENTRY"
    assert row(sid)["expires_at"] == before


def test_emergency_switch_makes_limit_immediate(monkeypatch):
    monkeypatch.setattr(config, "ENTRY_MODEL", "IMMEDIATE")

    assert row(register("LIMIT"))["status"] == "ACTIVE"


def test_invalid_entry_mode_rejected():
    with pytest.raises(ValueError):
        register("STOP_MARKET")


# ---------------- notifications ----------------

def signal_dict(mode):
    sig = sample_signal("BTCUSDT", "LONG", ENTRY, RISK)
    sig.update({"market": "CRYPTO", "rsi": 50, "entry_mode": mode})
    return sig


def test_notifications_keep_models_apart():
    market = nt.format_signal_message(signal_dict("MARKET"), "CRYPTO")
    limit = nt.format_signal_message(signal_dict("LIMIT"), "CRYPTO")

    assert "CRYPTO PAPER MARKET ENTRY" in market
    assert "ENTRY ACTIVE" in market and "PENDING" not in market
    assert "SIGNAL PUBLISHED — PENDING ENTRY" in limit
    assert "Position: PENDING" in limit
    assert "ENTRY ACTIVE" not in limit


# ---------------- performance separation ----------------

def test_dashboard_separates_entry_models():
    m = register("MARKET", symbol="BTCUSDT")
    candle(m, 1, 100.2, 98.5)                          # real loss
    lim = register("LIMIT", symbol="ETHUSDT")
    candle(lim, 20, 99.6, 99.2)                        # unfilled
    register("LIMIT", symbol="SOLUSDT")                # pending

    d = st.get_dashboard()
    models = d["entry_models"]

    assert models["MARKET"]["stop_losses"] == 1
    assert models["LIMIT"]["published"] == 2
    assert models["LIMIT"]["not_filled"] == 1
    assert models["LIMIT"]["stop_losses"] == 0
    assert d["reconciles"]
    assert st.get_dashboard(entry_mode="LIMIT")["published"] == 2
    assert st.get_dashboard(entry_mode="MARKET")["published"] == 1
    text = nt.format_dashboard_message("ALL MARKETS", d)
    assert "Entry models (kept separate)" in text and len(text) < 4096


def test_legacy_rows_without_entry_mode_are_reported_as_legacy():
    sid = register("MARKET")
    con = db.connect()
    con.execute("UPDATE tracked_signals SET entry_mode=NULL WHERE id=?",
                (sid,))
    con.close()

    assert "LEGACY" in st.get_dashboard()["entry_models"]
