"""
Telegram V2: validation, publish decision and message format. ISOLATED.

  * Imports only the standard library. It does not import config, main, db,
    notifications, any Telegram or HTTP library, and it reads no environment
    variable. A static test enforces this.
  * Sending is DISABLED: LIVE_SENDING_ENABLED is False and there is no live
    sender in this module. The only sink is DryRunSink (in memory).
  * Fail closed: a signal that cannot be fully validated is NOT published.
  * Quality score is shown only if it was validated (E4 showed no predictive
    power, so it is never shown today). Regime is shown only if known.

Nothing here claims edge. A published V2 message would be a PAPER signal.
"""

import html
import math
from dataclasses import dataclass, field

LIVE_SENDING_ENABLED = False
MAX_MESSAGE_LENGTH = 4096           # Telegram hard limit
TP_MULTIPLES = (2.0, 3.0, 4.0)      # same geometry as V1 (stop = 1R)
GEOMETRY_TOLERANCE = 1e-6           # relative to the risk distance
FROZEN_MAX_FEE_COST_TO_RISK = 0.25  # E1 candidate C1, pre-registered


class PublishingDisabled(RuntimeError):
    pass


@dataclass(frozen=True)
class Rules:
    max_fee_cost_to_risk: float = FROZEN_MAX_FEE_COST_TO_RISK
    require_regime_ok: bool = False      # E2 not validated: off by default
    max_validity_minutes: int = 15
    quality_score_validated: bool = False


@dataclass
class V2Signal:
    symbol: str
    direction: str
    entry: float
    stop_loss: float
    tp1: float
    tp2: float
    tp3: float
    created_utc: str                     # ISO 8601, timezone-aware
    valid_until_utc: str
    fee_cost_to_risk: float = None       # (2 x fee x entry) / risk, as E1 uses
    regime: str = None                   # BULL / BEAR / FLAT, None = unknown
    regime_allowed: bool = None
    quality_score: float = None
    entry_low: float = None              # optional entry zone
    entry_high: float = None
    reasons: list = field(default_factory=list)


@dataclass(frozen=True)
class Decision:
    publish: bool
    reasons: tuple                       # why not (empty when publishing)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _parse_utc(text):
    from datetime import datetime, timezone

    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None

    if value.tzinfo is None:
        return None

    return value.astimezone(timezone.utc)


def validate(signal, rules=Rules()):
    """Return a list of problems (empty = valid and publishable)."""
    problems = []

    if signal.direction not in ("LONG", "SHORT"):
        return ["direction must be LONG or SHORT"]

    fields = {"entry": signal.entry, "stop_loss": signal.stop_loss,
              "tp1": signal.tp1, "tp2": signal.tp2, "tp3": signal.tp3}
    bad = [k for k, v in fields.items() if not _number(v) or v <= 0]

    if bad:
        return ["invalid price field(s): " + ", ".join(bad)]

    sign = 1 if signal.direction == "LONG" else -1
    risk = sign * (signal.entry - signal.stop_loss)

    if risk <= 0:
        return ["stop loss is not on the losing side of entry"]

    tolerance = GEOMETRY_TOLERANCE * risk
    targets = (signal.tp1, signal.tp2, signal.tp3)

    for name, tp, multiple in zip(("tp1", "tp2", "tp3"), targets,
                                  TP_MULTIPLES):
        expected = signal.entry + sign * multiple * risk

        if abs(tp - expected) > tolerance + 1e-12 * abs(expected):
            problems.append("%s is not %gR from entry" % (name, multiple))

    if sign * (signal.tp1 - signal.entry) <= 0 \
            or sign * (signal.tp2 - signal.tp1) <= 0 \
            or sign * (signal.tp3 - signal.tp2) <= 0:
        problems.append("targets are not strictly ordered beyond entry")

    zone = (signal.entry_low, signal.entry_high)

    if any(z is not None for z in zone):
        if not all(_number(z) for z in zone) or zone[0] > zone[1] \
                or not zone[0] <= signal.entry <= zone[1]:
            problems.append("entry zone is invalid or excludes entry")

    created = _parse_utc(signal.created_utc)
    valid_until = _parse_utc(signal.valid_until_utc)

    if created is None or valid_until is None:
        problems.append("timestamps must be timezone-aware ISO 8601")
    elif valid_until <= created:
        problems.append("valid_until is not after created")
    elif (valid_until - created).total_seconds() / 60 \
            > rules.max_validity_minutes + 1e-9:
        problems.append("validity exceeds %d minutes"
                        % rules.max_validity_minutes)

    cost = signal.fee_cost_to_risk

    if not _number(cost):
        problems.append("cost/risk unknown (E1 gate fails closed)")
    elif cost > rules.max_fee_cost_to_risk + 1e-12:
        problems.append("cost/risk %.3f above %.2f"
                        % (cost, rules.max_fee_cost_to_risk))

    if rules.require_regime_ok and signal.regime_allowed is not True:
        problems.append("1H regime not confirmed (E2 gate fails closed)")

    return problems


def decide(signal, rules=Rules()):
    problems = validate(signal, rules)

    return Decision(not problems, tuple(problems))


VALIDATION_STATUSES = ("PASS", "FAIL", "INCONCLUSIVE")


@dataclass(frozen=True)
class Policy:
    """When V2 stays SILENT. Defaults are the strict ones: V2 is not
    validated, so nothing is published beyond the dry-run sink."""
    validation_status: str = "INCONCLUSIVE"   # from the final run, PASS only
    max_signal_age_seconds: int = 120         # stale signals are never sent
    max_per_day: int = 4                      # hard daily cap
    stand_down: bool = False                  # manual kill switch
    preview: bool = False                     # labelled PREVIEW: INCONCLUSIVE
                                              # is allowed, FAIL never is


def gate(signal, now_utc, published_today, policy=Policy(), rules=Rules()):
    """Decision with EVERY reason V2 stays silent (empty = may publish)."""
    reasons = list(validate(signal, rules))

    if policy.validation_status not in VALIDATION_STATUSES:
        reasons.append("unknown validation status")
    elif policy.validation_status == "FAIL" or (
            policy.validation_status != "PASS" and not policy.preview):
        reasons.append("V2 is not validated (status %s): shadow only"
                       % policy.validation_status)

    if policy.stand_down:
        reasons.append("stand-down switch is on")

    now = _parse_utc(now_utc) if isinstance(now_utc, str) else now_utc
    created = _parse_utc(signal.created_utc)
    valid_until = _parse_utc(signal.valid_until_utc)

    if now is None or getattr(now, "tzinfo", None) is None:
        reasons.append("current time unknown")
    else:
        if created is not None and (now - created).total_seconds() \
                > policy.max_signal_age_seconds:
            reasons.append("signal is stale")

        if valid_until is not None and now >= valid_until:
            reasons.append("signal validity has passed")

    if not isinstance(published_today, int) or published_today < 0:
        reasons.append("daily count unknown")
    elif published_today >= policy.max_per_day:
        reasons.append("daily cap reached")

    return Decision(not reasons, tuple(reasons))


def _price(value):
    value = float(value)
    digits = 2 if value >= 1000 else 3 if value >= 100 else 4 \
        if value >= 1 else 6

    return ("{:,.%df}" % digits).format(value)


def _e(text):
    return html.escape(str(text), quote=False)


def format_message(signal, rules=Rules()):
    """Final Telegram text (HTML parse mode). Raises if the signal is not
    valid: an invalid signal never gets a message."""
    problems = validate(signal, rules)

    if problems:
        raise ValueError("signal not publishable: " + "; ".join(problems))

    sign = 1 if signal.direction == "LONG" else -1
    risk = sign * (signal.entry - signal.stop_loss)
    arrow = "🟢 LONG" if signal.direction == "LONG" else "🔴 SHORT"
    zone = ("%s – %s" % (_price(signal.entry_low), _price(signal.entry_high))
            if signal.entry_low is not None
            else "%s (fixed LIMIT price)" % _price(signal.entry))
    created = _parse_utc(signal.created_utc).strftime("%Y-%m-%d %H:%M UTC")
    until = _parse_utc(signal.valid_until_utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "<b>🧪 MARKETSCOPE V2 · %s</b>" % _e(signal.symbol),
        "<b>%s</b> · PAPER ONLY" % arrow,
        "",
        "<b>Entry:</b> %s" % _e(zone),
        "<b>Stop Loss:</b> %s" % _price(signal.stop_loss),
        "<b>TP1:</b> %s (2R)" % _price(signal.tp1),
        "<b>TP2:</b> %s (3R)" % _price(signal.tp2),
        "<b>TP3:</b> %s (4R)" % _price(signal.tp3),
        "<b>Risk/Reward:</b> 1:%g to TP3 · stop distance %.2f%% of entry"
        % (TP_MULTIPLES[-1], risk / signal.entry * 100.0),
        "<b>Cost/Risk:</b> %.2f (fees only, limit %.2f)"
        % (signal.fee_cost_to_risk, rules.max_fee_cost_to_risk),
        "<b>1H regime:</b> %s" % (_e(signal.regime) if signal.regime
                                  else "not evaluated"),
    ]

    if rules.quality_score_validated and _number(signal.quality_score):
        lines.append("<b>Quality score:</b> %.0f" % signal.quality_score)

    if signal.reasons:
        lines += ["", "<b>Why this signal</b>"]
        lines += ["• " + _e(r) for r in signal.reasons[:6]]

    lines += ["", "Created: %s" % created, "Valid until: <b>%s</b>" % until,
              "", "📝 Paper trading only. Experimental, not validated, not "
              "financial advice."]
    text = "\n".join(lines)

    if len(text) > MAX_MESSAGE_LENGTH:
        raise ValueError("message exceeds the Telegram length limit")

    return text


class DryRunSink:
    """In-memory only. Records what WOULD be sent."""

    def __init__(self):
        self.messages = []

    def send(self, chat_label, text):
        self.messages.append((chat_label, text))


def publish(signal, sink, rules=Rules(), chat_label="V2-DRY-RUN"):
    """Validate, format and hand over to a sink. Returns the Decision.
    Live sending is impossible from this module."""
    if not isinstance(sink, DryRunSink):
        raise PublishingDisabled(
            "only DryRunSink is accepted; Telegram V2 is not activated")

    if LIVE_SENDING_ENABLED:
        raise PublishingDisabled("live sending is not implemented here")

    decision = decide(signal, rules)

    if decision.publish:
        sink.send(chat_label, format_message(signal, rules))

    return decision


def publish_gated(signal, sink, now_utc, published_today, policy=Policy(),
                  rules=Rules(), chat_label="V2-DRY-RUN"):
    """Like publish(), but silent whenever the policy says so."""
    if not isinstance(sink, DryRunSink):
        raise PublishingDisabled(
            "only DryRunSink is accepted; Telegram V2 is not activated")

    if LIVE_SENDING_ENABLED:
        raise PublishingDisabled("live sending is not implemented here")

    decision = gate(signal, now_utc, published_today, policy, rules)

    if decision.publish:
        sink.send(chat_label, format_message(signal, rules))

    return decision


def from_tracked_row(row, regime=None, regime_allowed=None, reasons=()):
    """Build a V2Signal from a tracked_signals-style row (export columns)."""
    entry = float(row["entry"])
    risk = float(row["risk_distance"])
    fee = float(row.get("fee_rate", 0.0010))

    return V2Signal(
        symbol=row["symbol"], direction=row["direction"], entry=entry,
        stop_loss=float(row["stop_loss"]), tp1=float(row["tp1"]),
        tp2=float(row["tp2"]), tp3=float(row["tp3"]),
        created_utc=str(row["signal_time"]),
        valid_until_utc=str(row["expires_at"]),
        fee_cost_to_risk=(2.0 * fee * entry / risk) if risk > 0 else None,
        regime=regime, regime_allowed=regime_allowed, reasons=list(reasons))
