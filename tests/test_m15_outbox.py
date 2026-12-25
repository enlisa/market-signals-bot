"""
M15_ONLY Telegram outbox, send-time rule, message from configuration and
the request budget of the publication path.

Every database is a temporary file; the Telegram API is replaced by fakes
and no network request is made.

What these tests prove: a stored, separate notification state; the time
rules at SEND time; no resend after a crash that may have delivered.
What they cannot prove: that Telegram delivered a message (the API has no
idempotency key, so exactly-once is NOT claimed).
"""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

import config
import db
import m15_decisions as dec
import outbox_15m as ob
import signal_engine_15m as eng
import signal_tracker as st
from notifications_15m import format_m15_signal
from test_m15_strategy import NOW, crafted, with_crafted

ROOT = Path(__file__).resolve().parent.parent
STRATEGY = config.M15_STRATEGY_ID
CANDLE = "2026-12-08T10:00:00+00:00"
FIRST_SCAN = pd.Timestamp("2026-12-08T10:16:10+00:00")
QUOTE = lambda s: {"bid": 99.8, "ask": 99.8, "spread": 0.0}      # noqa
T = pd.Timestamp


@pytest.fixture(autouse=True)
def clean_engine(tmp_db):
    eng.reset_state()
    yield
    eng.reset_state()


def sql(path, query, args=()):
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(query, args)]
    finally:
        con.close()


def register(monkeypatch, direction="LONG", at=FIRST_SCAN):
    import publish_15m

    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: at.to_pydatetime())
    with_crafted(monkeypatch, crafted(direction, close=100.0, atr=2.0))
    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), at)
    result = publish_15m.register_m15_signal(signal, "CRYPTO", at, QUOTE)
    assert result["status"] == "registered", result

    return result


class Telegram:
    """Fake send_one: records every message, outcome per chat."""

    def __init__(self, outcomes=None):
        self.sent = []
        self.outcomes = outcomes or {}

    async def __call__(self, chat_id, message, still_timely):
        self.sent.append((chat_id, message))

        return self.outcomes.get(chat_id, ob.D_SENT)


def render(payload):
    return format_m15_signal(payload, "CRYPTO")


def run_deliver(signal_id, send, chats=(1, 2), now=FIRST_SCAN, **kw):
    clock = kw.pop("now_fn", None) or (lambda: now)

    return asyncio.run(ob.deliver(
        signal_id, send, list(chats), render, now_fn=clock, **kw))


def signal_status(path, signal_id):
    return sql(path, "SELECT status, result FROM tracked_signals "
                     "WHERE id = ?", (signal_id,))[0]


# ------------------------------------------------------------------
# 1. the signal and the notification have separate, stored states
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_registration_stores_signal_queue_and_decision_atomically(
        tmp_db, monkeypatch):
    result = register(monkeypatch)
    sid = result["signal_id"]

    assert signal_status(tmp_db, sid)["status"] == "PENDING_ENTRY"
    row = ob.get(sid)
    assert row["state"] == ob.QUEUED
    assert row["deadline"].startswith("2026-12-08T10:30:00")
    assert row["not_after"].startswith("2026-12-08T10:18:00")
    assert row["min_reaction_seconds"] == config.M15_MIN_REACTION_MINUTES * 60

    decision = dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)
    assert decision["decision"] == dec.PUBLISHED      # = registered + queued
    assert decision["signal_id"] == sid
    # PUBLISHED does not mean delivered:
    assert ob.deliveries(sid) == []


@pytest.mark.pending_model
def test_a_failure_while_queueing_rolls_the_signal_back(
        tmp_db, monkeypatch):
    import publish_15m

    def boom(*a, **k):
        raise sqlite3.OperationalError("simulated outbox failure")

    monkeypatch.setattr(ob, "enqueue_in_txn", boom)
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    monkeypatch.setattr(st, "utc_now", lambda: FIRST_SCAN.to_pydatetime())
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), FIRST_SCAN)

    with pytest.raises(sqlite3.OperationalError):
        publish_15m.register_m15_signal(signal, "CRYPTO", FIRST_SCAN, QUOTE)

    # No signal without a notification row, and the decision is untouched.
    assert sql(tmp_db, "SELECT COUNT(*) AS n FROM tracked_signals")[0]["n"] == 0
    assert sql(tmp_db, "SELECT COUNT(*) AS n FROM m15_outbox")[0]["n"] == 0
    assert dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)["decision"] \
        == dec.QUALIFIED


@pytest.mark.pending_model
def test_payload_holds_no_secret_and_renders_identically(
        tmp_db, monkeypatch):
    result = register(monkeypatch)
    row = ob.get(result["signal_id"])
    lowered = row["payload"].lower()

    for word in ("token", "api_key", "secret", "password"):
        assert word not in lowered

    assert render(ob.decode_payload(row["payload"])) == \
        render(result["prepared"])


# ------------------------------------------------------------------
# 2. normal delivery
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_delivery_sends_once_per_chat_and_ends_sent(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    send = Telegram()
    out = run_deliver(sid, send)

    assert out["state"] == ob.SENT
    assert [c for c, _ in send.sent] == [1, 2]
    assert [d["state"] for d in ob.deliveries(sid)] == [ob.D_SENT] * 2
    assert signal_status(tmp_db, sid)["status"] == "PENDING_ENTRY"

    # A second call (job, retry, other process) sends nothing.
    again = run_deliver(sid, send)
    assert again["status"] == "not_queued" and len(send.sent) == 2


@pytest.mark.pending_model
def test_two_concurrent_deliveries_send_each_chat_once(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    send = Telegram()

    async def both():
        return await asyncio.gather(
            ob.deliver(sid, send, [1, 2, 3], render, now_fn=lambda: FIRST_SCAN),
            ob.deliver(sid, send, [1, 2, 3], render, now_fn=lambda: FIRST_SCAN))

    first, second = asyncio.run(both())

    assert sorted(c for c, _ in send.sent) == [1, 2, 3]
    assert {first["status"], second["status"]} == {"delivered", "not_queued"}


# ------------------------------------------------------------------
# 3. crash BEFORE sending: the notification stays identifiable
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_crash_before_send_leaves_an_identifiable_queued_row(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    # ... process dies here: nothing was sent ...

    assert ob.get(sid)["state"] == ob.QUEUED
    assert signal_status(tmp_db, sid)["status"] == "PENDING_ENTRY"
    assert ob.counts() == [(ob.QUEUED, "", 1)]

    # The next process finds it and, while the time rules still hold,
    # sends it exactly once.
    later = FIRST_SCAN + pd.Timedelta(seconds=30)
    ids = ob.recover(now=later, queued_grace_seconds=10)
    assert ids == [sid]

    send = Telegram()
    out = run_deliver(sid, send, now=later)
    assert out["state"] == ob.SENT and len(send.sent) == 2


@pytest.mark.pending_model
def test_crash_before_send_then_late_restart_cancels_the_signal(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    late = pd.Timestamp("2026-12-08T10:19:00+00:00")   # past the cutoff

    assert ob.recover(now=late, queued_grace_seconds=10) == [sid]
    send = Telegram()
    out = run_deliver(sid, send, now=late)

    assert send.sent == []                              # never sent
    assert out["state"] == ob.CANCELLED
    assert out["reason"] == ob.REASON_PAST_CUTOFF
    assert signal_status(tmp_db, sid) == {"status": "EXPIRED",
                                          "result": "EXPIRED"}
    event = sql(tmp_db, "SELECT event_type, details FROM signal_events "
                        "WHERE signal_id = ?", (sid,))[0]
    assert event["event_type"] == "EXPIRED"
    assert "notification_cancelled:activation_cutoff_passed" in event["details"]


# ------------------------------------------------------------------
# 4. the two-minute rule is checked WHEN SENDING
# ------------------------------------------------------------------

@pytest.mark.pending_model
def test_not_enough_time_left_at_send_cancels_and_sends_nothing(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    # 10:28:30 -> only 90 s before the 10:30 deadline.
    now = pd.Timestamp("2026-12-08T10:28:30+00:00")
    send = Telegram()
    out = run_deliver(sid, send, now=now)

    assert send.sent == []
    assert out["state"] == ob.CANCELLED
    assert out["reason"] == ob.REASON_NO_TIME
    assert signal_status(tmp_db, sid)["status"] == "EXPIRED"
    assert dec.get(STRATEGY, "CRYPTO", "BTCUSDT", CANDLE)["decision"] \
        == dec.PUBLISHED


def test_send_time_boundaries():
    row = {"deadline": "2026-12-08T10:30:00+00:00",
           "not_after": "2026-12-08T10:29:00+00:00",
           "min_reaction_seconds": 120}
    assert ob.late_reason(row, T("2026-12-08T10:28:00+00:00")) is None
    assert ob.late_reason(row, T("2026-12-08T10:28:00.1+00:00")) \
        == ob.REASON_NO_TIME
    assert ob.late_reason(row, T("2026-12-08T10:29:00+00:00")) \
        == ob.REASON_NO_TIME
    row["deadline"] = "2026-12-08T10:40:00+00:00"
    assert ob.late_reason(row, T("2026-12-08T10:28:59+00:00")) is None
    assert ob.late_reason(row, T("2026-12-08T10:29:00+00:00")) \
        == ob.REASON_PAST_CUTOFF


@pytest.mark.pending_model
def test_the_rule_is_checked_for_every_recipient(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    clock = iter([FIRST_SCAN,                                  # claim
                  FIRST_SCAN,                                  # chat 1 gate
                  FIRST_SCAN + pd.Timedelta(seconds=1),        # chat 1 end
                  pd.Timestamp("2026-12-08T10:18:00+00:00"),   # chat 2 gate
                  pd.Timestamp("2026-12-08T10:18:01+00:00")] * 4)
    send = Telegram()
    out = run_deliver(sid, send, now_fn=lambda: next(clock))

    assert [c for c, _ in send.sent] == [1]
    assert [d["state"] for d in ob.deliveries(sid)] == [ob.D_SENT, ob.D_LATE]
    # One person has it: the signal is NOT withdrawn.
    assert out["state"] == ob.SENT
    assert signal_status(tmp_db, sid)["status"] == "PENDING_ENTRY"


@pytest.mark.pending_model
def test_nobody_reached_by_a_definite_failure_cancels(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    send = Telegram({1: ob.D_FAILED, 2: ob.D_BLOCKED})
    out = run_deliver(sid, send)

    assert out["state"] == ob.CANCELLED
    assert out["reason"] == ob.REASON_NOT_DELIVERED
    assert signal_status(tmp_db, sid)["status"] == "EXPIRED"


@pytest.mark.pending_model
def test_an_unknown_outcome_never_cancels_the_signal(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    send = Telegram({1: ob.D_UNKNOWN, 2: ob.D_FAILED})
    out = run_deliver(sid, send)

    assert out["state"] == ob.UNKNOWN          # may have been delivered
    assert signal_status(tmp_db, sid)["status"] == "PENDING_ENTRY"


@pytest.mark.pending_model
def test_exception_in_the_transport_is_stored_as_unknown(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]

    async def broken(chat_id, message, still_timely):
        raise TimeoutError("network")

    out = run_deliver(sid, broken, chats=(1,))
    assert out["state"] == ob.UNKNOWN
    assert ob.deliveries(sid)[0]["state"] == ob.D_UNKNOWN


@pytest.mark.pending_model
def test_no_subscribers_cancels_the_signal(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    out = run_deliver(sid, Telegram(), chats=())

    assert out["state"] == ob.CANCELLED
    assert out["reason"] == ob.REASON_NO_RECIPIENTS
    assert signal_status(tmp_db, sid)["status"] == "EXPIRED"


# ------------------------------------------------------------------
# 5. crash AFTER the Telegram call: real killed processes, no resend
# ------------------------------------------------------------------

CRASH_WORKER = r"""
import asyncio, os, sys
import pandas as pd
sys.path.insert(0, sys.argv[1])
import outbox_15m as ob
signal_id, log, crash_chat = int(sys.argv[2]), sys.argv[3], int(sys.argv[4])
NOW = pd.Timestamp("2026-12-08T10:16:12+00:00")

async def send_one(chat_id, message, still_timely):
    with open(log, "a") as f:             # "Telegram" accepted it
        f.write(f"{chat_id}\n")
    if chat_id == crash_chat:
        os._exit(137)                     # killed before the result is stored
    return ob.D_SENT

asyncio.run(ob.deliver(signal_id, send_one, [1, 2], lambda p: "msg",
                       now_fn=lambda: NOW))
"""


def crash_run(tmp_path, sid, crash_chat):
    log = tmp_path / "telegram.log"
    proc = subprocess.run(
        [sys.executable, "-I", "-c", CRASH_WORKER, str(ROOT), str(sid),
         str(log), str(crash_chat)],
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), timeout=120)
    assert proc.returncode == 137

    return [int(x) for x in log.read_text().split()]


@pytest.mark.pending_model
def test_crash_after_sending_never_resends(tmp_db, tmp_path, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    delivered = crash_run(tmp_path, sid, crash_chat=1)

    assert delivered == [1]
    # The attempt was stored BEFORE the call, so the crash is visible:
    assert [d["state"] for d in ob.deliveries(sid)] == [
        ob.D_SENDING, ob.D_PENDING]
    assert ob.get(sid)["state"] == ob.SENDING

    later = FIRST_SCAN + pd.Timedelta(seconds=40)
    ob.recover(now=later)

    states = [d["state"] for d in ob.deliveries(sid)]
    assert states[0] == ob.D_UNKNOWN          # ambiguous -> never retried
    # Chat 2 was never attempted, so it may still be sent (time permitting).
    send = Telegram()
    out = run_deliver(sid, send, now=later)

    assert [c for c, _ in send.sent] == [2]        # chat 1 NOT resent
    assert out["state"] == ob.SENT
    assert [d["state"] for d in ob.deliveries(sid)] == [
        ob.D_UNKNOWN, ob.D_SENT]
    # Telegram saw chat 1 once and chat 2 once: no duplicates.
    assert delivered + [c for c, _ in send.sent] == [1, 2]


@pytest.mark.pending_model
def test_crash_during_the_last_send_ends_unknown_and_stays_visible(
        tmp_db, tmp_path, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    delivered = crash_run(tmp_path, sid, crash_chat=2)    # chat 1 done first

    assert delivered == [1, 2]
    ob.recover(now=FIRST_SCAN + pd.Timedelta(seconds=40))

    assert [d["state"] for d in ob.deliveries(sid)] == [
        ob.D_SENT, ob.D_UNKNOWN]
    assert ob.get(sid)["state"] == ob.SENT
    assert run_deliver(sid, Telegram(),
                       now=FIRST_SCAN)["status"] == "not_queued"


@pytest.mark.pending_model
def test_recovery_leaves_a_recent_sending_row_to_the_live_process(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    ob.claim(sid, [1], FIRST_SCAN)
    assert ob._begin_delivery(ob.deliveries(sid)[0]["id"], FIRST_SCAN)

    # 3 s later: the first process may simply still be inside the call.
    ob.recover(now=FIRST_SCAN + pd.Timedelta(seconds=3))
    assert ob.deliveries(sid)[0]["state"] == ob.D_SENDING


@pytest.mark.pending_model
def test_claimed_but_never_started_deliveries_are_sent_once_after_a_crash(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    ob.claim(sid, [1, 2], FIRST_SCAN)            # dies right after claiming
    later = FIRST_SCAN + pd.Timedelta(seconds=30)

    assert ob.recover(now=later) == [sid]
    send = Telegram()
    run_deliver(sid, send, chats=(1, 2, 3), now=later)

    # The recipient list was fixed at the first claim: chat 3 is not added.
    assert [c for c, _ in send.sent] == [1, 2]
    assert ob.get(sid)["state"] == ob.SENT


# ------------------------------------------------------------------
# 6. Telegram adapter in main.py (fake bot, no network)
# ------------------------------------------------------------------

@pytest.fixture
def bot(tmp_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeTokenValue")
    import main
    return main


class FakeBot:
    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = []

    async def send_message(self, **kw):
        self.calls.append(kw)

        if self.errors:
            error = self.errors.pop(0)

            if error is not None:
                raise error


class App:
    def __init__(self, bot):
        self.bot = bot


def adapter(bot_module, fake, timely=lambda: True):
    return asyncio.run(bot_module.send_m15_message(App(fake), 7, "<b>x</b>",
                                                   timely))


def named(name, text=""):
    return type(name, (Exception,), {})(text)


def test_adapter_success(bot):
    fake = FakeBot()
    assert adapter(bot, fake) == ob.D_SENT
    assert len(fake.calls) == 1


def test_adapter_retries_only_when_telegram_did_not_send(bot):
    from telegram.error import RetryAfter

    fake = FakeBot(RetryAfter(0))
    assert adapter(bot, fake) == ob.D_SENT
    assert len(fake.calls) == 2                 # flood control: not sent


def test_adapter_never_retries_an_unknown_outcome(bot):
    fake = FakeBot(named("TimedOut", "timed out"))
    assert adapter(bot, fake) == ob.D_UNKNOWN
    assert len(fake.calls) == 1                 # no duplicate possible

    fake = FakeBot(named("NetworkError", "connection reset"))
    assert adapter(bot, fake) == ob.D_UNKNOWN
    assert len(fake.calls) == 1


def test_adapter_markup_error_resends_as_plain_text(bot):
    fake = FakeBot(named("BadRequest", "can't parse entities"))
    assert adapter(bot, fake) == ob.D_SENT
    assert fake.calls[0].get("parse_mode") == "HTML"
    assert "parse_mode" not in fake.calls[1]


def test_adapter_other_bad_request_is_a_definite_failure(bot):
    fake = FakeBot(named("BadRequest", "chat not found"))
    assert adapter(bot, fake) == ob.D_FAILED
    assert len(fake.calls) == 1


def test_adapter_blocked_user_is_recorded(bot, monkeypatch):
    from telegram.error import Forbidden

    marked = []
    monkeypatch.setattr(bot.db, "mark_subscriber_blocked",
                        lambda chat_id: marked.append(chat_id))
    assert adapter(bot, FakeBot(Forbidden("blocked"))) == ob.D_BLOCKED
    assert marked == [7]


def test_adapter_does_not_send_when_time_ran_out(bot):
    fake = FakeBot()
    assert adapter(bot, fake, timely=lambda: False) == ob.D_LATE
    assert fake.calls == []


def test_adapter_stops_retrying_when_the_rules_no_longer_hold(bot):
    from telegram.error import RetryAfter

    answers = iter([True, False])
    fake = FakeBot(RetryAfter(0))
    assert adapter(bot, fake, timely=lambda: next(answers)) == ob.D_LATE
    assert len(fake.calls) == 1


@pytest.mark.pending_model
def test_m15_signal_goes_through_the_outbox_not_broadcast(
        bot, monkeypatch, tmp_db):
    monkeypatch.setenv("M15_SIGNAL_CARD", "0")      # this test: text path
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
    monkeypatch.setattr(bot, "get_subscribers", lambda: [11, 12])
    monkeypatch.setattr(bot, "BROADCAST_DELAY_SECONDS", 0)
    called = []
    monkeypatch.setattr(bot, "broadcast",
                        lambda *a, **k: called.append(a))
    fake = FakeBot()
    # Delivery time rules read st.utc_now through the outbox default clock.

    asyncio.run(bot.publish_new_signals(App(fake), [signal], "CRYPTO"))

    assert called == []                               # LEGACY path unused
    assert [c["chat_id"] for c in fake.calls] == [11, 12]
    assert "15M SIGNAL" in fake.calls[0]["text"]
    sid = sql(tmp_db, "SELECT id FROM tracked_signals")[0]["id"]
    assert ob.get(sid)["state"] == ob.SENT


@pytest.mark.pending_model
def test_outbox_job_cancels_an_old_unsent_signal(bot, tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    monkeypatch.setattr(st, "utc_now",
                        lambda: pd.Timestamp("2026-12-08T10:40:00+00:00")
                        .to_pydatetime())
    monkeypatch.setattr(bot, "get_subscribers", lambda: [11])
    fake = FakeBot()

    class Context:
        application = App(fake)

    asyncio.run(bot.m15_outbox_job(Context()))

    assert fake.calls == []                         # past the deadline
    assert ob.get(sid)["state"] == ob.CANCELLED
    assert signal_status(tmp_db, sid)["status"] == "EXPIRED"


# ------------------------------------------------------------------
# 7. the message reads its numbers from the configuration
# ------------------------------------------------------------------

def sample_signal():
    return {
        "strategy": STRATEGY, "symbol": "BTCUSDT", "direction": "LONG",
        "entry": 100.0, "stop_loss": 97.0, "tp1": 106.0, "tp2": 109.0,
        "tp3": 112.0, "rsi": 61.5, "quality_score": 83.0,
        "time": FIRST_SCAN.isoformat(),
        "valid_until": "2026-12-08T10:30:00+00:00",
        "risk_reward": config.TP_MULTIPLES[-1],
    }


def test_default_message_matches_the_default_configuration():
    text = format_m15_signal(sample_signal(), "CRYPTO")

    assert "1:4" in text and "2R / 3R / 4R" in text
    assert "1.5 × ATR(15m)" in text
    assert "at least 2 min" in text


def test_message_follows_the_configuration(monkeypatch):
    monkeypatch.setattr(config, "ATR_MULTIPLIER", 2.25)
    monkeypatch.setattr(config, "TP_MULTIPLES", (1.5, 2.5, 5.0))
    monkeypatch.setattr(config, "M15_MIN_REACTION_MINUTES", 3)
    signal = sample_signal()
    signal["risk_reward"] = config.TP_MULTIPLES[-1]
    text = format_m15_signal(signal, "CRYPTO")

    assert "1:5" in text
    assert "1.5R / 2.5R / 5R" in text
    assert "2.25 × ATR(15m)" in text
    assert "at least 3 min" in text
    for stale in ("1:4", "1.5 × ATR", "2R / 3R / 4R", "at least 2 min"):
        assert stale not in text


def test_real_signal_message_uses_the_levels_of_the_signal(monkeypatch):
    monkeypatch.setattr(config, "ATR_MULTIPLIER", 2.0)
    monkeypatch.setattr(config, "TP_MULTIPLES", (1.0, 2.0, 3.0))
    import strategy_15m as strat

    levels = strat.build_levels("LONG", 100.0, 2.0)
    assert levels["risk_distance"] == 4.0
    signal = dict(sample_signal(), stop_loss=levels["stop_loss"],
                  tp1=levels["tp1"], tp2=levels["tp2"], tp3=levels["tp3"],
                  risk_reward=config.TP_MULTIPLES[-1])
    text = format_m15_signal(signal, "CRYPTO")

    assert "1:3" in text and "2 × ATR(15m)" in text
    assert "96" in text and "112" in text            # SL 96, TP3 112


def test_message_makes_no_reaction_time_promise(monkeypatch):
    text = format_m15_signal(sample_signal(), "CRYPTO")

    assert "no reaction time is guaranteed" in text
    assert "Telegram delivery delay is not included" in text
    assert "were left at publication" not in text


def test_message_source_has_no_hard_coded_strategy_numbers():
    source = (ROOT / "notifications_15m.py").read_text()

    for literal in ("1:4", "1.5 ×", "2 min", "2R", "3R", "4R"):
        assert literal not in source


# ------------------------------------------------------------------
# 8. request budget of the publication path (no live request)
# ------------------------------------------------------------------

def forex_signal(monkeypatch):
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "FOREX", 0)
    monkeypatch.setattr(st, "utc_now", lambda: FIRST_SCAN.to_pydatetime())
    signal = dict(sample_signal(), symbol="EUR/USD", market="FOREX",
                  entry=1.10000, stop_loss=1.09700, tp1=1.10600,
                  tp2=1.10900, tp3=1.11200, risk_distance=0.003,
                  candle_open=CANDLE, quality_score=83.0,
                  score_breakdown={"x": 1})
    dec.claim(STRATEGY, "FOREX", "EUR/USD", CANDLE, dec.QUALIFIED,
              "qualified")

    return signal


@pytest.mark.pending_model
def test_a_qualified_forex_signal_costs_exactly_one_price_request(
        tmp_db, monkeypatch):
    import publish_15m

    signal = forex_signal(monkeypatch)
    calls = []

    def price(symbol):
        calls.append(symbol)
        return 1.0990, 20

    result = publish_15m.register_m15_signal(
        signal, "FOREX", FIRST_SCAN, get_forex_price=price)

    assert result["status"] == "registered"
    assert calls == ["EUR/USD"]


@pytest.mark.pending_model
@pytest.mark.parametrize("case", ["already_decided", "not_owned", "no_time",
                                  "open_signal"])
def test_no_price_request_is_made_for_a_signal_that_is_refused_first(
        tmp_db, monkeypatch, case):
    import publish_15m

    signal = forex_signal(monkeypatch)
    now = FIRST_SCAN
    calls = []
    price = lambda s: calls.append(s) or (1.0990, 20)       # noqa

    if case == "already_decided":
        dec.finish(STRATEGY, "FOREX", "EUR/USD", CANDLE, dec.CANCELLED, "x")
    elif case == "not_owned":
        dec.OWNED.discard((STRATEGY, "FOREX", "EUR/USD", CANDLE))
    elif case == "no_time":
        now = pd.Timestamp("2026-12-08T10:29:00+00:00")
    elif case == "open_signal":
        monkeypatch.setattr(st, "can_register",
                            lambda s, m: (False, "open_signal_exists"))

    if case != "not_owned":
        dec.OWNED.add((STRATEGY, "FOREX", "EUR/USD", CANDLE))

    result = publish_15m.register_m15_signal(
        signal, "FOREX", now, get_forex_price=price)

    assert result["status"] == "rejected"
    assert calls == []


def test_forex_price_helper_makes_one_request_of_five_candles(monkeypatch):
    import forex_data
    import publish_15m

    requests = []

    def fake(symbol, interval, outputsize):
        requests.append((symbol, interval, outputsize))
        stamp = pd.Timestamp.now(tz="UTC").floor("min") - pd.Timedelta(
            minutes=1)
        return pd.DataFrame([{"open_time": stamp, "close": 1.1}])

    monkeypatch.setattr(forex_data, "get_forex_data", fake)
    price, age = publish_15m.forex_last_price("EUR/USD")

    assert requests == [("EUR/USD", "1min", 5)]       # one credit
    assert price == 1.1 and age < 120


@pytest.mark.pending_model
def test_max_cost_to_risk_is_not_applied_to_m15_signals(
        tmp_db, monkeypatch):
    # Documented behaviour (docs/M15_DELIVERY_AND_BUDGET.md): the optional
    # filter exists only on the LEGACY registration path. Its default is
    # off, so nothing changes by default; when an operator sets it, M15
    # logs a startup warning and the value is still not applied.
    monkeypatch.setattr(config, "MAX_COST_TO_RISK", 1e-9)
    result = register(monkeypatch)

    assert result["status"] == "registered"
    assert result["prepared"]["cost_to_risk"] > 1e-9


def test_startup_warns_that_max_cost_to_risk_is_not_applied(
        bot, monkeypatch, capsys):

    monkeypatch.setenv("TWELVE_DATA_API_KEY", "td-key-123456")
    monkeypatch.setattr(bot, "TWELVE_DATA_API_KEY", "td-key-123456")
    monkeypatch.setattr(bot, "TELEGRAM_TOKEN", "123456789:AAFakeTokenValue")
    monkeypatch.setattr(bot, "prepare_database", lambda: None)
    monkeypatch.setattr(config, "STRATEGY_MODE", "M15_ONLY")
    monkeypatch.setattr(config, "MAX_COST_TO_RISK", 0.25)

    bot.main()
    captured = capsys.readouterr()
    text = captured.err + captured.out
    assert "Strategy mode: M15_ONLY" in text
    assert "MAX_COST_TO_RISK is set but is NOT applied" in text


# ------------------------------------------------------------------
# 9. migration v7 is additive
# ------------------------------------------------------------------

def test_v7_only_adds_the_two_outbox_tables(tmp_db, monkeypatch):
    from helpers import (EVENT_PRICE_EVENTS, EVENT_PRICES, build_legacy_db,
                         dump_all)

    build_legacy_db(tmp_db, EVENT_PRICE_EVENTS, with_open=True,
                    event_prices=EVENT_PRICES)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:6])
    monkeypatch.setattr(db, "LATEST_VERSION", 6)
    db.migrate(tmp_db)
    monkeypatch.undo()
    before = dump_all(tmp_db)
    objects = lambda: {r["name"] for r in sql(                # noqa
        tmp_db, "SELECT name FROM sqlite_master")}
    names_before = objects()

    # v7 in isolation (later migrations are covered by their own tests)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:7])
    monkeypatch.setattr(db, "LATEST_VERSION", 7)
    report = db.migrate(tmp_db)

    assert report["applied"] == [7] and report["backup"]
    after = dump_all(tmp_db)
    for table in ("tracked_signals", "signal_events", "subscribers",
                  "m15_decisions"):
        assert after[table] == before[table]
    assert objects() - names_before == {
        "m15_outbox", "m15_outbox_deliveries", "idx_m15_outbox_state",
        "sqlite_autoindex_m15_outbox_1",
        "sqlite_autoindex_m15_outbox_deliveries_1"}
    assert db.migrate(tmp_db)["applied"] == []


# ------------------------------------------------------------------
# 10. only a PENDING_ENTRY signal may be claimed or delivered
# ------------------------------------------------------------------

def set_status(path, signal_id, status):
    con = sqlite3.connect(str(path))
    try:
        con.execute("UPDATE tracked_signals SET status = ? WHERE id = ?",
                    (status, signal_id))
        con.commit()
    finally:
        con.close()


@pytest.mark.pending_model
@pytest.mark.parametrize("status", ["EXPIRED", "CLOSED", "ACTIVE",
                                    "CANCELLED", "TIMEOUT", "WHATEVER"])
def test_a_signal_that_is_not_pending_entry_is_never_sent(
        tmp_db, monkeypatch, status):
    sid = register(monkeypatch)["signal_id"]
    set_status(tmp_db, sid, status)
    send = Telegram()
    out = run_deliver(sid, send, now=FIRST_SCAN + pd.Timedelta(seconds=5))

    assert send.sent == []
    assert out["status"] == "cancelled"
    assert out["state"] == ob.CANCELLED
    assert out["reason"].startswith(ob.REASON_SIGNAL_NOT_PENDING)
    assert ob.get(sid)["state"] == ob.CANCELLED
    assert ob.deliveries(sid) == []                    # not even claimed
    # The tracker's own status is left exactly as the tracker set it.
    assert sql(tmp_db, "SELECT status FROM tracked_signals WHERE id = ?",
               (sid,))[0]["status"] == status


@pytest.mark.pending_model
def test_a_missing_signal_row_is_never_sent(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    con = sqlite3.connect(str(tmp_db))
    con.execute("PRAGMA foreign_keys = OFF")
    con.execute("DELETE FROM tracked_signals WHERE id = ?", (sid,))
    con.commit()
    con.close()
    send = Telegram()
    out = run_deliver(sid, send, now=FIRST_SCAN + pd.Timedelta(seconds=5))

    assert send.sent == [] and out["state"] == ob.CANCELLED
    assert out["reason"] == ob.REASON_SIGNAL_NOT_PENDING


@pytest.mark.pending_model
def test_pending_entry_is_still_delivered(tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    send = Telegram()

    assert run_deliver(sid, send)["state"] == ob.SENT
    assert len(send.sent) == 2


@pytest.mark.pending_model
def test_recovery_does_not_send_a_signal_the_tracker_has_closed(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    set_status(tmp_db, sid, "EXPIRED")                 # while the bot was down
    later = FIRST_SCAN + pd.Timedelta(seconds=30)

    assert ob.recover(now=later) == [sid]
    send = Telegram()
    out = run_deliver(sid, send, now=later)

    assert send.sent == [] and out["state"] == ob.CANCELLED


@pytest.mark.pending_model
def test_status_change_during_delivery_stops_the_remaining_recipients(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    sent = []

    async def send(chat_id, message, still_timely):
        sent.append(chat_id)
        set_status(tmp_db, sid, "EXPIRED")             # tracker moves on
        return ob.D_SENT

    out = run_deliver(sid, send, chats=(1, 2, 3))

    assert sent == [1]                                 # nobody after it
    assert [d["state"] for d in ob.deliveries(sid)] == [
        ob.D_SENT, ob.D_LATE, ob.D_LATE]
    assert ob.deliveries(sid)[1]["detail"] == ob.REASON_SIGNAL_NOT_PENDING
    assert out["state"] == ob.SENT          # one recipient has it: kept
    assert sql(tmp_db, "SELECT status FROM tracked_signals WHERE id = ?",
               (sid,))[0]["status"] == "EXPIRED"


@pytest.mark.pending_model
def test_status_change_before_any_send_cancels_with_the_right_reason(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    status, row = ob.claim(sid, [1, 2], FIRST_SCAN)
    assert status == "claimed"
    set_status(tmp_db, sid, "CLOSED")                  # between claim and send
    send = Telegram()
    out = run_deliver(sid, send, now=FIRST_SCAN)       # recovery-style re-run

    assert out["status"] == "not_queued"               # claim is final...
    ob.recover(now=FIRST_SCAN + pd.Timedelta(seconds=40))
    out = run_deliver(sid, send, chats=(1, 2),
                      now=FIRST_SCAN + pd.Timedelta(seconds=41))

    assert send.sent == []                             # ...but nothing sent
    assert out["state"] == ob.CANCELLED
    assert out["reason"].startswith(ob.REASON_SIGNAL_NOT_PENDING)


@pytest.mark.pending_model
def test_unknown_is_still_never_resent_even_if_the_status_changes(
        tmp_db, monkeypatch):
    sid = register(monkeypatch)["signal_id"]
    sent = []

    async def unknown(chat_id, message, still_timely):
        sent.append(chat_id)
        return ob.D_UNKNOWN

    assert run_deliver(sid, unknown)["state"] == ob.UNKNOWN
    set_status(tmp_db, sid, "EXPIRED")
    later = FIRST_SCAN + pd.Timedelta(seconds=60)

    for _ in range(3):
        ob.recover(now=later, queued_grace_seconds=0)
        assert run_deliver(sid, unknown, now=later)["status"] == "not_queued"

    assert sent == [1, 2]                                # never again
    assert ob.get(sid)["state"] == ob.UNKNOWN


# --- real parallel processes ------------------------------------------

DELIVER_WORKER = r"""
import asyncio, sys, time
import pandas as pd
sys.path.insert(0, sys.argv[1])
import outbox_15m as ob
signal_id, log, go = int(sys.argv[2]), sys.argv[3], float(sys.argv[4])
NOW = pd.Timestamp("2026-12-08T10:16:12+00:00")

async def send_one(chat_id, message, still_timely):
    with open(log, "a") as f:
        f.write(f"{chat_id}\n")
    await asyncio.sleep(0.01)
    return ob.D_SENT

while time.time() < go:
    time.sleep(0.001)
asyncio.run(ob.deliver(signal_id, send_one, list(range(1, 9)),
                       lambda p: "msg", now_fn=lambda: NOW))
"""

TRACKER_WORKER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import db
signal_id, go, delay = int(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
while time.time() < go + delay:
    time.sleep(0.0005)
with db.transaction() as conn:          # the same write lock the outbox uses
    conn.execute("UPDATE tracked_signals SET status = 'EXPIRED' "
                 "WHERE id = ? AND status = 'PENDING_ENTRY'", (signal_id,))
"""


def spawn(code, *args):
    import subprocess

    return subprocess.Popen(
        [sys.executable, "-I", "-c", code, str(ROOT), *map(str, args)],
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finish(procs):
    for proc in procs:
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err


@pytest.mark.pending_model
def test_two_delivery_processes_send_each_chat_once(
        tmp_db, tmp_path, monkeypatch):
    import time

    sid = register(monkeypatch)["signal_id"]
    log = tmp_path / "telegram.log"
    log.write_text("")
    go = time.time() + 1.5
    finish([spawn(DELIVER_WORKER, sid, log, go) for _ in range(2)])

    chats = [int(x) for x in log.read_text().split()]
    assert sorted(chats) == list(range(1, 9))          # once each, no more
    assert ob.get(sid)["state"] == ob.SENT


@pytest.mark.pending_model
@pytest.mark.parametrize("delay", [-0.05, 0.0, 0.002, 0.01, 0.03, 0.2])
def test_tracker_and_outbox_racing_never_send_after_the_change(
        tmp_db, tmp_path, monkeypatch, delay):
    import time

    sid = register(monkeypatch)["signal_id"]
    log = tmp_path / "telegram.log"
    log.write_text("")
    go = time.time() + 1.5
    finish([spawn(DELIVER_WORKER, sid, log, go),
            spawn(TRACKER_WORKER, sid, go, delay)])

    chats = [int(x) for x in log.read_text().split()]
    states = [d["state"] for d in ob.deliveries(sid)]
    row = ob.get(sid)

    assert len(chats) == len(set(chats))               # never twice
    assert sql(tmp_db, "SELECT status FROM tracked_signals WHERE id = ?",
               (sid,))[0]["status"] == "EXPIRED"
    # Every delivery that went to Telegram started while PENDING_ENTRY; all
    # others were stopped, none is left half-way.
    assert states.count(ob.D_SENT) == len(chats)
    assert all(s in (ob.D_SENT, ob.D_LATE) for s in states)

    if not chats:                                      # tracker won the race
        assert row["state"] == ob.CANCELLED
        assert row["reason"].startswith(ob.REASON_SIGNAL_NOT_PENDING)
    else:                                              # outbox was first
        assert row["state"] == ob.SENT
