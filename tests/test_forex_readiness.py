"""
Forex readiness (SIMULATED: no Twelve Data call is ever made).

Pins the behaviour the isolated test service will show before and after a
Twelve Data key is added: the exact session window, the skip reasons and the
fact that nothing is fetched when a gate is closed.
"""
import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.test_telegram_security import bot, ctx, run  # noqa: F401

ZURICH = ZoneInfo("Europe/Zurich")


def at(monkeypatch, bot, y, m, d, hh, mm=0):
    fixed = datetime(y, m, d, hh, mm, tzinfo=ZURICH)

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed

    monkeypatch.setattr(bot, "datetime", FakeDT)


# 2026-12-12 is a Saturday; 2026-12-14 a Monday.
@pytest.mark.parametrize("day,hour,minute,expected", [
    (12, 12, 0, False),     # Saturday noon
    (13, 12, 0, False),     # Sunday noon
    (14, 6, 59, False),     # Monday just before open
    (14, 7, 0, True),       # opens 07:00
    (14, 19, 59, True),
    (14, 20, 0, False),     # closes 20:00
    (18, 12, 0, True),      # Friday
    (19, 12, 0, False),     # Saturday
])
def test_session_window(bot, monkeypatch, day, hour, minute, expected):
    at(monkeypatch, bot, 2026, 12, day, hour, minute)
    assert bot.forex_session_open() is expected


def job_ctx():
    return SimpleNamespace(application=SimpleNamespace())


def test_job_skips_without_key_and_fetches_nothing(bot, monkeypatch, caplog):
    called = []
    monkeypatch.setattr(bot, "TWELVE_DATA_API_KEY", "")
    monkeypatch.setattr(bot, "scan_forex_market",
                        lambda: called.append(1) or [])
    caplog.set_level(logging.INFO)
    run(bot.forex_scan_job(job_ctx()))
    assert called == []
    assert any("TWELVE_DATA_API_KEY missing" in r.getMessage()
               for r in caplog.records)


def test_job_skips_outside_session_even_with_key(bot, monkeypatch, caplog):
    called = []
    monkeypatch.setattr(bot, "scan_forex_market",
                        lambda: called.append(1) or [])
    at(monkeypatch, bot, 2026, 12, 12, 12)          # Saturday
    caplog.set_level(logging.INFO)
    run(bot.forex_scan_job(job_ctx()))
    assert called == []
    assert any("outside 07:00-20:00" in r.getMessage()
               for r in caplog.records)


def test_job_scans_and_publishes_inside_session(bot, monkeypatch):
    published = []

    async def fake_publish(app, signals, market):
        published.append((market, list(signals)))

    monkeypatch.setattr(bot, "publish_new_signals", fake_publish)
    monkeypatch.setattr(bot, "scan_forex_market", lambda: [{"symbol": "X"}])
    at(monkeypatch, bot, 2026, 12, 14, 9)           # Monday 09:00
    run(bot.forex_scan_job(job_ctx()))
    assert published == [("FOREX", [{"symbol": "X"}])]


def test_a_failing_scan_is_contained(bot, monkeypatch, caplog):
    def boom():
        raise RuntimeError("twelve data down")

    monkeypatch.setattr(bot, "scan_forex_market", boom)
    at(monkeypatch, bot, 2026, 12, 14, 9)
    caplog.set_level(logging.INFO)
    run(bot.forex_scan_job(job_ctx()))               # must not raise
    assert any("Forex scan job failed" in r.getMessage()
               for r in caplog.records)


def test_forex_strategy_constants_untouched():
    import config
    assert config.MIN_SCORE == 80
