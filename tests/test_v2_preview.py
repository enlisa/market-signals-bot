"""
V2 PREVIEW switch (PUBLISH_MODE=V1E1_PREVIEW), Test only, PAPER ONLY.

Temporary databases and fake Telegram objects only: no network, no real
message. What is proven: V1 sends nothing in this mode while its paper
signal is still registered and tracked; the V2 gate (E1 filter, freshness,
validity, daily cap, kill switch, invalid signals) decides once per signal;
the default (V1) behaviour is unchanged.
"""
import asyncio
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

import config
import db
import outbox_15m as ob
import preview_v2 as pv
import signal_engine_15m as eng
import signal_tracker as st
from test_m15_outbox import (App, FakeBot, FIRST_SCAN, QUOTE, bot,  # noqa
                             clean_engine, register, signal_status, sql)
from test_m15_strategy import crafted, with_crafted

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.pending_model


def prepared_of(monkeypatch):
    result = register(monkeypatch)

    return result["signal_id"], result["prepared"]


# ---------------------------------------------------------------- config

def test_default_mode_is_v1_and_unknown_values_fall_back(tmp_path):
    def mode(value):
        env = {"PATH": "/usr/bin:/bin"}

        if value is not None:
            env["PUBLISH_MODE"] = value

        code = "import config; print(config.PUBLISH_MODE)"
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             env=env, capture_output=True, text=True)

        return out.stdout.strip()

    assert mode(None) == "V1"
    assert mode("v1e1_preview") == "V1E1_PREVIEW"
    assert mode("V2_PREVIEW") == "V1"          # the old name is not a mode
    assert mode("V2PREVIEW") == "V1"          # a typo never changes V1
    assert mode("") == "V1"


# ------------------------------------------------- V1 suppression, only

def test_suppress_touches_only_the_notification(monkeypatch, tmp_db):
    sid, _ = prepared_of(monkeypatch)
    before = sql(tmp_db, "SELECT * FROM tracked_signals WHERE id = ?",
                 (sid,))[0]
    assert ob.get(sid)["state"] == ob.QUEUED

    assert ob.suppress(sid) == 1
    row = ob.get(sid)
    assert row["state"] == ob.SUPPRESSED
    assert row["reason"] == ob.REASON_V1_DISABLED
    after = sql(tmp_db, "SELECT * FROM tracked_signals WHERE id = ?",
                (sid,))[0]
    assert after == before                  # the signal is not changed
    assert after["status"] == "PENDING_ENTRY"
    assert ob.suppress(sid) == 0            # idempotent


def test_a_suppressed_signal_is_never_recovered_or_claimed(
        monkeypatch, tmp_db):
    sid, _ = prepared_of(monkeypatch)
    ob.suppress(sid)
    later = FIRST_SCAN + pd.Timedelta(minutes=5)

    assert ob.recover(now=later) == []
    status, row = ob.claim(sid, [11], later)
    assert status == "not_queued"
    assert ob.deliveries(sid) == []


# --------------------------------------------------------------- gate

def test_valid_signal_is_sent_once_and_stored(monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    verdict = pv.decide(sid, prepared, "CRYPTO", FIRST_SCAN)

    assert verdict["decision"] == pv.SEND, verdict
    assert verdict["reasons"] == []
    assert verdict["text"].startswith("🧪 <b>V1-E1 PREVIEW – PAPER ONLY</b>")
    assert "15M SIGNAL" in verdict["text"]          # V1 format kept
    assert len(verdict["text"]) <= pv.MAX_MESSAGE_LENGTH
    again = pv.decide(sid, prepared, "CRYPTO", FIRST_SCAN)
    assert again["decision"] == pv.DUPLICATE and again["text"] is None
    rows = sql(tmp_db, "SELECT * FROM v2_preview")
    assert len(rows) == 1 and rows[0]["decision"] == pv.SEND


def test_e1_cost_filter_blocks_expensive_signals(monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    entry, risk = float(prepared["entry"]), float(prepared["risk_distance"])
    # cost/risk = 2 x fee x entry / risk ; push it just above 0.25
    monkeypatch.setattr(config, "CRYPTO_FEE_RATE", 0.2501 * risk
                        / (2 * entry))
    verdict = pv.decide(sid, prepared, "CRYPTO", FIRST_SCAN)
    assert verdict["decision"] == pv.SILENT
    assert any("cost/risk" in r for r in verdict["reasons"])


def test_e1_cost_filter_boundary_is_inclusive(monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    entry, risk = float(prepared["entry"]), float(prepared["risk_distance"])
    monkeypatch.setattr(config, "CRYPTO_FEE_RATE", 0.25 * risk
                        / (2 * entry))
    assert pv.decide(sid, prepared, "CRYPTO", FIRST_SCAN)["decision"] \
        == pv.SEND


def test_stale_and_expired_signals_stay_silent(monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    stale = pv.decide(sid, prepared, "CRYPTO",
                      FIRST_SCAN + pd.Timedelta(seconds=121))
    assert stale["decision"] == pv.SILENT
    assert "signal is stale" in stale["reasons"]


def test_expired_validity_is_blocked(monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    late = pd.Timestamp(prepared["valid_until"]) + pd.Timedelta(seconds=1)
    verdict = pv.decide(sid, prepared, "CRYPTO", late)
    assert verdict["decision"] == pv.SILENT
    assert "signal validity has passed" in verdict["reasons"]


def test_invalid_signals_are_blocked(monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    bad = dict(prepared, tp2=float(prepared["tp2"]) * 1.01)
    verdict = pv.decide(sid, bad, "CRYPTO", FIRST_SCAN)
    assert verdict["decision"] == pv.SILENT
    assert any("tp2" in r for r in verdict["reasons"])

    broken = dict(prepared)
    del broken["entry"]
    verdict = pv.decide(sid + 1, broken, "CRYPTO", FIRST_SCAN)
    assert verdict["decision"] == pv.SILENT
    assert any("unreadable" in r for r in verdict["reasons"])


def test_only_validated_crypto_symbols(monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    forex = pv.decide(sid, prepared, "FOREX", FIRST_SCAN)
    assert forex["decision"] == pv.SILENT
    assert any("market" in r for r in forex["reasons"])

    other = pv.decide(sid + 1, dict(prepared, symbol="DOGEUSDT"), "CRYPTO",
                      FIRST_SCAN)
    assert other["decision"] == pv.SILENT
    assert any("not a validated" in r for r in other["reasons"])


def test_daily_cap_and_new_day(monkeypatch, tmp_db):
    monkeypatch.setattr(config, "V2_PREVIEW_MAX_PER_DAY", 2)
    _, prepared = prepared_of(monkeypatch)
    outcomes = [pv.decide(n, prepared, "CRYPTO", FIRST_SCAN)
                for n in (101, 102, 103)]
    assert [o["decision"] for o in outcomes] == [pv.SEND, pv.SEND, pv.SILENT]
    assert "daily cap reached" in outcomes[2]["reasons"]
    # silent decisions do not count towards the cap
    next_day = FIRST_SCAN + pd.Timedelta(days=1)
    shifted = dict(prepared, time=next_day.isoformat(),
                   valid_until=(next_day + pd.Timedelta(minutes=15))
                   .isoformat())
    assert pv.decide(104, shifted, "CRYPTO", next_day)["decision"] == pv.SEND


def test_zero_cap_silences_everything(monkeypatch, tmp_db):
    monkeypatch.setattr(config, "V2_PREVIEW_MAX_PER_DAY", 0)
    _, prepared = prepared_of(monkeypatch)
    assert pv.decide(1, prepared, "CRYPTO", FIRST_SCAN)["decision"] \
        == pv.SILENT


def test_kill_switch_database_and_environment(monkeypatch, tmp_db):
    _, prepared = prepared_of(monkeypatch)
    assert pv.stand_down_active() is False

    pv.set_stand_down(True)
    assert pv.stand_down_active() is True
    verdict = pv.decide(1, prepared, "CRYPTO", FIRST_SCAN)
    assert verdict["decision"] == pv.SILENT
    assert "stand-down switch is on" in verdict["reasons"]

    pv.set_stand_down(False)
    assert pv.stand_down_active() is False
    assert pv.decide(2, prepared, "CRYPTO", FIRST_SCAN)["decision"] == pv.SEND

    monkeypatch.setattr(config, "V2_PREVIEW_STAND_DOWN", True)
    assert pv.decide(3, prepared, "CRYPTO", FIRST_SCAN)["decision"] \
        == pv.SILENT


def test_unreadable_kill_switch_state_means_on(monkeypatch, tmp_db):
    def broken(*a, **k):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(db, "ensure_ready", broken)
    assert pv.stand_down_active() is True


def test_failed_validation_status_never_publishes():
    signal = pv.v2_signal({
        "symbol": "BTCUSDT", "direction": "LONG", "entry": 100.0,
        "stop_loss": 99.0, "tp1": 102.0, "tp2": 103.0, "tp3": 104.0,
        "risk_distance": 1.0, "time": "2026-12-08T10:16:10+00:00",
        "valid_until": "2026-12-08T10:30:00+00:00"})
    now = pd.Timestamp("2026-12-08T10:16:20+00:00")
    from research_v2 import telegram_v2 as v2
    ok = v2.gate(signal, now, 0, pv.policy())
    assert ok.publish, ok.reasons
    fail = v2.gate(signal, now, 0, v2.Policy(validation_status="FAIL",
                                             preview=True))
    assert not fail.publish
    strict = v2.gate(signal, now, 0, v2.Policy())      # default unchanged
    assert not strict.publish


# ---------------------------------------------------- deliveries

def test_deliveries_are_at_most_once_per_chat(monkeypatch, tmp_db):
    assert pv.claim_deliveries(5, [11, 12]) == [11, 12]
    assert pv.begin_delivery(5, 11) is True
    assert pv.begin_delivery(5, 11) is False          # never twice
    assert pv.claim_deliveries(5, [11, 12, 13]) == [12, 13]
    pv.end_delivery(5, 11, pv.D_SENT)
    rows = {r["chat_id"]: r["state"] for r in
            sql(tmp_db, "SELECT chat_id, state FROM v2_preview_deliveries")}
    assert rows[11] == pv.D_SENT and rows[12] == pv.D_PENDING


# ------------------------------------------- the whole flow in main.py

def run_flow(bot, monkeypatch, mode, fake, subscribers=(11, 12)):
    monkeypatch.setenv("M15_SIGNAL_CARD", "0")
    monkeypatch.setattr(config, "PUBLISH_MODE", mode)
    monkeypatch.setattr(config, "STRATEGY_MODE", "M15_ONLY")
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), FIRST_SCAN)
    monkeypatch.setattr(st, "utc_now", lambda: FIRST_SCAN.to_pydatetime())
    import publish_15m
    monkeypatch.setattr(publish_15m, "crypto_quote", QUOTE)
    monkeypatch.setattr(pd.Timestamp, "now",
                        classmethod(lambda cls, tz=None: FIRST_SCAN))
    monkeypatch.setattr(bot, "get_subscribers", lambda: list(subscribers))
    monkeypatch.setattr(bot, "BROADCAST_DELAY_SECONDS", 0)
    broadcast = []
    monkeypatch.setattr(bot, "broadcast", lambda *a, **k: broadcast.append(a))

    async def go():
        await bot.publish_new_signals(App(fake), [signal], "CRYPTO")

    asyncio.run(go())

    return broadcast


def test_v1_mode_is_unchanged(bot, monkeypatch, tmp_db):
    fake = FakeBot()
    run_flow(bot, monkeypatch, "V1", fake)
    assert [c["chat_id"] for c in fake.calls] == [11, 12]
    assert "V2 PREVIEW" not in fake.calls[0]["text"]
    sid = sql(tmp_db, "SELECT id FROM tracked_signals")[0]["id"]
    assert ob.get(sid)["state"] == ob.SENT
    assert sql(tmp_db, "SELECT * FROM v2_preview") == []


def test_preview_mode_v1_is_silent_and_v2_sends_once(
        bot, monkeypatch, tmp_db):
    fake = FakeBot()
    broadcast = run_flow(bot, monkeypatch, "V1E1_PREVIEW", fake)

    assert broadcast == []
    # exactly one message per subscriber, and it is the labelled preview
    assert [c["chat_id"] for c in fake.calls] == [11, 12]
    for call in fake.calls:
        assert call["text"].startswith("🧪 <b>V1-E1 PREVIEW – PAPER ONLY</b>")
        assert call["parse_mode"] == "HTML"
    sid = sql(tmp_db, "SELECT id FROM tracked_signals")[0]["id"]
    assert ob.get(sid)["state"] == ob.SUPPRESSED      # V1: no notification
    assert ob.deliveries(sid) == []
    sig = signal_status(tmp_db, sid)
    assert sig["status"] == "PENDING_ENTRY"           # still tracked
    assert sql(tmp_db, "SELECT decision FROM v2_preview")[0]["decision"] \
        == pv.SEND


def test_preview_mode_silent_signal_sends_nothing_but_is_still_tracked(
        bot, monkeypatch, tmp_db):
    monkeypatch.setattr(config, "V2_PREVIEW_STAND_DOWN", True)
    fake = FakeBot()
    run_flow(bot, monkeypatch, "V1E1_PREVIEW", fake)

    assert fake.calls == []                           # nothing at all
    sid = sql(tmp_db, "SELECT id FROM tracked_signals")[0]["id"]
    assert signal_status(tmp_db, sid)["status"] == "PENDING_ENTRY"
    row = sql(tmp_db, "SELECT * FROM v2_preview")[0]
    assert row["decision"] == pv.SILENT
    assert "stand-down switch is on" in json.loads(row["reasons"])


def test_preview_unknown_outcome_is_not_retried(bot, monkeypatch, tmp_db):
    from test_m15_outbox import named

    fake = FakeBot(named("TimedOut", "timed out"))
    run_flow(bot, monkeypatch, "V1E1_PREVIEW", fake, subscribers=(11,))
    assert len(fake.calls) == 1                       # no duplicate
    state = sql(tmp_db, "SELECT state FROM v2_preview_deliveries")[0]
    assert state["state"] == pv.D_UNKNOWN


def test_outbox_job_never_resends_v1_in_preview_mode(
        bot, monkeypatch, tmp_db):
    sid, _ = prepared_of(monkeypatch)
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1E1_PREVIEW")
    monkeypatch.setattr(bot, "get_subscribers", lambda: [11])
    monkeypatch.setattr(st, "utc_now", lambda: (
        FIRST_SCAN + pd.Timedelta(minutes=1)).to_pydatetime())
    fake = FakeBot()

    class Context:
        application = App(fake)

    asyncio.run(bot.m15_outbox_job(Context()))

    assert fake.calls == []
    assert ob.get(sid)["state"] == ob.SUPPRESSED
    assert signal_status(tmp_db, sid)["status"] == "PENDING_ENTRY"


def event_of(sid, kind="STOP_LOSS"):
    return {"type": kind, "signal": {"id": sid, "symbol": "BTCUSDT",
                                     "market": "CRYPTO"}}


def seed_preview(signal_id, decision, deliveries=()):
    db.ensure_ready()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO v2_preview (signal_id, symbol, day, decision, "
            "reasons, decided_at, source) VALUES (?, 'BTCUSDT', "
            "'2026-12-08', ?, '[]', 'x', ?)", (signal_id, decision,
                                                pv.SOURCE))
        for chat_id, state in deliveries:
            conn.execute(
                "INSERT INTO v2_preview_deliveries (signal_id, chat_id, "
                "state, updated_at) VALUES (?, ?, ?, 'x')",
                (signal_id, chat_id, state))


def test_followups_only_to_chats_with_a_confirmed_sent(
        bot, monkeypatch, tmp_db):
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1E1_PREVIEW")
    monkeypatch.setattr(bot, "format_event", lambda e: "EVENT %s" % e["type"])
    monkeypatch.setattr(bot, "BROADCAST_DELAY_SECONDS", 0)
    monkeypatch.setattr(bot.NOTIFICATION_GUARD, "filter_new", lambda e: e)
    # 1: only chat 11 confirmed. 2: nothing confirmed. 3: SILENT decision.
    seed_preview(1, pv.SEND, [(11, pv.D_SENT), (12, pv.D_UNKNOWN),
                              (13, pv.D_FAILED), (14, pv.D_BLOCKED),
                              (15, pv.D_PENDING), (16, pv.D_SENDING)])
    seed_preview(2, pv.SEND, [(11, pv.D_UNKNOWN), (12, pv.D_PENDING)])
    seed_preview(3, pv.SILENT, [(11, pv.D_SENT)])       # impossible, but
    fake = FakeBot()

    asyncio.run(bot.broadcast_events(
        App(fake), [event_of(1), event_of(2), event_of(3),
                    event_of(4, "TP3")]))

    assert [c["chat_id"] for c in fake.calls] == [11]
    assert fake.calls[0]["text"].startswith(
        "🧪 <b>V1-E1 PREVIEW – PAPER ONLY</b>")
    assert fake.calls[0]["text"].endswith("EVENT STOP_LOSS")
    assert pv.sent_chats(1) == [11] and pv.was_sent(1) is True
    assert pv.was_sent(2) is False and pv.was_sent(3) is False
    assert pv.was_sent(4) is False


def test_v1_mode_events_use_the_unchanged_broadcast(
        bot, monkeypatch, tmp_db):
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1")
    monkeypatch.setattr(bot, "format_event", lambda e: "EVENT %s" % e["type"])
    monkeypatch.setattr(bot.NOTIFICATION_GUARD, "filter_new", lambda e: e)
    sent = []

    async def fake_broadcast(application, message):
        sent.append(message)

    monkeypatch.setattr(bot, "broadcast", fake_broadcast)
    asyncio.run(bot.broadcast_events(None, [event_of(2)]))
    assert sent == ["EVENT STOP_LOSS"]


def test_every_v1_sender_is_closed_in_preview_mode(bot, monkeypatch, tmp_db):
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1E1_PREVIEW")
    monkeypatch.setattr(bot, "get_subscribers", lambda: [11])
    fake = FakeBot()

    asyncio.run(bot.broadcast(App(fake), "legacy or event text"))
    assert fake.calls == []

    sid, _ = prepared_of(monkeypatch)
    result = asyncio.run(bot.deliver_m15_signal(App(fake), sid, "CRYPTO"))
    assert fake.calls == [] and result["status"] == "suppressed"
    assert ob.get(sid)["state"] == ob.SUPPRESSED
    assert ob.deliveries(sid) == []


def test_source_is_named_in_the_message_and_in_the_database(
        monkeypatch, tmp_db):
    sid, prepared = prepared_of(monkeypatch)
    verdict = pv.decide(sid, prepared, "CRYPTO", FIRST_SCAN)
    text = verdict["text"]
    assert "V1-E1 PREVIEW – PAPER ONLY" in text
    assert "V1 signal (M15_ONLY_V1)" in text
    assert "pre-registered filter E1" in text
    assert "Not a V2 signal" in text
    assert sql(tmp_db, "SELECT source FROM v2_preview")[0]["source"] \
        == "V1:M15_ONLY_V1+E1<=0.25"
    assert "generated by v2" not in text.lower()


# ------------------------------------------------ kill switch command

class Msg:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **k):
        self.replies.append(text)


def command(bot, monkeypatch, arg, user=1, admins=(1,), message=True):
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset(admins))
    msg = Msg()
    update = type("U", (), {
        "message": msg if message else None,
        "effective_user": type("P", (), {"id": user})(),
        "effective_chat": type("C", (), {"id": user, "type": "private"})(),
    })()
    ctx = type("X", (), {"args": [arg] if arg else []})()
    asyncio.run(bot.v1e1preview_command(update, ctx))

    return msg.replies


REFUSAL = "This command is restricted to the administrator."


def test_v1e1preview_admin_status_and_toggle(bot, monkeypatch, tmp_db):
    assert "V1-E1 PREVIEW – PAPER ONLY" in command(bot, monkeypatch, None)[0]
    assert "Kill switch: off" in command(bot, monkeypatch, "status")[0]
    assert "Kill switch: ON" in command(bot, monkeypatch, "off")[0]
    assert pv.stand_down_active() is True
    assert "Kill switch: ON" in command(bot, monkeypatch, "status")[0]
    assert "Kill switch: off" in command(bot, monkeypatch, "on")[0]
    assert pv.stand_down_active() is False
    # an unknown argument is a plain status and changes nothing
    assert "Kill switch: off" in command(bot, monkeypatch, "banana")[0]


def test_v1e1preview_refuses_a_non_admin_with_the_standard_text(
        bot, monkeypatch, tmp_db):
    assert command(bot, monkeypatch, "off", user=2) == [REFUSAL]
    assert pv.stand_down_active() is False          # nothing changed
    assert command(bot, monkeypatch, "status", user=2) == [REFUSAL]


def test_v1e1preview_fails_closed_without_configured_admin(
        bot, monkeypatch, tmp_db):
    assert command(bot, monkeypatch, "off", admins=()) == [REFUSAL]
    assert pv.stand_down_active() is False


def test_v1e1preview_ignores_an_update_without_message(
        bot, monkeypatch, tmp_db):
    # An edited command has no update.message: no exception, no change.
    assert command(bot, monkeypatch, "off", message=False) == []
    assert pv.stand_down_active() is False


def test_v1e1preview_logs_outcome_without_any_id(
        bot, monkeypatch, tmp_db, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="MarketScope")
    command(bot, monkeypatch, "off", user=987654321, admins=(555111222,))
    command(bot, monkeypatch, "status", user=555111222,
            admins=(555111222,))
    text = "\n".join(r.getMessage() for r in caplog.records
                     if r.getMessage().startswith("v1e1preview"))
    assert "v1e1preview: received action=off" in text
    assert "v1e1preview: authorized=no" in text
    assert "v1e1preview: replied=yes (refused)" in text
    assert "v1e1preview: received action=status" in text
    assert "v1e1preview: authorized=yes" in text
    assert "v1e1preview: replied=yes" in text
    for secret in ("987654321", "555111222", "restricted", "PAPER"):
        assert secret not in text


def test_v1e1preview_reply_failure_is_logged_not_raised(
        bot, monkeypatch, tmp_db, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="MarketScope")
    monkeypatch.setattr(config, "ADMIN_CHAT_IDS", frozenset({1}))

    class Broken:
        async def reply_text(self, *a, **k):
            raise RuntimeError("boom with secret-looking text")

    update = type("U", (), {
        "message": Broken(),
        "effective_user": type("P", (), {"id": 1})(),
        "effective_chat": type("C", (), {"id": 1, "type": "private"})(),
    })()
    ctx = type("X", (), {"args": []})()
    asyncio.run(bot.v1e1preview_command(update, ctx))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "reply could not be sent (RuntimeError)" in text
    assert "replied=no" in text
    assert "secret-looking" not in text


def test_command_registered_only_in_preview_mode():
    src = (ROOT / "main.py").read_text()
    assert "if preview_v2.active():" in src
    assert src.index("if preview_v2.active():\n        # Kill switch") \
        < src.index('CommandHandler("v1e1preview"')


# --------------------------------------------- safety of the module

def test_preview_module_has_no_trading_and_no_new_sender():
    text = (ROOT / "preview_v2.py").read_text()
    for banned in ("create_order", "place_order", "send_message(",
                   "send_photo(", "requests", "httpx", "api_key"):
        assert banned not in text, banned


# ------------------------------------- extra checks found by mutation

def test_silent_decisions_do_not_use_up_the_daily_cap(monkeypatch, tmp_db):
    monkeypatch.setattr(config, "V2_PREVIEW_MAX_PER_DAY", 2)
    _, prepared = prepared_of(monkeypatch)
    bad = dict(prepared, tp2=float(prepared["tp2"]) * 1.01)

    assert pv.decide(201, bad, "CRYPTO", FIRST_SCAN)["decision"] == pv.SILENT
    assert pv.decide(202, bad, "CRYPTO", FIRST_SCAN)["decision"] == pv.SILENT
    assert pv.decide(203, prepared, "CRYPTO", FIRST_SCAN)["decision"] \
        == pv.SEND
    assert pv.decide(204, prepared, "CRYPTO", FIRST_SCAN)["decision"] \
        == pv.SEND
    assert pv.decide(205, prepared, "CRYPTO", FIRST_SCAN)["decision"] \
        == pv.SILENT


def test_suppress_one_signal_leaves_the_others_queued(monkeypatch, tmp_db):
    first = register(monkeypatch)["signal_id"]
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO m15_outbox (signal_id, market, symbol, state, "
            "payload, deadline, not_after, min_reaction_seconds, queued_at) "
            "VALUES (?, 'CRYPTO', 'ETHUSDT', 'QUEUED', '{}', 'd', 'n', 120, "
            "'q')", (first + 1,))

    assert ob.suppress(first + 1) == 1            # not the id-1 row
    assert ob.get(first)["state"] == ob.QUEUED
    assert ob.get(first + 1)["state"] == ob.SUPPRESSED
    assert ob.suppress() == 1                      # without id: all QUEUED
    assert ob.get(first)["state"] == ob.SUPPRESSED


# ----------------- V1 outbox states when V1E1_PREVIEW is switched on

def make_outbox(tmp_db, signal_id, state, deliveries=(), queued_at=None):
    db.ensure_ready()
    old = "2026-12-08T09:00:00+00:00" if queued_at is None else queued_at
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO m15_outbox (signal_id, market, symbol, state, "
            "payload, deadline, not_after, min_reaction_seconds, queued_at, "
            "updated_at) VALUES (?, 'CRYPTO', 'BTCUSDT', ?, '{}', "
            "'2026-12-08T10:30:00+00:00', '2026-12-08T10:18:00+00:00', 120, "
            "?, ?)", (signal_id, state, old, old))
        for chat_id, dstate in deliveries:
            conn.execute(
                "INSERT INTO m15_outbox_deliveries (signal_id, chat_id, "
                "state, updated_at) VALUES (?, ?, ?, ?)",
                (signal_id, chat_id, dstate, old))


def test_existing_outbox_states_never_send_after_switch_on(
        bot, monkeypatch, tmp_db):
    """QUEUED, SENDING (with PENDING and stale SENDING deliveries),
    UNKNOWN and SENT rows exist when the mode is switched on."""
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1E1_PREVIEW")
    monkeypatch.setattr(bot, "get_subscribers", lambda: [11, 12])
    monkeypatch.setattr(st, "utc_now", lambda: (
        FIRST_SCAN + pd.Timedelta(minutes=1)).to_pydatetime())
    make_outbox(tmp_db, 1, ob.QUEUED)
    make_outbox(tmp_db, 2, ob.SENDING, [(11, "SENT"), (12, "PENDING")])
    make_outbox(tmp_db, 3, ob.SENDING, [(11, "SENDING")])
    make_outbox(tmp_db, 4, ob.UNKNOWN)
    make_outbox(tmp_db, 5, ob.SENT, [(11, "SENT"), (12, "SENT")])
    before = {r["signal_id"]: (r["state"], r["reason"]) for r in sql(
        tmp_db, "SELECT * FROM m15_outbox")}
    deliveries_before = sql(
        tmp_db, "SELECT signal_id, chat_id, state FROM "
        "m15_outbox_deliveries ORDER BY id")
    fake = FakeBot()

    class Context:
        application = App(fake)

    for _ in range(3):                       # the job runs repeatedly
        asyncio.run(bot.m15_outbox_job(Context()))

    assert fake.calls == []                  # NOTHING was sent
    after = {r["signal_id"]: r["state"] for r in sql(
        tmp_db, "SELECT * FROM m15_outbox")}
    assert after[1] == ob.SUPPRESSED         # QUEUED: closed
    assert after[2] == ob.SENDING            # untouched, never resent
    assert after[3] == ob.SENDING
    assert after[4] == ob.UNKNOWN            # history kept
    assert after[5] == ob.SENT               # history kept
    assert sql(tmp_db, "SELECT signal_id, chat_id, state FROM "
               "m15_outbox_deliveries ORDER BY id") == deliveries_before
    assert before[4] == (ob.UNKNOWN, None)


def test_switching_back_to_v1_does_not_resend_suppressed_signals(
        bot, monkeypatch, tmp_db):
    sid, _ = prepared_of(monkeypatch)
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1E1_PREVIEW")
    monkeypatch.setattr(bot, "get_subscribers", lambda: [11])
    fake = FakeBot()

    class Context:
        application = App(fake)

    asyncio.run(bot.m15_outbox_job(Context()))
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1")       # rollback
    monkeypatch.setattr(st, "utc_now", lambda: (
        FIRST_SCAN + pd.Timedelta(minutes=1)).to_pydatetime())
    asyncio.run(bot.m15_outbox_job(Context()))

    assert fake.calls == []
    assert ob.get(sid)["state"] == ob.SUPPRESSED


# ------------- forward sample: V1 behaviour identical in both modes

def snapshot(tmp_db):
    ignore = {"id", "decided_at", "updated_at"}       # wall-clock bookkeeping only
    out = {}
    for table in ("tracked_signals", "signal_events", "m15_decisions"):
        out[table] = [
            {k: v for k, v in r.items() if k not in ignore}
            for r in sql(tmp_db, "SELECT * FROM %s ORDER BY id" % table)]

    return out


def test_forward_sample_is_identical_with_and_without_preview(
        bot, monkeypatch, tmp_path):
    results = {}

    for mode in ("V1", "V1E1_PREVIEW"):
        path = tmp_path / mode / "signals.db"
        monkeypatch.setenv("DATABASE_PATH", str(path))
        db.reset_ready_cache()
        eng.reset_state()
        run_flow(bot, monkeypatch, mode, FakeBot())
        results[mode] = snapshot(path)

    assert results["V1"]["tracked_signals"]            # a real signal
    for table in results["V1"]:
        a, b = results["V1"][table], results["V1E1_PREVIEW"][table]
        for x, y in zip(a, b):
            for k in x:
                assert x[k] == y[k], (table, k, x[k], y[k])
    assert results["V1"] == results["V1E1_PREVIEW"]      # byte-for-byte rows


def test_weekly_export_is_identical_with_and_without_preview(
        bot, monkeypatch, tmp_path):
    import export_service as ex
    import zipfile

    sums = {}

    for mode in ("V1", "V1E1_PREVIEW"):
        path = tmp_path / mode / "signals.db"
        monkeypatch.setenv("DATABASE_PATH", str(path))
        db.reset_ready_cache()
        eng.reset_state()
        run_flow(bot, monkeypatch, mode, FakeBot())
        out = tmp_path / ("out_" + mode)
        out.mkdir()
        info = ex.export_signals_zip(
            str(path), out, now=pd.Timestamp(
                "2026-12-27T19:00:00+00:00").to_pydatetime())
        zpath = info if isinstance(info, (str, Path)) else \
            info.get("path") or info.get("zip_path")
        with zipfile.ZipFile(zpath) as z:
            sums[mode] = {
                n: z.read(n) for n in z.namelist() if n.endswith(".csv")}
            names = sorted(z.namelist())
        sums[mode + "_names"] = names

    assert sums["V1_names"] == sums["V1E1_PREVIEW_names"]
    assert set(sums["V1"]) == {"tracked_signals.csv", "signal_events.csv"}
    assert sums["V1"] == sums["V1E1_PREVIEW"]


def test_preview_module_never_touches_the_forward_sample_tables():
    text = (ROOT / "preview_v2.py").read_text()
    for table in ("tracked_signals", "signal_events", "m15_decisions"):
        assert table not in text, table
    assert "UPDATE m15_outbox" not in text   # only outbox_15m.suppress


# ---- follow-ups of V1 signals that were SENT before the switch (option A)

LEGACY_HEAD = "🧪 <b>V1-E1 PREVIEW – PAPER ONLY</b>\nFollow-up of a V1 signal"


def follow_up(bot, monkeypatch, events, subscribers=(11, 12, 13)):
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1E1_PREVIEW")
    monkeypatch.setattr(bot, "format_event", lambda e: "EVENT %s" % e["type"])
    monkeypatch.setattr(bot, "BROADCAST_DELAY_SECONDS", 0)
    monkeypatch.setattr(bot.NOTIFICATION_GUARD, "filter_new", lambda e: e)
    fake = FakeBot()
    asyncio.run(bot.broadcast_events(App(fake), events))

    return fake


def test_legacy_followup_goes_only_to_chats_with_a_v1_sent(
        bot, monkeypatch, tmp_db):
    make_outbox(tmp_db, 7, ob.SENT, [(11, "SENT"), (12, "UNKNOWN"),
                                     (13, "FAILED"), (14, "BLOCKED"),
                                     (15, "PENDING"), (16, "SENDING")])
    fake = follow_up(bot, monkeypatch, [event_of(7, "TP2")])

    assert [c["chat_id"] for c in fake.calls] == [11]
    text = fake.calls[0]["text"]
    assert text.startswith(LEGACY_HEAD)
    assert "sent before the switch" in text
    assert text.endswith("EVENT TP2")
    assert "Not a V1-E1 preview signal" in text


def test_legacy_followup_partial_delivery_row_still_counts_sent_chats(
        bot, monkeypatch, tmp_db):
    # the process stopped while this V1 signal was being delivered
    make_outbox(tmp_db, 8, ob.SENDING, [(11, "SENT"), (12, "PENDING")])
    fake = follow_up(bot, monkeypatch, [event_of(8)])
    assert [c["chat_id"] for c in fake.calls] == [11]


def test_suppressed_new_v1_signal_never_gets_a_followup(
        bot, monkeypatch, tmp_db):
    sid, _ = prepared_of(monkeypatch)
    ob.suppress(sid)
    assert pv.legacy_sent_chats(sid) == []
    fake = follow_up(bot, monkeypatch, [event_of(sid)])
    assert fake.calls == []

    # even a stray SENT delivery on a SUPPRESSED row is ignored
    make_outbox(tmp_db, 20, ob.SUPPRESSED, [(11, "SENT")])
    assert pv.legacy_sent_chats(20) == []
    assert follow_up(bot, monkeypatch, [event_of(20)]).calls == []


def test_queued_unknown_and_unsent_v1_rows_get_no_followup(
        bot, monkeypatch, tmp_db):
    make_outbox(tmp_db, 30, ob.QUEUED)
    make_outbox(tmp_db, 31, ob.UNKNOWN, [(11, "UNKNOWN")])
    make_outbox(tmp_db, 32, ob.CANCELLED if hasattr(ob, "CANCELLED") else
                "CANCELLED")
    fake = follow_up(bot, monkeypatch, [event_of(30), event_of(31),
                                        event_of(32), event_of(33)])
    assert fake.calls == []


def test_preview_and_legacy_followups_are_labelled_differently(
        bot, monkeypatch, tmp_db):
    make_outbox(tmp_db, 40, ob.SENT, [(11, "SENT")])
    seed_preview(41, pv.SEND, [(12, pv.D_SENT)])
    fake = follow_up(bot, monkeypatch, [event_of(40), event_of(41)])
    by_chat = {c["chat_id"]: c["text"] for c in fake.calls}

    assert by_chat[11].startswith(LEGACY_HEAD)
    assert by_chat[12].startswith("🧪 <b>V1-E1 PREVIEW – PAPER ONLY</b>\nSource:")
    assert "sent before the switch" not in by_chat[12]
    assert pv.followup_targets(40) == {11: "legacy"}
    assert pv.followup_targets(41) == {12: "preview"}


def test_followups_never_write_to_the_forward_sample_or_the_outbox(
        bot, monkeypatch, tmp_db):
    sid, _ = prepared_of(monkeypatch)
    make_outbox(tmp_db, 50, ob.SENT, [(11, "SENT")])
    tables = ("tracked_signals", "signal_events", "m15_decisions",
              "m15_outbox", "m15_outbox_deliveries", "subscribers")
    before = {t: sql(tmp_db, "SELECT * FROM %s ORDER BY 1" % t)
              for t in tables}
    follow_up(bot, monkeypatch, [event_of(50), event_of(sid)])
    after = {t: sql(tmp_db, "SELECT * FROM %s ORDER BY 1" % t)
             for t in tables}
    assert before == after


def test_v1_mode_followups_are_unchanged_by_the_legacy_path(
        bot, monkeypatch, tmp_db):
    make_outbox(tmp_db, 60, ob.SENT, [(11, "SENT")])
    monkeypatch.setattr(config, "PUBLISH_MODE", "V1")
    monkeypatch.setattr(bot, "format_event", lambda e: "EVENT %s" % e["type"])
    monkeypatch.setattr(bot.NOTIFICATION_GUARD, "filter_new", lambda e: e)
    sent = []

    async def fake_broadcast(application, message):
        sent.append(message)

    monkeypatch.setattr(bot, "broadcast", fake_broadcast)
    asyncio.run(bot.broadcast_events(None, [event_of(60)]))
    assert sent == ["EVENT STOP_LOSS"]          # no label, V1 broadcast


def test_legacy_query_is_read_only():
    text = (ROOT / "preview_v2.py").read_text()
    start = text.index("def legacy_sent_chats")
    end = text.index("def legacy_event_text")
    body = text[start:end]
    assert "SELECT" in body
    for verb in ("INSERT", "UPDATE", "DELETE", "REPLACE", "transaction("):
        assert verb not in body, verb


def test_legacy_lookup_is_tied_to_the_same_signal(bot, monkeypatch, tmp_db):
    make_outbox(tmp_db, 70, ob.SUPPRESSED, [(11, "SENT")])   # stray row
    make_outbox(tmp_db, 71, ob.SENT, [(12, "SENT")])
    make_outbox(tmp_db, 72, ob.SENT, [(12, "SENT"), (13, "SENT")])
    assert pv.legacy_sent_chats(70) == []
    assert pv.legacy_sent_chats(71) == [12]           # no duplicates
    assert pv.legacy_sent_chats(72) == [12, 13]
