"""
Premium Signal Card: dynamic values, Crypto/Forex/Metals variants, status
variants, rendering, caption and the Telegram fallback chain.

Signals are produced by the real strategy (`analyze_15m` on a crafted
indicator frame), so the card is checked against real payloads. The
Telegram API is a fake; no network, no real database.
"""
import ast
import asyncio
import io
import re
import time
from pathlib import Path

import pandas as pd
import pytest

import config
import outbox_15m as ob
import signal_card as card
import signal_tracker as st
import strategy_15m as strat
from notifications import format_price, strip_tags
from notifications_15m import M15Message, format_m15_delivery, \
    format_m15_signal
from test_m15_outbox import (
    FIRST_SCAN, QUOTE, App, register as register_signal, sql,
)
from test_m15_strategy import NOW, crafted, with_crafted

ROOT = Path(__file__).resolve().parent.parent
PNG = b"\x89PNG\r\n\x1a\n"


def real_signal(monkeypatch, direction="LONG", market="CRYPTO",
                symbol=None, **frame):
    with_crafted(monkeypatch, crafted(direction, **frame))
    symbol = symbol or ("BTCUSDT" if market == "CRYPTO" else "EURUSD")
    signal, reason, _ = strat.analyze_15m(
        pd.DataFrame(), symbol, market, NOW)
    assert reason == "qualified", reason
    signal["time"] = NOW.isoformat()

    return signal


def texts(data):
    return card.card_texts(data)


# ------------------------------------------------------------------
# 1. The data model: every value comes from the payload or the config
# ------------------------------------------------------------------

@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_values_come_from_the_payload(monkeypatch, direction):
    signal = real_signal(monkeypatch, direction, close=1452.71, atr=6.0,
                         rsi=61.0 if direction == "LONG" else 35.21)
    data = card.build_card_data(signal, "CRYPTO")
    levels = {item["key"]: item for item in data["levels"]}

    assert data["symbol"] == signal["symbol"] == "BTCUSDT"
    assert data["base"] == "BTC"
    assert data["direction"] == direction
    assert levels["entry"]["price"] == format_price(signal["entry"])
    assert levels["stop"]["price"] == format_price(signal["stop_loss"])
    for name in ("tp1", "tp2", "tp3"):
        assert levels[name]["price"] == format_price(signal[name])
    assert data["analysis"]["rsi"] == f"{signal['rsi']:.2f}"
    assert data["analysis"]["atr"] == f"{signal['atr_percent']:.2f}%"
    assert data["analysis"]["trend"] == signal["trend_15m"]
    assert data["score"]["value"] == f"{signal['quality_score']:g}"
    assert data["score"]["fraction"] == pytest.approx(
        signal["quality_score"] / 100)
    stop_pct = abs(signal["entry"] - signal["stop_loss"]) \
        / signal["entry"] * 100
    assert levels["stop"]["chip"] == f"{stop_pct:.2f}%"
    assert data["stop_distance"] == f"{stop_pct:.2f}%"
    assert data["rr"] == f"1 : {signal['risk_reward']:g}"
    assert data["valid_until"] == "2026-12-08 10:30:00 UTC"
    assert data["created"] == "2026-12-08 10:16:00 UTC"


def test_different_signals_give_different_cards(monkeypatch):
    first = real_signal(monkeypatch, "LONG", close=100.0, atr=2.0)
    second = real_signal(monkeypatch, "SHORT", close=2500.55, atr=9.0,
                         rsi=38.0, symbol="ETHUSDT")
    a = card.build_card_data(first, "CRYPTO")
    b = card.build_card_data(second, "CRYPTO")

    assert a["symbol"] != b["symbol"] and a["levels"] != b["levels"]
    assert a["analysis"] != b["analysis"]
    assert card.render_card(a) != card.render_card(b)


def test_rendering_is_deterministic(monkeypatch):
    data = card.build_card_data(real_signal(monkeypatch), "CRYPTO")

    assert card.render_card(data) == card.render_card(data)


def test_levels_follow_the_configuration(monkeypatch):
    signal = real_signal(monkeypatch)
    monkeypatch.setattr(config, "TP_MULTIPLES", (1.5, 2.5, 5.0))
    monkeypatch.setattr(config, "ATR_MULTIPLIER", 2.25)
    monkeypatch.setattr(config, "M15_MIN_SCORE", 65.0)
    signal = dict(signal, risk_reward=config.TP_MULTIPLES[-1])
    signal.pop("tp_multiples", None)
    data = card.build_card_data(signal, "CRYPTO")
    chips = [i["chip"] for i in data["levels"] if i["key"].startswith("tp")]

    assert chips == ["1.5R", "2.5R", "5R"]
    assert data["rr"] == "1 : 5"
    assert data["stop_note"] == "(SL = 2.25 × ATR)"
    assert "≥ 65" in data["score"]["note"]
    assert data["score"]["threshold_fraction"] == pytest.approx(0.65)


def test_score_passed_and_not_met_follow_the_threshold(monkeypatch):
    signal = real_signal(monkeypatch)

    assert card.build_card_data(signal, "CRYPTO")["score"]["passed"]
    monkeypatch.setattr(config, "M15_MIN_SCORE", 99.5)
    data = card.build_card_data(dict(signal, quality_score=80.0), "CRYPTO")

    assert not data["score"]["passed"]
    assert "NOT MET" in data["score"]["note"]


# ------------------------------------------------------------------
# 2. Crypto, Forex and Metals variants; Forex has no Volume
# ------------------------------------------------------------------

def test_crypto_card_has_volume(monkeypatch):
    signal = real_signal(monkeypatch, volume_ratio=1.37)
    data = card.build_card_data(signal, "CRYPTO")

    assert data["variant"] == "CRYPTO" and data["badge"] == "CRYPTO · 15M"
    assert any("Volume: 1.37× SMA20" in text for text in texts(data))


def test_forex_card_never_shows_volume(monkeypatch):
    signal = real_signal(monkeypatch, market="FOREX")
    data = card.build_card_data(signal, "FOREX")
    joined = " ".join(texts(data))

    assert data["variant"] == "FOREX" and data["badge"] == "FOREX · 15M"
    assert data["base"] == "EUR"
    assert "olume" not in joined and "SMA20" not in joined
    assert len(data["reasons"]) == len(
        card.build_card_data(real_signal(monkeypatch), "CRYPTO")
        ["reasons"]) - 1


def test_forex_picture_never_draws_volume(monkeypatch):
    data = card.build_card_data(
        real_signal(monkeypatch, market="FOREX"), "FOREX")
    drawn = []
    card.render_card(data, recorder=drawn)

    assert drawn and not any("olume" in text for text in drawn)


def test_metal_symbols_get_their_own_variant(monkeypatch):
    for symbol in ("XAUUSD", "XAGUSD"):
        signal = real_signal(monkeypatch, market="FOREX", symbol=symbol,
                             close=2650.5, atr=5.0)
        data = card.build_card_data(signal, "FOREX")

        assert data["variant"] == "METALS"
        assert data["badge"] == "METALS · 15M"
        assert data["base"] == symbol[:3]
        assert "olume" not in " ".join(texts(data))
        assert card.render_card(data).startswith(PNG)


@pytest.mark.parametrize("symbol,base", [
    ("BTCUSDT", "BTC"), ("ETHUSDT", "ETH"), ("SOLUSDT", "SOL"),
    ("EURUSD", "EUR"), ("USDT", "USD"),
])
def test_base_asset(symbol, base):
    variant = "CRYPTO" if symbol.endswith("USDT") else "FOREX"

    assert card.base_asset(symbol, variant) == base


# ------------------------------------------------------------------
# 3. Statuses
# ------------------------------------------------------------------

@pytest.mark.parametrize("status,label,tone", [
    ("PENDING_ENTRY", "PENDING ENTRY", "amber"),
    ("ACTIVE", "ENTRY ACTIVATED", "green"),
    ("TP1", "TP1 REACHED", "green"),
    ("TP2", "TP2 REACHED", "green"),
    ("TP3", "TP3 REACHED", "green"),
    ("STOP_LOSS", "STOP LOSS", "red"),
    ("EXPIRED", "EXPIRED", "grey"),
    ("CANCELLED", "CANCELLED", "grey"),
])
def test_every_status_builds_and_renders(monkeypatch, status, label, tone):
    signal = real_signal(monkeypatch)
    data = card.build_card_data(signal, "CRYPTO", status)

    assert data["status_label"] == label and data["status_tone"] == tone
    assert card.render_card(data).startswith(PNG)


def test_reached_levels_follow_the_status(monkeypatch):
    signal = real_signal(monkeypatch)

    def reached(status):
        data = card.build_card_data(signal, "CRYPTO", status)

        return [i["key"] for i in data["levels"] if i["reached"]]

    assert reached("PENDING_ENTRY") == []
    assert reached("ACTIVE") == ["entry"]
    assert reached("TP2") == ["entry", "tp1", "tp2"]
    assert reached("STOP_LOSS") == ["entry", "stop"]
    assert reached("EXPIRED") == []


def test_unknown_status_is_refused(monkeypatch):
    with pytest.raises(ValueError):
        card.build_card_data(real_signal(monkeypatch), "CRYPTO", "WINNER")


# ------------------------------------------------------------------
# 4. Honest wording and missing data
# ------------------------------------------------------------------

JUDGEMENT = re.compile(
    r"negative|against|weak|fall|fell|declin|reversal|reject|warning|"
    r"bad|poor|guarantee|sure|profit(?!\.)", re.IGNORECASE)
FORBIDDEN = re.compile(
    r"support|resistance|\bBOS\b|CHoCH|order block|liquidity|\b(1M|5M|1H|"
    r"4H|1W)\b", re.IGNORECASE)


@pytest.mark.parametrize("market", ["CRYPTO", "FOREX"])
@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_no_invented_claims_or_judgement(monkeypatch, market, direction):
    signal = real_signal(monkeypatch, direction, market=market,
                         momentum=-2.0)
    joined = "\n".join(texts(card.build_card_data(signal, market)))

    assert "no points" in joined                       # neutral wording
    assert not FORBIDDEN.search(joined), FORBIDDEN.search(joined).group(0)
    found = JUDGEMENT.search(joined)
    assert not found, found.group(0)


def test_missing_fields_are_marked_not_invented():
    signal = {
        "strategy": config.M15_STRATEGY_ID, "symbol": "BTCUSDT",
        "direction": "LONG", "entry": 100.0, "stop_loss": 97.0,
        "tp1": 106.0, "tp2": 109.0, "tp3": 112.0,
        "time": NOW.isoformat(), "valid_until": "2026-12-08T10:30:00+00:00",
    }
    data = card.build_card_data(signal, "CRYPTO")
    joined = "\n".join(texts(data))

    assert data["analysis"]["rsi"] == "N/A" and data["analysis"]["atr"] == "N/A"
    assert data["analysis"]["trend"] == "N/A"
    assert data["score"]["value"] == "N/A" and not data["score"]["passed"]
    assert "None" not in joined and "nan" not in joined.lower()
    assert all(state == "na" for state, _ in data["reasons"])
    assert card.render_card(data).startswith(PNG)


def test_unreadable_times_become_na(monkeypatch):
    signal = dict(real_signal(monkeypatch), valid_until="garbage")
    data = card.build_card_data(signal, "CRYPTO")

    assert data["valid_until"] == "N/A"
    assert "Expires at the deadline" in data["invalidation"][0]


def test_rsi_is_a_number_and_a_zone_only(monkeypatch):
    signal = real_signal(monkeypatch, "SHORT", rsi=42.0, momentum=-1.0)
    data = card.build_card_data(signal, "CRYPTO")

    assert data["analysis"]["rsi"] == "42.00"
    assert data["analysis"]["rsi_zone"] == "(30 – 50)"
    assert not re.search(r"bullish|bearish", data["analysis"]["rsi"],
                         re.IGNORECASE)


# ------------------------------------------------------------------
# 5. The picture
# ------------------------------------------------------------------

def test_png_is_valid_and_sized_for_phones(monkeypatch):
    from PIL import Image

    start = time.time()
    png = card.render_signal_card(real_signal(monkeypatch), "CRYPTO")
    elapsed = time.time() - start
    image = Image.open(io.BytesIO(png))

    assert png.startswith(PNG) and image.format == "PNG"
    assert image.size == (card.WIDTH, card.HEIGHT)
    assert image.mode == "RGB"
    assert len(png) < 2_000_000
    assert elapsed < 5                                   # worker-thread job
    # Telegram photo limits: sides add up to <= 10000, ratio <= 20.
    assert sum(image.size) <= 10000 and max(image.size) / min(image.size) < 20


def test_every_displayed_value_is_drawn_from_the_data(monkeypatch):
    signal = real_signal(monkeypatch, "SHORT", close=1452.71, atr=6.0,
                         rsi=35.21, volume_ratio=0.32, momentum=-1.0)
    data = card.build_card_data(signal, "CRYPTO")
    drawn = []
    card.render_card(data, recorder=drawn)
    levels = {item["key"]: item for item in data["levels"]}

    for expected in (
        data["symbol"], data["badge"], data["direction"],
        data["status_label"], data["analysis"]["trend"],
        data["analysis"]["rsi"], data["analysis"]["atr"],
        data["score"]["value"], data["score"]["note"], data["rr"],
        data["stop_distance"], data["created"], data["valid_until"],
        levels["entry"]["price"], levels["stop"]["price"],
        levels["tp1"]["price"], levels["tp3"]["price"],
    ):
        assert expected in drawn, expected

    allowed = set(card.card_texts(data)) | {
        "MARKET", "SCOPE", "TRADING SIGNAL", "MARKET ANALYSIS (15M)",
        "QUALITY SCORE", "TRADE SETUP", "KEY REASONS", "RISK / REWARD",
        "STOP DISTANCE", "of entry", "Created:", "Valid until:",
        "INVALIDATION", "TREND", "RSI", "ATR",
    } | {"•  " + line for line in data["invalidation"]}
    extra = [t for t in drawn if t not in allowed]
    assert extra == [], extra
    assert "Volume: 0.32× SMA20 (no points)" in drawn


def test_reference_values_render_like_the_approved_design(monkeypatch):
    signal = real_signal(monkeypatch, "SHORT", symbol="ETHUSDT",
                         close=1452.71, atr=6.0, rsi=35.21,
                         volume_ratio=0.32, momentum=-1.0)
    data = card.build_card_data(signal, "CRYPTO")

    assert data["symbol"] == "ETHUSDT" and data["direction"] == "SHORT"
    assert data["analysis"]["trend"] == "BEARISH"
    assert data["analysis"]["rsi_zone"] == "(30 – 50)"
    assert data["levels"][0]["price"] == "1,452.71"
    assert data["status_label"] == "PENDING ENTRY"
    assert data["status_sub"] == "(FIXED PRICE)"
    assert data["footer"] == "PAPER ONLY"


def test_fonts_and_license_are_bundled():
    for name in card.FONT_FILES.values():
        assert (card.FONT_DIR / name).stat().st_size > 100_000

    assert "SIL OPEN FONT LICENSE" in (
        card.FONT_DIR / "LICENSE-Inter.txt").read_text().upper() or \
        "OFL" in (card.FONT_DIR / "LICENSE-Inter.txt").read_text()


def test_card_module_has_no_hard_coded_numbers():
    allowed = ("15M", "15m", "EMA20", "SMA20", "TP1", "TP2", "TP3",
               "tp1", "tp2", "tp3", "1 : ", ".2f", ".2f}", "%Y-%m-%d",
               "%H:%M:%S", "%H:%M", "(0", "M15_SIGNAL_CARD", "SL = ",
               "RGB", "RGBA", "uint8", "L", "LANCZOS", "PNG", "(+",
               "Inter-Regular.otf", "Inter-SemiBold.otf", "Inter-Bold.otf",
               "Inter-BoldItalic.otf", "1", "0")
    tree = ast.parse((ROOT / "signal_card.py").read_text())
    docstrings = set()

    for owner in ast.walk(tree):
        if isinstance(owner, (ast.Module, ast.FunctionDef,
                              ast.AsyncFunctionDef, ast.ClassDef)):
            first = owner.body[0] if owner.body else None

            if (isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)):
                docstrings.add(id(first.value))

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant)
                and isinstance(node.value, str)) or id(node) in docstrings:
            continue

        text = node.value

        for token in sorted(allowed, key=len, reverse=True):
            text = text.replace(token, "")

        assert not re.search(r"\d", text), node.value


# ------------------------------------------------------------------
# 6. Caption
# ------------------------------------------------------------------

@pytest.mark.parametrize("market", ["CRYPTO", "FOREX"])
@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_caption_fits_and_carries_the_levels(monkeypatch, market, direction):
    signal = real_signal(monkeypatch, direction, market=market)
    caption = card.card_caption(signal, market)
    plain = strip_tags(caption)

    assert len(caption) < 1024
    for key in ("entry", "stop_loss", "tp1", "tp2", "tp3"):
        assert f"<code>{format_price(signal[key])}</code>" in caption
    assert "Valid until: 2026-12-08 10:30:00 UTC" in plain
    assert "no reaction time is guaranteed" in plain
    assert "PAPER ONLY" in plain and "not a probability of profit" in plain
    for tag in ("b", "code"):
        assert caption.count(f"<{tag}>") == caption.count(f"</{tag}>")


def test_caption_is_escaped(monkeypatch):
    signal = dict(real_signal(monkeypatch), symbol="A&B<C>")
    caption = card.card_caption(signal, "CRYPTO")

    assert "A&amp;B&lt;C&gt;" in caption and "A&B<C>" not in caption


# ------------------------------------------------------------------
# 7. Telegram: card first, text as fallback
# ------------------------------------------------------------------

@pytest.fixture
def bot(tmp_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeTokenValue")
    import main

    return main


class PhotoBot:
    """Fake Telegram bot recording photos and messages."""

    def __init__(self, photo_errors=(), message_errors=()):
        self.photo_errors = list(photo_errors)
        self.message_errors = list(message_errors)
        self.photos, self.messages = [], []

    async def send_photo(self, **kw):
        kw["bytes"] = kw["photo"].read()
        self.photos.append(kw)

        if self.photo_errors:
            error = self.photo_errors.pop(0)

            if error is not None:
                raise error

    async def send_message(self, **kw):
        self.messages.append(kw)

        if self.message_errors:
            error = self.message_errors.pop(0)

            if error is not None:
                raise error


def named(name, text=""):
    return type(name, (Exception,), {})(text)


def delivery(monkeypatch, **frame):
    signal = real_signal(monkeypatch, **frame)

    return format_m15_delivery(signal, "CRYPTO")


def send(bot_module, fake, message, timely=lambda: True, chat=7):
    return asyncio.run(bot_module.send_m15_message(
        App(fake), chat, message, timely))


def test_delivery_message_is_a_normal_string_with_the_signal(monkeypatch):
    signal = real_signal(monkeypatch)
    message = format_m15_delivery(signal, "crypto")

    assert isinstance(message, M15Message) and isinstance(message, str)
    assert message == format_m15_signal(signal, "CRYPTO")
    assert message.signal["entry"] == signal["entry"]
    assert message.market == "CRYPTO"
    assert strip_tags(message).startswith("📊 MARKETSCOPE")


def test_card_is_sent_as_a_photo_with_a_caption(bot, monkeypatch):
    fake = PhotoBot()
    message = delivery(monkeypatch)

    assert send(bot, fake, message) == ob.D_SENT
    assert fake.messages == [] and len(fake.photos) == 1
    photo = fake.photos[0]
    assert photo["chat_id"] == 7 and photo["parse_mode"] == "HTML"
    assert photo["bytes"].startswith(PNG)
    assert "<code>" in photo["caption"] and len(photo["caption"]) < 1024


def test_card_is_built_once_for_all_recipients(bot, monkeypatch):
    calls = []
    real = card.render_signal_card
    monkeypatch.setattr(card, "render_signal_card",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    fake = PhotoBot()
    message = delivery(monkeypatch)

    for chat in (1, 2, 3):
        assert send(bot, fake, message, chat=chat) == ob.D_SENT

    assert len(calls) == 1 and [p["chat_id"] for p in fake.photos] == [1, 2, 3]


def test_render_error_falls_back_to_the_text_message(bot, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("font missing")

    monkeypatch.setattr(card, "render_signal_card", boom)
    fake = PhotoBot()
    message = delivery(monkeypatch)

    assert send(bot, fake, message) == ob.D_SENT
    assert fake.photos == [] and len(fake.messages) == 1
    assert fake.messages[0]["text"] == str(message)
    assert fake.messages[0]["parse_mode"] == "HTML"


def test_missing_pillow_falls_back_to_the_text_message(bot, monkeypatch):
    def no_pillow(*a, **k):
        raise ImportError("No module named 'PIL'")

    monkeypatch.setattr(card, "render_signal_card", no_pillow)
    fake = PhotoBot()

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_SENT
    assert fake.photos == [] and len(fake.messages) == 1


def test_missing_font_falls_back_to_the_text_message(bot, monkeypatch):
    monkeypatch.setattr(card, "FONT_DIR", ROOT / "does-not-exist")
    fake = PhotoBot()

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_SENT
    assert fake.photos == [] and len(fake.messages) == 1


def test_switch_off_keeps_the_text_message(bot, monkeypatch):
    monkeypatch.setenv("M15_SIGNAL_CARD", "0")
    fake = PhotoBot()

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_SENT
    assert fake.photos == [] and len(fake.messages) == 1


def test_plain_text_message_without_a_signal_is_unchanged(bot):
    fake = PhotoBot()

    assert send(bot, fake, "<b>x</b>") == ob.D_SENT
    assert fake.photos == [] and fake.messages[0]["text"] == "<b>x</b>"


def test_rejected_photo_falls_back_to_text_without_duplicates(
        bot, monkeypatch):
    fake = PhotoBot(photo_errors=[named("BadRequest",
                                        "Photo_invalid_dimensions")])

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_SENT
    assert len(fake.photos) == 1 and len(fake.messages) == 1


def test_caption_markup_error_retries_the_photo_in_plain_text(
        bot, monkeypatch):
    fake = PhotoBot(photo_errors=[named("BadRequest",
                                        "Can't parse entities")])

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_SENT
    assert len(fake.photos) == 2 and fake.messages == []
    assert fake.photos[0]["parse_mode"] == "HTML"
    assert fake.photos[1]["parse_mode"] is None
    assert "<code>" not in fake.photos[1]["caption"]


@pytest.mark.parametrize("error", ["TimedOut", "NetworkError", "OSError"])
def test_unknown_photo_outcome_is_never_resent(bot, monkeypatch, error):
    fake = PhotoBot(photo_errors=[named(error, "boom")])

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_UNKNOWN
    assert len(fake.photos) == 1 and fake.messages == []


def test_blocked_user_is_reported_and_not_retried(bot, monkeypatch):
    from telegram.error import Forbidden

    marked = []
    monkeypatch.setattr(bot.db, "mark_subscriber_blocked",
                        lambda chat_id: marked.append(chat_id))
    fake = PhotoBot(photo_errors=[Forbidden("blocked")])

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_BLOCKED
    assert marked == [7] and len(fake.photos) == 1 and fake.messages == []


def test_flood_control_retries_the_photo(bot, monkeypatch):
    from telegram.error import RetryAfter

    async def instant(_):
        return None

    monkeypatch.setattr(bot.asyncio, "sleep", instant)
    fake = PhotoBot(photo_errors=[RetryAfter(1), None])

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_SENT
    assert len(fake.photos) == 2 and fake.messages == []


def test_time_rule_is_still_checked_before_the_photo(bot, monkeypatch):
    fake = PhotoBot()

    assert send(bot, fake, delivery(monkeypatch),
                timely=lambda: False) == ob.D_LATE
    assert fake.photos == [] and fake.messages == []


def test_repeated_rejections_end_as_failed(bot, monkeypatch):
    bad = named("BadRequest", "chat not found")
    fake = PhotoBot(photo_errors=[bad], message_errors=[bad])

    assert send(bot, fake, delivery(monkeypatch)) == ob.D_FAILED


@pytest.mark.pending_model
def test_signal_goes_through_the_outbox_as_a_card(bot, monkeypatch, tmp_db):
    from test_m15_outbox import sql as run_sql

    monkeypatch.setattr(config, "STRATEGY_MODE", "M15_ONLY")
    monkeypatch.setitem(config.COOLDOWN_MINUTES, "CRYPTO", 0)
    with_crafted(monkeypatch, crafted("LONG", close=100.0, atr=2.0))
    import signal_engine_15m as eng
    import publish_15m

    signal = eng.analyze_symbol_15m(
        "BTCUSDT", "CRYPTO", lambda s: pd.DataFrame(), FIRST_SCAN)
    monkeypatch.setattr(st, "utc_now", lambda: FIRST_SCAN.to_pydatetime())
    monkeypatch.setattr(publish_15m, "crypto_quote", QUOTE)
    monkeypatch.setattr(pd.Timestamp, "now",
                        classmethod(lambda cls, tz=None: FIRST_SCAN))
    monkeypatch.setattr(bot, "get_subscribers", lambda: [11, 12])
    monkeypatch.setattr(bot, "BROADCAST_DELAY_SECONDS", 0)
    fake = PhotoBot()

    asyncio.run(bot.publish_new_signals(App(fake), [signal], "CRYPTO"))

    assert [p["chat_id"] for p in fake.photos] == [11, 12]
    assert fake.messages == []
    assert all(p["bytes"].startswith(PNG) for p in fake.photos)
    sid = run_sql(tmp_db, "SELECT id FROM tracked_signals")[0]["id"]
    assert ob.get(sid)["state"] == ob.SENT
    # The picture shows the registered payload, not the raw scan result.
    payload = ob.decode_payload(ob.get(sid)["payload"])
    expected = card.render_signal_card(payload, "CRYPTO")
    assert fake.photos[0]["bytes"] == expected
