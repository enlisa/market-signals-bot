"""Visual format, status wording and Telegram-HTML validity."""
from html.parser import HTMLParser

import pytest

import config
import notifications as nt
import tools_examples as ex

ALLOWED_TAGS = {"b", "code"}


class Checker(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack, self.errors = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in ALLOWED_TAGS:
            self.errors.append(f"tag {tag}")
        if self.stack:
            self.errors.append(f"nested {tag}")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(f"unbalanced {tag}")


def assert_valid_html(text):
    c = Checker()
    c.feed(text)
    c.close()
    assert not c.errors and not c.stack, c.errors
    assert len(text) < 4096
    # no raw angle brackets or bare ampersands outside tags/entities
    import re
    bare = re.sub(r"</?(b|code)>", "", text)
    bare = re.sub(r"&(amp|lt|gt);", "", bare)
    assert "<" not in bare and ">" not in bare and "&" not in bare


@pytest.fixture(scope="module")
def messages():
    return dict(ex.examples())


def test_every_example_is_valid_telegram_html(messages):
    assert len(messages) == 11
    for text in messages.values():
        assert_valid_html(text)


def test_exact_titles_and_emoji_order(messages):
    m = list(messages.values())  # signals, activation, TP1-3, SL, BE
    expected = [
        "📡 🔵 SIGNAL PUBLISHED — ENTRY ACTIVE",
        "📡 🔵 SIGNAL PUBLISHED — ENTRY ACTIVE",
        "⏳ 🔵 SIGNAL PUBLISHED — PENDING ENTRY",
        "🟢 ✅ ENTRY ACTIVATED",
        "🎯 🟢 TP1 REACHED",
        "🥈 💚 TP2 REACHED",
        "🏆 🚀 TP3 REACHED — FULL WIN",
        "🛑 🔴 STOP LOSS — LOSS",
        "🤝 🟡 BREAK EVEN",
        "⏰ ⚪ ENTRY NOT FILLED — EXPIRED",
        "⚠️ ⏰ DELAYED ALERT",
    ]
    for want, text in zip(expected[:9], m[:9]):
        assert f"<b>{want}</b>" in text, want
    assert "<b>⏰ ⚪ ENTRY NOT FILLED — EXPIRED</b>" in messages[
        "8. Expired entry"]
    assert "<b>⚠️ ⏰ DELAYED ALERT</b>" in messages["9. Delayed alert"]


def test_signal_messages_show_key_fields_in_bold_and_code(messages):
    for key in ("1. Crypto MARKET signal", "2. Forex PAPER_REFERENCE signal",
                "3. LIMIT pending signal"):
        text = messages[key]
        for label in ("Symbol: <b>", "Direction: <b>", "🎯 Entry: <code>",
                      "🛑 Stop Loss: <code>", "🟢 TP1: <code>",
                      "💚 TP2: <code>", "🏆 TP3: <code>"):
            assert label in text, (key, label)


def test_active_and_pending_entries_are_distinguished(messages):
    market = messages["1. Crypto MARKET signal"]
    forex = messages["2. Forex PAPER_REFERENCE signal"]
    limit = messages["3. LIMIT pending signal"]

    assert "CRYPTO PAPER MARKET ENTRY" in market and "Position: ACTIVE" in market
    assert "FOREX PAPER REFERENCE ENTRY" in forex and "Position: ACTIVE" in forex
    assert "PAPER LIMIT ENTRY" in limit and "Position: PENDING" in limit
    assert "PENDING" not in market + forex
    assert "ACTIVE" not in limit.split("Position:")[0]


def test_partial_targets_are_not_full_wins(messages):
    for key in ("5a. TP1", "5b. TP2"):
        text = messages[key]
        assert "FULL WIN" not in text and "PARTIAL" in text
        assert "R (paper" not in text           # no realised R yet
    full = messages["5c. TP3 (confirmed closure)"]
    assert "FULL WIN" in full and "result: FINAL" in full
    assert "+3.00R" in full


def test_unconfirmed_tp3_is_not_a_full_win():
    s = ex.sig("CRYPTO", "MARKET", tp3_hit=1, status="ACTIVE")
    text = nt.format_event_message(ex.ev("TP3", s), now=ex.NOW)

    assert "FULL WIN" not in text and "R (paper" not in text


def test_stop_loss_break_even_and_expiry_wording(messages):
    loss = messages["6. Stop loss"]
    be = messages["7. Break-even"]
    expired = messages["8. Expired entry"]

    assert "-1.00R" in loss and "LOSS" in loss
    assert "BREAK EVEN" in be and "LOSS" not in be.replace("not a loss", "")
    assert "0.00R" in be
    assert "not a loss" in expired and "Position: NOT OPENED" in expired
    assert "STOP LOSS" not in expired and "R (paper" not in expired
    assert "💰" not in expired


def test_delayed_alert_shows_both_times(messages):
    text = messages["9. Delayed alert"]

    assert "Event time: 2026-12-09 13:20 UTC" in text
    assert "Notified: 2026-12-09 14:30 UTC" in text
    assert "NOT a live update" in text


def test_no_fictional_profit_amounts(messages):
    for text in messages.values():
        assert "$" not in text and "%" not in text.replace("%)", "")


def test_emoji_use_is_restrained(messages):
    import re
    emoji = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐-⭕]")
    for text in messages.values():
        assert len(emoji.findall(text)) <= 32


def test_html_escaping_of_hostile_values():
    s = ex.sig("CRYPTO", "MARKET", symbol='A<b>&"x"</b>', tp1_hit=1)
    for text in (nt.format_event_message(ex.ev("TP1", s), now=ex.NOW),
                 nt.format_signal_message(s, "CRYPTO")):
        assert_valid_html(text)
        assert "A&lt;b&gt;&amp;" in text


def test_dashboard_title_and_html(messages):
    import signal_tracker as st
    text = nt.format_dashboard_message("ALL MARKETS", st._summarise([], []))
    assert "<b>📊 PERFORMANCE REPORT · ALL MARKETS</b>" in text
    assert_valid_html(text)
