"""
Global rolling-window signal limit and minimum Quality Score filter.
"""
import asyncio
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import db
import signal_limits as sl
import signal_tracker as st
from helpers import sample_signal

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
CRYPTO = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT"]
FOREX = ["EUR/GBP", "USD/JPY", "AUD/CAD", "NZD/CHF"]


class Clock:
    def __init__(self):
        self.now = T0

    def advance(self, minutes):
        self.now += timedelta(minutes=minutes)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(sl, "now_utc", lambda: c.now)
    monkeypatch.setattr(st, "utc_now", lambda: c.now)
    return c


@pytest.fixture
def bot(monkeypatch, tmp_db, clock):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeToken_abcdefghijk")
    import main
    monkeypatch.setattr(main, "BROADCAST_DELAY_SECONDS", 0)
    monkeypatch.setattr(main, "get_book_ticker", lambda s: {
        "bid": 99.9, "ask": 100.0, "spread": 0.1})

    async def no_sleep(_):
        return None

    monkeypatch.setattr(main.asyncio, "sleep", no_sleep)
    for m in ("CRYPTO", "FOREX"):
        monkeypatch.setitem(config.COOLDOWN_MINUTES, m, 0)
    db.ensure_ready()
    db.save_subscriber(1)
    return main


def app(fail=False):
    send = AsyncMock(side_effect=RuntimeError("telegram down")) if fail \
        else AsyncMock()
    return SimpleNamespace(bot=SimpleNamespace(send_message=send))


def crypto(symbol, score=85, direction="LONG"):
    sig = sample_signal(symbol, direction, 100.0, 1.0,
                        "2026-12-09T11:59:00+00:00", score)
    sig["market"] = "CRYPTO"
    return sig


def forex(symbol, score=85, direction="LONG"):
    sig = sample_signal(symbol, direction, 1.1, 0.001,
                        "2026-12-09T11:59:00+00:00", score)
    sig["entry_candle_open_time"] = "2026-12-09T11:59:00+00:00"
    sig["entry_time"] = "2026-12-09T12:00:00+00:00"
    sig["market"] = "FOREX"
    return sig


def publish(bot, a, signals, market="CRYPTO"):
    asyncio.run(bot.publish_new_signals(a, signals, market))


def symbols_sent(a):
    out = []
    for call in a.bot.send_message.await_args_list:
        text = call.kwargs["text"]
        for line in text.splitlines():
            if line.startswith("Symbol: "):
                out.append(line.split("<b>")[1].split("</b>")[0])
    return out


def registered():
    con = db.connect()
    try:
        return con.execute(
            "SELECT COUNT(*) FROM tracked_signals").fetchone()[0]
    finally:
        con.close()


# ---------------- defaults ----------------

def test_configuration_defaults():
    assert config.MAX_SIGNALS_PER_HOUR == 4
    assert config.MIN_SIGNAL_QUALITY_SCORE == 80
    assert config.SIGNAL_RATE_WINDOW_MINUTES == 60


# ---------------- quality filter ----------------

@pytest.mark.parametrize("score,ok", [
    (79.9, False), (79, False), (0, False), (80, True), (80.5, True),
    (89, True), (95, True), (100, True), (None, False)])
def test_quality_threshold(bot, score, ok):
    a = app()
    publish(bot, a, [crypto("BTCUSDT", score)])

    assert (a.bot.send_message.await_count == 1) is ok
    assert registered() == (1 if ok else 0)


def test_threshold_is_not_lowered_to_fill_quota(bot):
    a = app()
    publish(bot, a, [crypto(s, 79) for s in CRYPTO])

    assert a.bot.send_message.await_count == 0 and registered() == 0
    assert sl.used_in_window() == 0


# ---------------- selection ----------------

def test_more_than_four_candidates_publish_the_best_four(bot):
    a = app()
    scores = dict(zip(CRYPTO, [81, 95, 88, 92, 80, 90]))

    publish(bot, a, [crypto(s, v) for s, v in scores.items()])

    assert symbols_sent(a) == ["ETHUSDT", "XRPUSDT", "DOGEUSDT", "SOLUSDT"]
    assert registered() == 4


def test_fewer_than_four_publish_only_those(bot):
    a = app()
    publish(bot, a, [crypto("BTCUSDT", 90), crypto("ETHUSDT", 70),
                     crypto("SOLUSDT", 83)])

    assert sorted(symbols_sent(a)) == ["BTCUSDT", "SOLUSDT"]


def test_no_eligible_candidates_publish_nothing(bot):
    a = app()
    publish(bot, a, [crypto("BTCUSDT", 60), crypto("ETHUSDT", 79)])
    publish(bot, a, [])

    assert a.bot.send_message.await_count == 0


def test_duplicate_symbol_direction_in_batch_published_once(bot):
    a = app()
    publish(bot, a, [crypto("BTCUSDT", 85), crypto("BTCUSDT", 91)])

    assert symbols_sent(a) == ["BTCUSDT"] and registered() == 1


def test_correlated_exposure_is_not_selected_twice(bot):
    a = app()
    publish(bot, a, [forex("EUR/USD", 92), forex("GBP/USD", 88),
                     forex("USD/JPY", 86)], "FOREX")

    # EUR/USD LONG and GBP/USD LONG are both short USD: only the best one.
    # USD/JPY LONG is long USD: a different exposure, so it is allowed.
    assert symbols_sent(a) == ["EUR/USD", "USD/JPY"]


def test_exposure_model():
    assert sl.exposure({"symbol": "EUR/USD", "direction": "LONG"}) == \
        {"EUR": 1, "USD": -1}
    assert sl.exposure({"symbol": "BTCUSDT", "direction": "SHORT"}) == \
        {"BTC": -1}
    a = {"symbol": "BTCUSDT", "direction": "LONG"}
    b = {"symbol": "BTCUSDC", "direction": "LONG"}
    c = {"symbol": "BTCUSDT", "direction": "SHORT"}
    assert sl.correlated(a, b) and not sl.correlated(a, c)


def test_signal_overlapping_an_open_position_is_skipped(bot):
    a = app()
    publish(bot, a, [forex("EUR/USD", 90)], "FOREX")
    publish(bot, a, [forex("GBP/USD", 95)], "FOREX")      # same USD short

    assert symbols_sent(a) == ["EUR/USD"]


# ---------------- rolling window ----------------

def fill(bot, n, start=0):
    a = app()
    publish(bot, a, [crypto(s, 85) for s in CRYPTO[start:start + n]])
    return a


def test_four_published_fifth_blocked(bot):
    a = fill(bot, 4)
    assert a.bot.send_message.await_count == 4

    b = app()
    publish(bot, b, [crypto("DOGEUSDT", 99)])

    assert b.bot.send_message.await_count == 0
    assert registered() == 4 and sl.used_in_window() == 4


def test_allowed_after_earlier_signal_leaves_window(bot, clock):
    fill(bot, 1)                         # 12:00
    clock.advance(20)
    fill(bot, 3, start=1)                # 12:20 x3 -> 4 in window
    clock.advance(39)                    # 12:59: still 4

    blocked = app()
    publish(bot, blocked, [crypto("DOGEUSDT", 90)])
    assert blocked.bot.send_message.await_count == 0

    clock.advance(1)                     # 13:00: the 12:00 signal leaves
    assert sl.used_in_window() == 3
    ok = app()
    publish(bot, ok, [crypto("DOGEUSDT", 90)])
    assert symbols_sent(ok) == ["DOGEUSDT"]


def test_rolling_not_calendar_hour(bot, clock):
    clock.now = T0.replace(minute=50)
    fill(bot, 4)
    clock.advance(15)                    # next calendar hour, 15 min later

    b = app()
    publish(bot, b, [crypto("DOGEUSDT", 90)])

    assert b.bot.send_message.await_count == 0


def test_crypto_and_forex_share_one_global_quota(bot):
    a = app()
    publish(bot, a, [crypto("BTCUSDT", 90), crypto("ETHUSDT", 90)])
    publish(bot, a, [forex("EUR/GBP", 90), forex("USD/JPY", 90)], "FOREX")
    assert a.bot.send_message.await_count == 4

    extra = app()
    publish(bot, extra, [forex("AUD/CAD", 99)], "FOREX")
    publish(bot, extra, [crypto("SOLUSDT", 99)], "CRYPTO")

    assert extra.bot.send_message.await_count == 0
    assert registered() == 4


def test_not_four_crypto_plus_four_forex(bot):
    a = app()
    publish(bot, a, [crypto(s, 90) for s in CRYPTO[:4]])
    publish(bot, a, [forex(s, 90) for s in FOREX], "FOREX")

    assert a.bot.send_message.await_count == 4


# ---------------- persistence and restart ----------------

def test_quota_survives_restart(bot):
    fill(bot, 3)
    db.reset_ready_cache()          # "restart": only the database remains

    assert sl.used_in_window() == 3
    a = app()
    publish(bot, a, [crypto("XRPUSDT", 90), crypto("ADAUSDT", 91)])
    assert a.bot.send_message.await_count == 1


def test_signals_published_before_the_feature_still_count(bot, clock):
    # rows without any log entry (older version) are real publications
    for i, s in enumerate(CRYPTO[:4]):
        st.register_signal_ex(crypto(s), "CRYPTO", execution_price=100.0,
                              entry_time=T0.isoformat(), entry_mode="MARKET")
    con = db.connect()
    con.execute("DROP TABLE IF EXISTS signal_publication_log")
    con.close()

    assert sl.used_in_window() == 4
    clock.advance(61)
    assert sl.used_in_window() == 0


def test_log_table_is_additive_and_idempotent(bot):
    fill(bot, 1)
    sl.used_in_window()
    sl.used_in_window()

    con = db.connect()
    try:
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "signal_publication_log" in names
        assert con.execute(
            "SELECT COUNT(*) FROM signal_publication_log").fetchone()[0] == 1
    finally:
        con.close()


# ---------------- concurrency and duplicates ----------------

def test_concurrent_reservations_never_exceed_limit(bot):
    results, barrier = [], threading.Barrier(12)

    def worker(i):
        barrier.wait()
        results.append(sl.reserve(crypto(f"S{i}USDT"), "CRYPTO"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert sum(r is not None for r in results) == 4


def test_concurrent_scanner_runs_do_not_exceed_limit(bot):
    a = app()

    async def both():
        await asyncio.gather(
            bot.publish_new_signals(
                a, [crypto(s, 90) for s in CRYPTO[:4]], "CRYPTO"),
            bot.publish_new_signals(
                a, [forex(s, 90) for s in FOREX], "FOREX"),
            bot.publish_new_signals(
                a, [crypto(s, 91) for s in CRYPTO[2:]], "CRYPTO"),
        )

    asyncio.run(both())

    assert registered() <= 4
    assert a.bot.send_message.await_count <= 4
    assert sl.used_in_window() <= 4


def test_same_signal_is_never_published_twice(bot):
    a = app()
    sig = crypto("BTCUSDT", 90)

    publish(bot, a, [sig])
    publish(bot, a, [sig])

    assert a.bot.send_message.await_count == 1
    assert registered() == 1 and sl.used_in_window() == 1


def test_rejected_registration_does_not_consume_quota(bot, monkeypatch):
    monkeypatch.setattr(config, "MAX_COST_TO_RISK", 0.001)
    a = app()
    publish(bot, a, [crypto("BTCUSDT", 90)])

    assert a.bot.send_message.await_count == 0
    assert sl.used_in_window() == 0


# ---------------- Telegram failure ----------------

def test_delivery_failure_releases_quota_and_never_republishes(bot):
    failing = app(fail=True)
    sig = crypto("BTCUSDT", 90)

    publish(bot, failing, [sig])

    assert sl.used_in_window() == 0                 # quota not consumed
    assert registered() == 1                        # history preserved

    # rescan with the same signal: duplicate prevented, nothing resent
    healthy = app()
    publish(bot, healthy, [sig])
    assert healthy.bot.send_message.await_count == 0
    assert registered() == 1

    # the quota is still fully available for other signals
    publish(bot, healthy, [crypto(s, 90) for s in CRYPTO[1:5]])
    assert healthy.bot.send_message.await_count == 4


def test_failure_does_not_block_following_signals(bot):
    a = app(fail=True)
    publish(bot, a, [crypto("BTCUSDT", 90), crypto("ETHUSDT", 88)])

    assert registered() == 2 and sl.used_in_window() == 0


def test_partial_delivery_counts_as_published(bot):
    db.save_subscriber(2)
    calls = {"n": 0}

    async def flaky(chat_id, **kw):
        calls["n"] += 1
        if chat_id == 1:
            raise RuntimeError("down")

    a = SimpleNamespace(bot=SimpleNamespace(send_message=flaky))
    publish(bot, a, [crypto("BTCUSDT", 90)])

    assert sl.used_in_window() == 1


def test_no_subscribers_still_counts_registered_signal(bot):
    con = db.connect()
    con.execute("DELETE FROM subscribers")
    con.close()
    a = app()
    publish(bot, a, [crypto("BTCUSDT", 90)])

    assert registered() == 1 and sl.used_in_window() == 1
