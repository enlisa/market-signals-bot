"""
MarketScope Telegram message design (presentation only).

Pure functions: no database, no network, no Telegram. They only turn data
that the tracking logic already produced into text, so strategy, entries,
stops, targets, scoring and risk/reward are never touched here.

Result rules (enforced in code and covered by tests):

* TP1 / TP2 are partial targets. They are never called a win; the position
  is still open and has no final result.
* "FULL WIN" appears only when the tracker has closed the signal with
  result TP3.
* "LOSS" appears only when the tracker has closed the signal on the stop
  AND the realized R is negative.
* A stop after TP1 (0.00R under the scale-out model) is reported as
  BREAK EVEN. A stop after TP1+TP2 is a partial profit, never a loss.
* Only R multiples produced by the tracker are shown. No currency amount
  and no percentage is ever calculated or invented.
* A late event is shown as DELAYED with its original event time and the
  notification time, never as a live update.
"""

import html
import json
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import config

LOCAL_TIMEZONE = ZoneInfo("Europe/Zurich")

RULE = "━━━━━━━━━━━━━━━━━━"
BREAK_EVEN_TOLERANCE = 1e-6

MARKET_BADGE = {
    "CRYPTO": "🪙 CRYPTO",
    "FOREX": "💱 FOREX",
}

DIRECTION_BADGE = {
    "LONG": "📈 LONG",
    "SHORT": "📉 SHORT",
}

TERMINAL_EVENTS = ("STOP_LOSS", "TP3", "EXPIRED", "TIMEOUT")


# =========================================================
# BASIC FORMATTERS
# =========================================================

def esc(value):
    """Escape text for Telegram HTML parse mode."""
    return html.escape(str(value), quote=False)


def bold(value):
    return f"<b>{esc(value)}</b>"


def strip_tags(text):
    """Plain-text fallback if Telegram rejects the HTML."""
    import re

    return html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", text))


def format_price(value):
    value = float(value)

    if value >= 1000:
        return f"{value:,.2f}"

    if value >= 1:
        return f"{value:.5f}"

    return f"{value:.8f}"


def format_score_info(signal):
    score = signal.get("quality_score")

    if score is None:
        score_text = "Quality Score: N/A"
    else:
        score_text = f"Quality Score: {score}/100"

    breakdown = signal.get("score_breakdown")

    if not breakdown:
        return score_text

    if isinstance(breakdown, str):
        try:
            breakdown = json.loads(breakdown)
        except (ValueError, TypeError):
            return score_text + "\nScore breakdown: unavailable"

    lines = [score_text, "Score breakdown:"]

    if isinstance(breakdown, dict):
        for name, value in breakdown.items():
            lines.append(f"• {name}: {value}")

    elif isinstance(breakdown, list):
        for item in breakdown:
            lines.append(f"• {item}")

    return "\n".join(lines)


def parse_event_time(value):
    """Accept datetimes, ISO strings and 'YYYY-MM-DD HH:MM UTC'."""
    if value is None or value == "":
        return None

    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()

    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()

        if text.endswith(" UTC"):
            text = text[:-4].strip()

        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc)


def format_moment(moment):
    """'2026-12-09 08:15 UTC (09:15 Zurich)'."""
    utc = moment.astimezone(timezone.utc)
    local = moment.astimezone(LOCAL_TIMEZONE)

    return (
        f"{utc:%Y-%m-%d %H:%M} UTC "
        f"({local:%H:%M} {local.tzname() or 'Zurich'})"
    )


def format_delay(minutes):
    minutes = int(round(minutes))

    if minutes < 60:
        return f"{minutes} min"

    hours, rest = divmod(minutes, 60)

    return f"{hours} h {rest:02d} min"


# =========================================================
# RESULT CLASSIFICATION
# =========================================================

def _realized_r(signal):
    value = signal.get("realized_r")

    if value is not None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    # Historical rows closed before the R model existed: derive it from the
    # stored flags with the tracker's own function (imported lazily so this
    # module stays importable on its own).
    try:
        from signal_tracker import scaled_r

        derived = scaled_r(signal)
    except Exception:
        return None

    return None if derived is None else float(derived)


def _closed_with(signal, result):
    return (
        str(signal.get("status", "")).upper() == "CLOSED"
        and str(signal.get("result", "")).upper() == result
    )


EXPIRY_REASONS = {
    "entry_not_reached":
        "The entry level was not reached before the deadline.",
    "stop_level_reached_before_entry":
        "The stop level was reached before the entry. The setup is "
        "invalidated.",
    "expired_without_complete_data":
        "The deadline passed and market data for the validity window "
        "was incomplete.",
}


def classify_event(event):
    """
    Return a dict:
      key       machine name of the status (used by tests)
      emoji     status emoji pair
      title     status text
      final     True when the tracker confirms a final outcome
      position  PENDING / ACTIVE / CLOSED / NOT OPENED
      note      one-line explanation, or ""
      r         realized R (float) or None
    """
    signal = event["signal"]
    event_type = event["type"]

    if event_type == "ENTRY_REACHED":
        return {
            "key": "ACTIVE", "emoji": "🟢 ✅",
            "title": "ENTRY ACTIVATED", "final": False,
            "position": "ACTIVE", "r": None,
            "note": "The simulated position is now open (paper). "
                    "TP and SL events can follow from here.",
        }

    if event_type == "TP1":
        return {
            "key": "TP1", "emoji": "🎯 🟢", "title": "TP1 REACHED",
            "final": False, "r": None, "position": "ACTIVE",
            "note": "Partial milestone. Position still open, "
                    "final result pending. Not a full win.",
        }

    if event_type == "TP2":
        return {
            "key": "TP2", "emoji": "🥈 💚", "title": "TP2 REACHED",
            "final": False, "r": None, "position": "ACTIVE",
            "note": "Partial milestone. Position still open, "
                    "final result pending. Not a full win.",
        }

    if event_type == "TP3":
        r = _realized_r(signal)

        if _closed_with(signal, "TP3"):
            return {
                "key": "TP3_FULL_WIN", "emoji": "🏆 🚀",
                "title": "TP3 REACHED — FULL WIN", "final": True,
                "position": "CLOSED", "r": r,
                "note": "All targets reached. Position closed.",
            }

        return {
            "key": "TP3", "emoji": "🏆", "title": "TP3 REACHED",
            "final": False, "r": None, "position": "ACTIVE",
            "note": "Final outcome not confirmed by tracking yet.",
        }

    if event_type == "STOP_LOSS":
        if not _closed_with(signal, "SL"):
            return {
                "key": "STOP_TOUCHED", "emoji": "🛑",
                "title": "STOP LEVEL TOUCHED", "final": False,
                "position": "ACTIVE", "r": None,
                "note": "Stop not confirmed as the final outcome yet.",
            }

        r = _realized_r(signal)

        if r is None:
            return {
                "key": "STOP_CLOSED", "emoji": "🛑",
                "title": "STOPPED — POSITION CLOSED", "final": True,
                "position": "CLOSED", "r": None,
                "note": "Result in R unavailable.",
            }

        if abs(r) <= BREAK_EVEN_TOLERANCE:
            return {
                "key": "BREAK_EVEN", "emoji": "🤝 🟡",
                "title": "BREAK EVEN", "final": True,
                "position": "CLOSED", "r": r,
                "note": "Stopped after TP1; the result is flat "
                        "(0.00R). Not a loss, not a win.",
            }

        if r > 0:
            return {
                "key": "STOP_PARTIAL_PROFIT", "emoji": "🛑 🟢",
                "title": "STOPPED AFTER TARGETS — PARTIAL PROFIT",
                "final": True, "position": "CLOSED", "r": r,
                "note": "Stop hit after TP1 and TP2. "
                        "Closed with a partial profit, not a loss.",
            }

        return {
            "key": "STOP_LOSS_LOSS", "emoji": "🛑 🔴",
            "title": "STOP LOSS — LOSS", "final": True,
            "position": "CLOSED", "r": r,
            "note": "The position was active and the stop is confirmed.",
        }

    if event_type == "TIMEOUT":
        return {
            "key": "TIMEOUT", "emoji": "⏱",
            "title": "TIMEOUT — MAXIMUM HOLDING TIME REACHED",
            "final": True, "position": "CLOSED",
            "r": _realized_r(signal),
            "note": "Closed because the maximum holding time passed. "
                    "Neither a win nor a stop-out.",
        }

    if event_type == "EXPIRED":
        reason = signal.get("expiry_reason") or event.get("reason")
        detail = EXPIRY_REASONS.get(
            reason, "The entry was not reached before the deadline."
        )

        return {
            "key": "EXPIRED", "emoji": "⏰ ⚪",
            "title": "ENTRY NOT FILLED — EXPIRED", "final": True,
            "position": "NOT OPENED", "r": None,
            "note": f"{detail} No position was opened, so this is "
                    "not a loss.",
        }

    if event_type == "AMBIGUOUS":
        return {
            "key": "AMBIGUOUS", "emoji": "⚪ ❓",
            "title": "ENTRY AND STOP IN ONE CANDLE — ORDER UNKNOWN",
            "final": True, "position": "NOT OPENED", "r": None,
            "note": "Entry and stop level both lie inside one candle "
                    "and the order cannot be determined. Closed with "
                    "no result: not a win and not a loss.",
        }

    return {
        "key": str(event_type), "emoji": "ℹ️", "title": str(event_type),
        "final": False, "position": "", "note": "", "r": None,
    }


def profit_line(info):
    """Only when the tracker has a final paper result."""
    r = info.get("r")

    if r is None or not info.get("final"):
        return ""

    label = "PROFIT" if r > BREAK_EVEN_TOLERANCE else "RESULT"

    return (
        f"💰 {label}: {r:+.2f}R "
        "(paper, thirds scale-out model, before costs)"
    )


# =========================================================
# MESSAGES  (Telegram HTML parse mode; every dynamic value is escaped)
# =========================================================

def _header(market):
    badge = MARKET_BADGE.get(str(market).upper(), str(market))

    return bold(f"📊 MARKETSCOPE · {badge}")


def _levels(signal):
    return (
        f"🎯 Entry: <code>{format_price(signal['entry'])}</code>\n"
        f"🛑 Stop Loss: <code>{format_price(signal['stop_loss'])}</code>\n"
        f"🟢 TP1: <code>{format_price(signal['tp1'])}</code>\n"
        f"💚 TP2: <code>{format_price(signal['tp2'])}</code>\n"
        f"🏆 TP3: <code>{format_price(signal['tp3'])}</code>"
    )


def _mode_note(signal):
    mode = signal.get("entry_mode", "LEGACY")

    if mode == "PAPER_REFERENCE":
        return "Forex reference-price simulation. Spread/slippage excluded."

    if mode == "MARKET":
        return "Crypto simulated bid/ask entry reference."

    if mode == "LIMIT":
        return "Limit entry: waits for the entry level."

    return "Legacy paper signal."


def format_signal_message(signal, market):
    """New signal, restyled. Pending until the entry is reached."""
    score_info = esc(format_score_info(signal))
    # Only LIMIT entries wait; MARKET / PAPER_REFERENCE are active at
    # publication.
    pending = (
        signal.get("entry_mode") == "LIMIT"
        and config.ENTRY_MODEL == "PENDING"
    )

    if market == "CRYPTO":
        entry_type = "CRYPTO PAPER MARKET ENTRY"
        entry_note = (
            "Entry reference: Binance ask (LONG) / bid (SHORT) at "
            "publication.\nNo automatic trading."
        )
        spread = signal.get("spread")

        spread_text = (
            f"↔️ Spread at publication: {format_price(spread)}\n"
            if spread is not None
            else ""
        )

        cost = signal.get("cost_to_risk")

        if cost is not None:
            spread_text += (
                f"💸 Est. cost / risk: {float(cost):.2f} "
                "(spread + assumed fees)\n"
            )

    else:
        entry_type = "FOREX PAPER REFERENCE ENTRY"
        entry_note = (
            "Entry reference: last closed 1m candle close.\n"
            "Spread and slippage are not included.\n"
            "No automatic trading."
        )
        spread_text = "↔️ Spread: Not included in paper reference\n"

    direction_name = str(signal["direction"]).upper()
    direction = DIRECTION_BADGE.get(direction_name, direction_name)

    if signal.get("entry_mode") == "LIMIT":
        entry_type = f"{market} PAPER LIMIT ENTRY"
        entry_note = (
            "Entry reference: limit level, waits until price reaches it.\n"
            "No automatic trading."
        )

    if pending:
        title = "⏳ 🔵 SIGNAL PUBLISHED — PENDING ENTRY"
        verb = "up to" if direction_name == "LONG" else "down to"
        minutes = config.ENTRY_VALIDITY_MINUTES.get(market, 15)
        state = (
            "📍 Position: PENDING — not active yet\n"
            f"⏳ The paper position opens only if price trades {verb} "
            f"the entry within {minutes} min of publication. "
            "Otherwise the signal expires: no position, no loss.\n"
            "TP/SL events can only follow an ENTRY ACTIVATED message.\n\n"
        )
    else:
        title = "📡 🔵 SIGNAL PUBLISHED — ENTRY ACTIVE"
        state = (
            "📍 Position: ACTIVE — simulated market entry filled at "
            "publication\n\n"
            if market == "CRYPTO"
            else "📍 Position: ACTIVE — reference price entry at "
            "publication\n\n"
        )

    return (
        f"{_header(market)}\n"
        f"{RULE}\n"
        f"{bold(title)}\n"
        f"{RULE}\n\n"
        f"Symbol: <b>{esc(signal['symbol'])}</b>\n"
        f"Direction: <b>{direction}</b>\n"
        f"Entry type: {entry_type}\n\n"
        f"{state}"
        f"{_levels(signal)}\n\n"
        f"{spread_text}"
        "⚖️ Risk/Reward to TP3: 1:4\n"
        f"RSI: {esc(signal.get('rsi', 'N/A'))}\n\n"
        f"{score_info}\n"
        "Quality Score is a heuristic count of agreeing "
        "conditions, not a probability of profit.\n\n"
        "📝 Status: PAPER ONLY\n"
        f"{esc(entry_note)}"
    )


def format_event_message(event, now=None):
    """
    Message for one tracking event.

    now: notification time (UTC datetime); injectable for tests.
    """
    signal = event["signal"]
    info = classify_event(event)
    now = now or datetime.now(timezone.utc)

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    market = str(signal["market"]).upper()
    event_type = event["type"]

    price_map = {
        "ENTRY_REACHED": signal.get("entry"),
        "TP1": signal.get("tp1"),
        "TP2": signal.get("tp2"),
        "TP3": signal.get("tp3"),
        "STOP_LOSS": signal.get("stop_loss"),
        "TIMEOUT": signal.get("exit_price"),
    }

    price_text = ""

    if price_map.get(event_type) is not None:
        price_text = f"\nPrice: <code>{format_price(price_map[event_type])}</code>"

    event_moment = parse_event_time(
        event.get("event_time") or event.get("candle_time")
    )

    delayed = bool(event.get("late"))

    lines = [_header(market), RULE]

    if delayed:
        lines.append(bold("⚠️ ⏰ DELAYED ALERT"))

    lines.append(bold(f"{info['emoji']} {info['title']}"))
    lines.append(RULE)
    lines.append("")

    direction_name = str(signal["direction"]).upper()
    direction = DIRECTION_BADGE.get(direction_name, direction_name)

    lines.append(
        f"Symbol: <b>{esc(signal['symbol'])}</b>\n"
        f"Direction: <b>{direction}</b>"
        f"{price_text}"
    )

    if info.get("position"):
        kind = ""

        if info["position"] in ("ACTIVE", "CLOSED") and \
                event_type != "ENTRY_REACHED":
            kind = (
                " · result: FINAL" if info["final"]
                else " · result: PARTIAL (final result pending)"
            )

        lines.append(f"📍 Position: {info['position']}{kind}")

    if info["note"]:
        lines.append(f"ℹ️ {esc(info['note'])}")

    profit = profit_line(info)

    if profit:
        lines.append(esc(profit))

    if delayed:
        lines.append("")
        lines.append(
            "⚠️ This event happened earlier. It is NOT a live update; "
            "price may have moved since."
        )

        if event_moment is not None:
            lines.append(f"🕒 Event time: {format_moment(event_moment)}")
            late_by = (now - event_moment).total_seconds() / 60

            lines.append(
                f"📨 Notified: {format_moment(now)} "
                f"(≈{format_delay(max(late_by, 0))} later)"
            )
        else:
            lines.append("🕒 Event time: unavailable")
            lines.append(f"📨 Notified: {format_moment(now)}")

    elif event_moment is not None:
        lines.append(f"🕒 Event time: {format_moment(event_moment)}")

    lines.append("")
    lines.append(_levels(signal))
    lines.append("")
    lines.append(esc(format_score_info(signal)))
    lines.append("")
    lines.append("📝 Paper tracking only. No automatic trading.")
    lines.append(esc(_mode_note(signal)))

    return "\n".join(lines)


# =========================================================
# PERFORMANCE DASHBOARD
# =========================================================

def _signed(value, digits=2, suffix="R"):
    return "n/a" if value is None else f"{value:+.{digits}f}{suffix}"


def _rate_text(rate):
    if not rate["denominator"]:
        return "n/a (no decided trades)"

    text = f"{rate['pct']}% ({rate['numerator']}/{rate['denominator']})"

    if rate["meaningful"] and rate["ci"]:
        text += f", 95% CI {rate['ci'][0]}-{rate['ci'][1]}%"
    else:
        text += (
            f" — insufficient data (<{config.MIN_SAMPLE_SIZE} decided)"
        )

    return text


def format_band_lines(bands):
    lines = []

    for label in ("0-59", "60-69", "70-79", "80-89", "90-100"):
        band = bands.get(label)

        if not band or not band["signals"]:
            lines.append(f"{label}: no signals")
            continue

        verdict = (
            "meaningful sample"
            if band["meaningful"]
            else f"insufficient data (n={band['decided']}, "
                 f"need {config.MIN_SAMPLE_SIZE})"
        )

        lines.append(
            f"{label}: {band['signals']} signals · "
            f"{band['activated']} activated · {band['closed']} closed · "
            f"{band['decided']} decided\n"
            f"   TP3 {band['tp3']} · SL {band['sl']} · "
            f"BE/other exits {band['other_exits']} · "
            f"avg {_signed(band['avg_r'])}\n"
            f"   {verdict}"
        )

    return "\n".join(lines)


def _entry_model_lines(d):
    models = d.get("entry_models") or {}

    if not models:
        return []

    names = {
        "MARKET": "Market entry (filled at publication)",
        "PAPER_REFERENCE": "Reference entry (filled at publication)",
        "LIMIT": "Limit entry (waits for entry level)",
        "LEGACY": "Legacy records",
    }
    lines = [bold("Entry models (kept separate)")]

    for mode, m in models.items():
        net = m["net_r"]
        net_text = f"{net:+.2f}R" if net is not None else "n/a"
        lines.append(
            f"{names[mode]}: {m['published']} signals · "
            f"unfilled {m['not_filled']} (not losses) · "
            f"stop losses {m['stop_losses']} · net {net_text}"
        )

    lines.append("")

    return lines


def format_dashboard_message(name, d, include_definitions=False):
    """One /performance message for one scope (ALL, CRYPTO or FOREX)."""
    costs = {
        "ALL MARKETS": "Costs: Crypto uses an estimated fee; Forex "
                       "spread and slippage are NOT modelled. Markets "
                       "are computed separately below.",
        "CRYPTO": f"Costs: estimated fee "
                  f"{config.CRYPTO_FEE_RATE * 100:.2f}% per side "
                  "(assumption); slippage not modelled.",
        "FOREX": "Costs: spread and slippage are NOT modelled; entries "
                 "use a reference price. Real results would be lower.",
    }.get(name, "")

    lines = [
        bold(f"📊 PERFORMANCE REPORT · {name}"),
        RULE,
        bold("Signals"),
        f"Published: {d['published']}",
        f"  ⏳ Pending entry: {d['pending']}",
        f"  ✅ Entries activated: {d['activated']}"
        f" (🔵 active now {d['active']} · closed {d['closed']})",
        f"  ⚪ Entry not filled / expired: {d['not_filled']} "
        "(not losses)",
        f"  ❓ Ambiguous (entry+stop one candle): {d['ambiguous']} "
        "(no result)",
        "",
        *_entry_model_lines(d),
        bold("Closed positions"),
        f"🎯 TP1 reached: {d['tp1_reached']} (partial milestone)",
        f"🥈 TP2 reached: {d['tp2_reached']} (partial milestone)",
        f"🏆 TP3 / full wins: {d['full_wins']}",
        f"🔴 Stop-loss losses: {d['stop_losses']}",
        f"🟡 Break-even: {d['break_even']}",
        f"🟢 Stopped after TP1+TP2 (partial profit): "
        f"{d['partial_profit_stops']}",
        f"⏱ Timeouts: {d['timeouts']}",
        "",
        bold("Results (paper, R multiples)"),
        f"Average R: {_signed(d['avg_r'])} (n={d['r_n']})",
        f"Net R (sum, before costs): {_signed(d['net_r'])}",
    ]

    if d["net_r_est"] is not None:
        lines.append(
            f"Net R after est. Crypto fees: {_signed(d['net_r_est'])} "
            f"(n={d['net_est_n']})"
        )

    lines.append(
        "Full-win rate: " + _rate_text(d["full_win_rate"])
    )
    lines.append(
        "Positive-R rate: " + _rate_text(d["positive_rate"])
    )

    if d["profit_factor"] is not None:
        lines.append(f"Profit factor: {d['profit_factor']}")
    else:
        lines.append(f"Profit factor: n/a ({d['profit_factor_note']})")

    fill = d["fill_time"]

    if fill["median"] is not None:
        lines.append(
            f"Minutes to fill: median {fill['median']:.0f}, "
            f"90th pct {fill['p90']:.0f} (n={fill['n']})"
        )

    lines += [
        "",
        bold("Quality Score"),
        format_band_lines(d["bands"]),
        "Quality Score is a heuristic, not a probability of profit.",
        "",
        esc(costs),
    ]

    if include_definitions:
        lines += [
            "",
            bold("Definitions"),
            "Full-win rate = TP3 full wins ÷ (TP3 full wins + "
            "stop-loss losses). Break-even, partial-profit stops, "
            "timeouts, ambiguous and unfilled signals are excluded.",
            "Positive-R rate = closed positions with R > 0 ÷ closed "
            "positions with a known R.",
            "R uses a thirds scale-out model (1/3 at TP1, TP2, TP3; "
            "stop not moved), so a stop after TP1 is break-even and "
            "after TP1+TP2 is a partial profit.",
            "Expired, unfilled and ambiguous signals are never counted "
            "as losses. Historical rows are shown as stored.",
            "Descriptive statistics only, not proof of future "
            "profitability. Paper tracking only.",
        ]

    if not d["reconciles"]:
        lines.append("⚠️ Totals do not reconcile — please report.")

    return "\n".join(lines)


# =========================================================
# DUPLICATE PROTECTION
# =========================================================

class NotificationGuard:
    """
    Remembers which (signal id, event type) pairs were already announced
    and drops repeats, so one event is never sent twice, even if a job
    delivers the same event more than once. The tracker's UNIQUE(signal_id,
    event_type) already guarantees one stored event per type; this guard
    protects the sending side, in memory only (no database change).

    Order is preserved. After a terminal event for a signal, later events
    for that signal are dropped (a closed signal cannot produce more).
    """

    def __init__(self, capacity=5000):
        self._seen = OrderedDict()
        self._closed = OrderedDict()
        self._capacity = capacity
        self._lock = threading.Lock()

    @staticmethod
    def _key(event):
        signal_id = event["signal"].get("id")

        return signal_id, event["type"]

    def _remember(self, store, key):
        store[key] = True
        store.move_to_end(key)

        while len(store) > self._capacity:
            store.popitem(last=False)

    def filter_new(self, events):
        fresh = []

        with self._lock:
            for event in events:
                key = self._key(event)
                signal_id = key[0]

                if signal_id is None:
                    # Cannot identify the signal: do not suppress.
                    fresh.append(event)
                    continue

                if key in self._seen:
                    continue

                if signal_id in self._closed:
                    continue

                self._remember(self._seen, key)

                if event["type"] in TERMINAL_EVENTS:
                    self._remember(self._closed, signal_id)

                fresh.append(event)

        return fresh
