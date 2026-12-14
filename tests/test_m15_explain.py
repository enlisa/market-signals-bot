"""
Telegram message of a 15M-ONLY signal: sections, explanations and honesty.

Every explanation must be backed by a field the signal really carries. The
consistency tests build SIGNALS WITH THE REAL STRATEGY (`analyze_15m` on a
crafted indicator frame) and check each sentence against the indicator
values of the last candle, so a change of the scoring rules that is not
followed by the text fails here.

No network, no real database; the strategy, config, DB and outbox are not
modified by the message.
"""
import ast
import html
import re
from pathlib import Path

import pandas as pd
import pytest

import config
import explain_15m as ex
import strategy_15m as strat
from notifications import strip_tags
from notifications_15m import format_m15_signal
from test_m15_strategy import NOW, crafted, with_crafted

ROOT = Path(__file__).resolve().parent.parent

SECTIONS_CRYPTO = (
    "MARKET ANALYSIS", "TREND (15M)", "MOMENTUM", "VOLUME",
    "CANDLE CONFIRMATION", "ENTRY REASON", "TRADE SETUP", "INVALIDATION",
    "QUALITY SCORE",
)


def real_signal(monkeypatch, direction="LONG", market="CRYPTO", edit=None,
                **frame):
    """A signal produced by the real strategy; returns (signal, last row)."""
    df = crafted(direction, **frame)

    if edit:
        edit(df)

    with_crafted(monkeypatch, df)
    signal, reason, _ = strat.analyze_15m(
        pd.DataFrame(), "BTCUSDT" if market == "CRYPTO" else "EURUSD",
        market, NOW)
    assert reason == "qualified", reason
    signal["time"] = NOW.isoformat()

    return signal, df


def lines_of(text):
    return strip_tags(text).splitlines()


def line_with(text, prefix):
    found = [x for x in lines_of(text) if x.startswith(prefix)]
    assert len(found) == 1, (prefix, found)

    return found[0]


def positions(text, names):
    plain = strip_tags(text)

    return [plain.index(name) for name in names]


# ------------------------------------------------------------------
# 1. Structure
# ------------------------------------------------------------------

@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_crypto_message_has_all_sections_in_order(monkeypatch, direction):
    signal, _ = real_signal(monkeypatch, direction)
    text = format_m15_signal(signal, "CRYPTO")
    order = positions(text, SECTIONS_CRYPTO)

    assert order == sorted(order)
    for needle in ("15M", "BTCUSDT", "Entry:", "Stop Loss:", "TP1:",
                   "TP2:", "TP3:", "Created:", "Valid until:", "FIXED",
                   "PAPER ONLY", "PENDING", "ENTRY ACTIVATED",
                   "heuristic", "not a probability of profit"):
        assert needle in strip_tags(text), needle


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_forex_message_has_its_own_layout_without_volume(
        monkeypatch, direction):
    signal, _ = real_signal(monkeypatch, direction, market="FOREX")
    text = format_m15_signal(signal, "FOREX")
    plain = strip_tags(text)

    assert "FOREX" in plain and "EURUSD" in plain
    assert "VOLUME" not in plain
    assert "volume" not in plain.lower()
    assert "SMA20" not in plain
    assert "normalised to 100 from 90 available points" in plain
    for name in SECTIONS_CRYPTO:
        if name != "VOLUME":
            assert name in plain, name


def test_crypto_message_shows_volume_and_no_normalisation(monkeypatch):
    signal, _ = real_signal(monkeypatch)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "VOLUME" in plain
    assert "its SMA20" in plain
    assert "normalised" not in plain


def test_header_levels_and_times_come_from_the_signal(monkeypatch):
    signal, _ = real_signal(monkeypatch)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert f"Entry: {signal['entry']:,.2f}" in plain
    assert f"Stop Loss: {signal['stop_loss']:,.2f}" in plain
    assert "Valid until: 2026-12-08 10:30:00 UTC" in plain
    assert "Closed 15M candle: 10:00–10:15 UTC" in plain
    assert "Expires at 2026-12-08 10:30:00 UTC" in plain


# ------------------------------------------------------------------
# 2. Every explanation is consistent with the real indicator values
# ------------------------------------------------------------------

def last_index(df):
    return len(df) - 1


def no_slope(df):
    i = last_index(df)
    sign = 1 if df["trend"].iloc[-1] == "BULLISH" else -1
    df.loc[i - config.M15_EMA_SLOPE_LOOKBACK, "ema20"] = (
        df["ema20"].iloc[-1] + sign * 1.0)


def candle_against(df):
    i = last_index(df)
    sign = 1 if df["trend"].iloc[-1] == "BULLISH" else -1
    df.loc[i, "open"] = df["close"].iloc[-1] + sign * 0.5


VARIATIONS = {
    "all_points": {},
    "no_rsi_momentum": {"momentum": -2.0},
    "no_candle_points": {"edit": candle_against},
    "no_candle_no_momentum": {"edit": candle_against, "momentum": -2.0},
    "no_slope": {"edit": no_slope},
    "weak_volume": {"volume_ratio": 0.5},
    "partial_volume": {"volume_ratio": 1.1},
    "partial_extension": {"atr": 0.6},
    "no_extension_points": {"atr": 0.5},
    "slope_volume_momentum": {"edit": no_slope, "volume_ratio": 0.5,
                              "momentum": -2.0},
}


def check_factor_line(text, key, label_prefix, points_map):
    got = points_map[key]
    full = config.M15_SCORE_WEIGHTS[key]
    line = line_with(text, f"• {label_prefix}")

    if got > 0:
        assert f"+{got:g} of {full:g}" in line, line
    else:
        assert f"no points (0 of {full:g})" in line, line


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("name", sorted(VARIATIONS))
def test_each_sentence_matches_the_real_points_and_indicators(
        monkeypatch, direction, name):
    signal, df = real_signal(monkeypatch, direction, **VARIATIONS[name])
    text = format_m15_signal(signal, "CRYPTO")
    plain = strip_tags(text)
    pts = signal["score_breakdown"]
    last = df.iloc[-1]
    sign = 1 if direction == "LONG" else -1

    check_factor_line(plain, "trend", "EMA alignment", pts)
    check_factor_line(plain, "ema_position", "EMA20 position", pts)
    check_factor_line(plain, "ema_slope", "EMA20 slope", pts)
    check_factor_line(plain, "extension", "Extension from EMA20", pts)
    check_factor_line(plain, "rsi", "RSI band", pts)
    check_factor_line(plain, "rsi_momentum", "RSI momentum", pts)
    check_factor_line(plain, "volume", "Volume ", pts)
    check_factor_line(plain, "atr_quality", "ATR ", pts)
    check_factor_line(plain, "candle", "Candle ·", pts)

    # What each scored sentence claims is true of the real candle.
    earlier = float(df["ema20"].iloc[-1 - config.M15_EMA_SLOPE_LOOKBACK])
    distance = sign * (last["close"] - last["ema20"]) / last["atr14"]
    claims = {
        "ema_position": sign * (last["close"] - last["ema20"]) > 0,
        "ema_slope": sign * (last["ema20"] - earlier) > 0,
        "rsi_momentum": sign * last["rsi_momentum"] > 0,
        "candle": sign * (last["close"] - last["open"]) > 0,
        "volume": last["volume_ratio"] >= 0.8,
        "trend": last["trend"] == ("BULLISH" if sign == 1 else "BEARISH"),
    }

    for key, true in claims.items():
        assert (pts[key] > 0) == bool(true), key

    scored_extension = pts["extension"] > 0
    assert scored_extension == (0 <= distance <= config.M15_EXTENSION_PARTIAL)

    if pts["extension"] >= config.M15_SCORE_WEIGHTS["extension"]:
        assert distance <= config.M15_EXTENSION_FULL
        assert f"within {config.M15_EXTENSION_FULL:g} ATR" in plain
    elif scored_extension:
        assert f"within {config.M15_EXTENSION_PARTIAL:g} ATR" in plain

    # Entry reason lists exactly what scored and what did not.
    scored, zero = ex.scored_factors(pts)
    reason = line_with(plain, "• Scored:")
    assert all(item in reason for item in scored)

    if zero:
        without = line_with(plain, "• Factors without points:")
        assert all(item in without for item in zero)
    else:
        assert "Factors without points" not in plain


def test_volume_ratio_shown_is_the_signals_value(monkeypatch):
    signal, df = real_signal(monkeypatch, volume_ratio=1.37)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "Volume 1.37× its SMA20" in plain


def test_atr_and_rsi_shown_are_the_signals_values(monkeypatch):
    signal, _ = real_signal(monkeypatch, rsi=61.25)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "RSI: 61.25" in plain
    assert f"ATR {signal['atr_percent']:.2f}% of price" in plain


# ------------------------------------------------------------------
# 3. Neutral wording, no invented claims
# ------------------------------------------------------------------

JUDGEMENT = re.compile(
    r"negative|against|weak|fall|fell|declin|bearish momentum|"
    r"bullish momentum|reversal|reject|warning|bad|poor",
    re.IGNORECASE)


def test_zero_points_are_reported_neutrally(monkeypatch):
    signal, _ = real_signal(
        monkeypatch, "LONG", momentum=-2.0, edit=candle_against)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "RSI momentum · no points (0 of 7)" in plain
    assert "Candle · no points (0 of 5)" in plain
    assert "Factors without points: RSI momentum, Candle." in plain
    assert not JUDGEMENT.search(plain), JUDGEMENT.search(plain).group(0)


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_no_judgement_words_in_any_variation(monkeypatch, direction):
    for name, change in VARIATIONS.items():
        signal, _ = real_signal(monkeypatch, direction, **change)
        plain = strip_tags(format_m15_signal(signal, "CRYPTO"))
        found = JUDGEMENT.search(plain)

        assert not found, (name, found.group(0))


FORBIDDEN = re.compile(
    r"support|resistance|\bBOS\b|CHoCH|order block|liquidity|fair value|"
    r"supply zone|demand zone|\b(1M|5M|1H|4H|1W)\b|multi-timeframe|"
    r"guarantee[ds]? (a )?(profit|win)",
    re.IGNORECASE)


@pytest.mark.parametrize("market", ["CRYPTO", "FOREX"])
@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_no_invented_market_structure_or_other_timeframes(
        monkeypatch, market, direction):
    signal, _ = real_signal(monkeypatch, direction, market=market)
    plain = strip_tags(format_m15_signal(signal, market))
    found = FORBIDDEN.search(plain)

    assert not found, found.group(0)


def test_rsi_is_never_labelled_bullish_or_bearish(monkeypatch):
    signal, _ = real_signal(monkeypatch, "SHORT", rsi=42.0, momentum=2.0)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "RSI: 42.00" in plain
    for line in lines_of(plain):
        if "RSI" in line and "trend" not in line.lower():
            assert not re.search(r"bullish|bearish", line, re.I), line


def test_rsi_outside_the_entry_zone_is_a_plain_number():
    signal = {
        "strategy": config.M15_STRATEGY_ID, "symbol": "BTCUSDT",
        "direction": "LONG", "entry": 100.0, "stop_loss": 97.0,
        "tp1": 106.0, "tp2": 109.0, "tp3": 112.0, "rsi": 42.0,
        "quality_score": 80.0, "time": NOW.isoformat(),
        "valid_until": "2026-12-08T10:30:00+00:00",
    }
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "RSI: 42.00" in plain
    assert "entry zone" not in plain.split("RSI: 42.00")[1].split("\n")[0]
    assert "RSI inside the LONG entry zone" not in plain


def test_entry_reason_claims_only_what_the_breakdown_supports():
    signal = {
        "strategy": config.M15_STRATEGY_ID, "symbol": "BTCUSDT",
        "direction": "LONG", "entry": 100.0, "stop_loss": 97.0,
        "tp1": 106.0, "tp2": 109.0, "tp3": 112.0, "rsi": 61.5,
        "quality_score": 83.0, "time": NOW.isoformat(),
        "valid_until": "2026-12-08T10:30:00+00:00",
    }
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "close on the trade side of the EMA20" not in plain
    assert "15M trend aligned" not in plain
    assert "RSI inside the LONG entry zone (50–70)" in plain     # RSI value


# ------------------------------------------------------------------
# 4. Missing data is never invented
# ------------------------------------------------------------------

def bare_signal():
    return {
        "strategy": config.M15_STRATEGY_ID, "symbol": "BTCUSDT",
        "direction": "SHORT", "entry": 100.0, "stop_loss": 103.0,
        "tp1": 94.0, "tp2": 91.0, "tp3": 88.0, "quality_score": 80.0,
        "time": NOW.isoformat(),
        "valid_until": "2026-12-08T10:30:00+00:00",
    }


def test_signal_without_explanatory_fields_still_renders_honestly():
    plain = strip_tags(format_m15_signal(bare_signal(), "CRYPTO"))

    assert "RSI: not available" in plain
    assert "Volume · not available" in plain
    assert "not available" in plain
    assert "None" not in plain and "nan" not in plain.lower()
    assert "Closed 15M candle" not in plain          # no times: no line
    assert "SMA20" not in plain                       # no ratio: no number
    assert "Market data summary not available" in plain


@pytest.mark.parametrize("breakdown", [
    None, "", "not json", "[1, 2]", [], {}, {"trend": "x"}, 5,
])
def test_garbage_breakdown_never_breaks_the_message(breakdown):
    signal = dict(bare_signal(), score_breakdown=breakdown)
    text = format_m15_signal(signal, "CRYPTO")

    assert "QUALITY SCORE" in text and "None" not in text


def test_json_string_breakdown_is_understood(monkeypatch):
    import json

    signal, _ = real_signal(monkeypatch)
    as_text = dict(signal, score_breakdown=json.dumps(
        signal["score_breakdown"]))

    assert (strip_tags(format_m15_signal(as_text, "CRYPTO"))
            == strip_tags(format_m15_signal(signal, "CRYPTO")))


def test_candle_times_that_cannot_be_read_are_left_out(monkeypatch):
    signal, _ = real_signal(monkeypatch)
    signal["candle_open"] = "garbage"
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "Closed 15M candle" not in plain


# ------------------------------------------------------------------
# 5. Telegram safety
# ------------------------------------------------------------------

@pytest.mark.parametrize("market", ["CRYPTO", "FOREX"])
@pytest.mark.parametrize("variation", sorted(VARIATIONS))
def test_message_fits_telegram_and_html_is_balanced(
        monkeypatch, market, variation):
    change = dict(VARIATIONS[variation])

    if market == "FOREX":
        change.pop("volume_ratio", None)

    signal, _ = real_signal(monkeypatch, "LONG", market=market, **change)
    text = format_m15_signal(signal, market)

    assert len(text) < 4000
    for tag in ("b", "code"):
        assert text.count(f"<{tag}>") == text.count(f"</{tag}>")
    # Every angle bracket left in the text is one of the two tags we use.
    leftovers = re.sub(r"</?(b|code)>", "", text)
    assert "<" not in leftovers and ">" not in leftovers.replace("&gt;", "")


def test_text_is_escaped_for_telegram_html(monkeypatch):
    signal, _ = real_signal(monkeypatch)
    signal["symbol"] = "A&B<C>"
    signal["strategy"] = "X<Y>"
    text = format_m15_signal(signal, "CRYPTO")

    assert "A&amp;B&lt;C&gt;" in text
    assert "X&lt;Y&gt;" in text
    assert "&gt; EMA50" in text                       # EMA20 > EMA50 shown


def test_plain_text_fallback_keeps_the_content(monkeypatch):
    signal, _ = real_signal(monkeypatch)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "<" not in plain and "EMA20 > EMA50 > EMA200" in plain
    assert html.unescape(plain) == plain


# ------------------------------------------------------------------
# 6. Numbers come from the configuration
# ------------------------------------------------------------------

def test_numbers_follow_the_configuration(monkeypatch):
    signal, _ = real_signal(monkeypatch)
    monkeypatch.setattr(config, "M15_RSI_LONG", (45.0, 75.0))
    monkeypatch.setattr(config, "M15_MIN_SCORE", 65.0)
    monkeypatch.setattr(config, "M15_EMA_SLOPE_LOOKBACK", 5)
    monkeypatch.setattr(config, "M15_EXTENSION_FULL", 0.9)
    monkeypatch.setattr(config, "M15_MIN_REACTION_MINUTES", 4)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "(45–75)" in plain
    assert "minimum 65" in plain
    assert "over 5 candles" in plain
    assert "at least 4 min" in plain
    assert "(50–70)" not in plain


def test_scoring_weights_in_the_text_follow_the_configuration(monkeypatch):
    signal, _ = real_signal(monkeypatch)
    weights = dict(config.M15_SCORE_WEIGHTS, rsi_momentum=9)
    monkeypatch.setattr(config, "M15_SCORE_WEIGHTS", weights)
    signal["score_breakdown"] = dict(signal["score_breakdown"],
                                     rsi_momentum=9.0)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))

    assert "RSI momentum · +9 of 9" in plain


def test_message_modules_have_no_hard_coded_strategy_numbers():
    allowed = ("15M", "15m", "EMA20", "EMA50", "EMA200", "SMA20", "TP1",
               "TP2", "TP3", "1:", "100", ".2f", "(0")

    for name in ("notifications_15m.py", "explain_15m.py"):
        tree = ast.parse((ROOT / name).read_text())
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
                    and isinstance(node.value, str)):
                continue

            if id(node) in docstrings:
                continue

            text = node.value

            for token in sorted(allowed, key=len, reverse=True):
                text = text.replace(token, "")

            assert not re.search(r"\d", text), (name, node.value)


def test_message_never_names_non_15m_timeframes_in_the_sources():
    for name in ("notifications_15m.py", "explain_15m.py"):
        source = (ROOT / name).read_text()

        assert not re.search(
            r"""["'](1m|3m|5m|30m|1h|2h|4h|1d|1w|1min|5min)["']""", source)


# ------------------------------------------------------------------
# 7. Compatibility
# ------------------------------------------------------------------

def test_legacy_messages_are_unchanged_by_the_new_modules():
    import notifications

    source = (ROOT / "notifications.py").read_text()

    assert "explain_15m" not in source and "notifications_15m" not in source
    assert callable(notifications.format_signal_message)


def test_previous_style_payloads_keep_rendering():
    old = {
        "strategy": config.M15_STRATEGY_ID, "symbol": "BTCUSDT",
        "direction": "LONG", "entry": 100.0, "stop_loss": 97.0,
        "tp1": 106.0, "tp2": 109.0, "tp3": 112.0, "rsi": 61.5,
        "quality_score": 83.0, "time": NOW.isoformat(),
        "valid_until": "2026-12-08T10:30:00+00:00",
        "risk_reward": config.TP_MULTIPLES[-1],
    }
    plain = strip_tags(format_m15_signal(old, "CRYPTO"))

    assert "1:4" in plain and "2R / 3R / 4R" in plain
    assert "1.5 × ATR(15m)" in plain and "at least 2 min" in plain
    assert "no reaction time is guaranteed" in plain


# ------------------------------------------------------------------
# 8. Layout: short summary, ATR in MARKET ANALYSIS, trend explained once
# ------------------------------------------------------------------

def section_text(plain, title, following):
    start = plain.index(title)

    return plain[start:plain.index(following, start)]


@pytest.mark.parametrize("market", ["CRYPTO", "FOREX"])
@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_atr_quality_is_in_market_analysis_not_in_momentum(
        monkeypatch, market, direction):
    signal, _ = real_signal(monkeypatch, direction, market=market)
    plain = strip_tags(format_m15_signal(signal, market))
    analysis = section_text(plain, "MARKET ANALYSIS", "TREND (15M)")
    momentum = section_text(plain, "MOMENTUM", "CANDLE CONFIRMATION")

    assert "ATR " in analysis and "of 15" in analysis
    assert "ATR" not in momentum
    assert plain.count("ATR quality") <= 1


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_trend_is_summarised_once_and_explained_in_trend(
        monkeypatch, direction):
    signal, _ = real_signal(monkeypatch, direction)
    plain = strip_tags(format_m15_signal(signal, "CRYPTO"))
    analysis = section_text(plain, "MARKET ANALYSIS", "TREND (15M)")
    trend = section_text(plain, "TREND (15M)", "MOMENTUM")
    shape = "EMA20 > EMA50 > EMA200" if direction == "LONG" \
        else "EMA20 < EMA50 < EMA200"

    assert "EMA" not in analysis                       # summary only
    assert "15M trend: " in analysis
    assert shape in trend
    assert plain.count(shape) == 1                     # no repetition
