"""
Historical simulation of ONE M15_ONLY_V1 candidate (pure, no I/O, research
only). Nothing here runs by itself; it is code for a future, separately
approved validation. The LEGACY simulator is imported, never modified.

The simulation reproduces the live rules, in this order:

  1. published_at = 15m candle close + latency (parameter).
  2. reaction time: at least M15_MIN_REACTION_MINUTES before the deadline
     (entry_rules_15m.reaction_ok), else CANCELLED.
  3. approach check with the CLOSE of the last 1m candle that was closed at
     published_at (approximation of the live bid/ask or last-price check;
     historical bid/ask does not exist), else CANCELLED.
  4. entry replay with entry_rules_15m.evaluate_entry on 1m candles: only
     candles opening after floor(published_at + 2 min) can fill; stop first
     or entry+stop in one candle CANCELS; no fill by the deadline EXPIRES.
  5. position replay with the LEGACY `_simulate` starting AT the fill
     candle (the activation candle is evaluated as a post-entry candle,
     as the live tracker does), holding time counted from the fill.

Look-ahead rules enforced here:
  * nothing is read from candles that were not closed at `now`;
  * `signal_time` is never used as candle_open + 1 minute (LEGACY rule);
  * a gap in the pending window or in the position is INSUFFICIENT_DATA,
    never interpolated.

Costs: the entry cost model for a pending/limit fill is NOT decided. By
default the LEGACY market-style round-trip estimate is used (conservative,
labelled `ESTIMATE_MARKET_STYLE`); pass `cost_fn` to change it. Gross R and
estimated net R are always separate.
"""

import pandas as pd

import config
import cost_model
import entry_rules_15m as rules
import shadow_simulator as legacy

SIMULATOR_VERSION_15M = 1
STRATEGY = "M15_ONLY_V1"

CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"
PENDING = "PENDING"
INSUFFICIENT_DATA = legacy.INSUFFICIENT_DATA

ONE_MINUTE = pd.Timedelta(minutes=1)
COST_BASIS = "ESTIMATE_MARKET_STYLE"


def _ts(value):
    return legacy._ts(value)


def _iso(value):
    return None if value is None else _ts(value).isoformat()


def _clean(candles):
    if candles is None or len(candles) == 0:
        return pd.DataFrame(columns=["open_time", "open", "high", "low",
                                     "close"])

    data = candles[["open_time", "open", "high", "low", "close"]].copy()
    data["open_time"] = pd.to_datetime(data["open_time"], utc=True)

    return (data.drop_duplicates("open_time")
            .sort_values("open_time").reset_index(drop=True))


MAX_PRICE_AGE_SECONDS = 180      # same limit as the live Forex price check


def price_at(candles, moment, max_age_seconds=MAX_PRICE_AGE_SECONDS):
    """
    Close of the last 1m candle that was CLOSED at `moment`, or None when
    there is none or it is older than `max_age_seconds` (a stale price is
    no current price).
    """
    moment = _ts(moment)
    data = candles[candles["open_time"] + ONE_MINUTE <= moment]

    if data.empty:
        return None

    closed_at = data["open_time"].iloc[-1] + ONE_MINUTE

    if (moment - closed_at).total_seconds() > max_age_seconds:
        return None

    return float(data["close"].iloc[-1])


def default_cost(candidate):
    risk = float(candidate.get("risk_distance")
                 or abs(float(candidate["entry"])
                        - float(candidate["stop_loss"])))
    costs = cost_model.candidate_cost(
        candidate["market"], candidate["symbol"],
        float(candidate["entry"]), risk)
    costs = dict(costs)
    costs["basis_label"] = COST_BASIS

    return costs


def _result(candidate, stage, outcome, final, **extra):
    result = {
        "strategy": STRATEGY,
        "simulator_version": SIMULATOR_VERSION_15M,
        "market": candidate.get("market"),
        "symbol": candidate.get("symbol"),
        "direction": candidate.get("direction"),
        "candle_open": candidate.get("candle_open"),
        "stage": stage,
        "outcome": outcome,
        "final": final,
        "reason": None,
        "published_at": None,
        "fill_time": None,
        "gross_r": None,
        "net_r_est": None,
        "cost_r": None,
        "cost_basis": None,
        "details": {},
    }
    result.update(extra)

    return result


def _window_gap(market, data, first_open, last_open):
    """
    Missing minutes between first_open and last_open (inclusive) that are
    not an expected forex closure. Returns the first missing minute or None.
    """
    window = data[(data["open_time"] >= first_open)
                  & (data["open_time"] <= last_open)]
    expected = first_open

    for opened in window["open_time"]:
        if opened > expected and not legacy.expected_gap(
                market, expected, opened - ONE_MINUTE):
            return expected

        expected = opened + ONE_MINUTE

    if expected <= last_open and not legacy.expected_gap(
            market, expected, last_open):
        return expected

    return None


def simulate_m15_candidate(candidate, candles, now, latency_seconds=0,
                           cost_fn=None):
    """
    `candidate` needs market, symbol, direction, entry, stop_loss, tp1-3,
    risk_distance, candle_open, candle_close, valid_until (exactly the
    fields of an M15_ONLY_V1 signal). `candles` are 1m candles.
    """
    now = _ts(now)
    market = str(candidate["market"]).upper()
    direction = str(candidate["direction"]).upper()
    close = _ts(candidate["candle_close"])
    deadline = _ts(candidate["valid_until"])
    published_at = close + pd.Timedelta(seconds=latency_seconds)
    base = {"published_at": _iso(published_at)}

    # No future information: only candles closed at `now` exist.
    data = _clean(candles)
    data = data[data["open_time"] + ONE_MINUTE <= now].reset_index(drop=True)

    if now < published_at:
        return _result(candidate, "publication", PENDING, False, **base,
                       reason="not_published_yet")

    ok, left = rules.reaction_ok(published_at, deadline)

    if not ok:
        return _result(candidate, "reaction", CANCELLED, True, **base,
                       reason=rules.REASON_NO_REACTION,
                       details={"seconds_left": round(left)})

    current = price_at(data, published_at)
    ok, reason = rules.approach_ok(direction, candidate["entry"], current)

    if not ok:
        return _result(candidate, "approach", CANCELLED, True, **base,
                       reason=reason, details={"current_price": current})

    state, reason, when = rules.evaluate_entry(
        direction, candidate["entry"], candidate["stop_loss"], data,
        published_at, deadline, now)
    cutoff = rules.activation_cutoff(published_at)
    first_open = cutoff + ONE_MINUTE

    if state == rules.PENDING:
        return _result(candidate, "entry", PENDING, False, **base,
                       reason="waiting_for_entry")

    decisive = (_ts(when) if state != rules.EXPIRED
                else deadline - ONE_MINUTE)
    gap = _window_gap(market, data, first_open, decisive)

    if gap is not None:
        return _result(candidate, "entry", INSUFFICIENT_DATA, True, **base,
                       reason="candle_gap_in_entry_window",
                       details={"missing_from": _iso(gap)})

    if state in (rules.CANCELLED, rules.EXPIRED):
        outcome = CANCELLED if state == rules.CANCELLED else EXPIRED

        return _result(candidate, "entry", outcome, True, **base,
                       reason=reason, details={"at": when})

    fill_open = _ts(when)
    position = dict(candidate)
    position["signal_time"] = (fill_open - ONE_MINUTE).isoformat()
    position["costs"] = (cost_fn or default_cost)(candidate)
    simulated = legacy._simulate(position, data, now)
    gross = simulated.get("gross_r")
    net = simulated.get("net_r_est")

    return _result(
        candidate, "position", simulated["outcome"], simulated["final"],
        **base, fill_time=_iso(fill_open), reason=simulated.get(
            "exit_reason"),
        gross_r=gross, net_r_est=net, cost_r=simulated.get("cost_r"),
        cost_basis=COST_BASIS if simulated.get("cost_r") is not None
        else None,
        details={"exit_time": simulated.get("exit_time"),
                 "exit_price": simulated.get("exit_price"),
                 "same_candle_conflict": simulated.get(
                     "same_candle_conflict"),
                 **(simulated.get("details") or {})},
    )


PRICED = legacy.PRICED

# Stages that happen BEFORE the live tracker registers a signal: they leave
# no open signal and start no cooldown.
NOT_REGISTERED_STAGES = ("publication", "reaction", "approach", "rules")


def rejected_by_rules(candidate, published_at, reason, **details):
    """open_signal_exists / cooldown, exactly as signal_tracker.can_register."""
    return _result(candidate, "rules", CANCELLED, True,
                   published_at=_iso(published_at), reason=reason,
                   details=details)


def live_status(result):
    """
    How a simulated result looks to the live open-signal and cooldown rules
    (signal_tracker.can_register). Returns (registered, known_at, exit_time):

      registered  False when the live engine would never have registered it
                  (no effect on later signals).
      known_at    first moment the live system KNOWS the signal is finished
                  (its last candle has closed); the signal is open before it.
      exit_time   the stored exit_time the cooldown counts from: the live
                  tracker stores the candle OPEN for stop/TP3/cancel and the
                  deadline for an expiry; TIMEOUT uses the check time.
      None, None  registered and still open or unknown (data gap, still
                  running): it blocks every later signal.
    """
    if result["stage"] in NOT_REGISTERED_STAGES:
        return False, None, None

    if result["stage"] == "entry":
        if result["outcome"] in (CANCELLED, EXPIRED):
            at = _ts(result["details"]["at"])

            if result["outcome"] == CANCELLED:
                return True, at + ONE_MINUTE, at

            return True, at, at

        return True, None, None

    if not result["final"] or result["outcome"] == INSUFFICIENT_DATA:
        return True, None, None

    known = _ts(result["details"]["exit_time"])

    if result["reason"] in ("STOP", "TP3"):
        return True, known, known - ONE_MINUTE

    return True, known, known
