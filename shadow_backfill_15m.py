"""
Historical replay of the M15_ONLY_V1 decisions (pure; research only;
writes nothing). Code for a future, separately approved validation. It is
NOT wired into validation_job.py and nothing here has been run on market
data.

At every 15m candle CLOSE `t` the replay serves only candles that were
closed at `t` (shadow_backfill.ClosedView, unchanged) to the SAME pure
function the live scanner uses (strategy_15m.analyze_15m), so a replayed
decision equals the live decision for the same data. Every candidate that
reaches the score stage is recorded, qualified or not, with its reason.

Look-ahead: the decision at `t` can only depend on candles closed at or
before `t` (tests mutate and truncate everything after `t`).
"""

import pandas as pd

import config
import shadow_backfill as base
import shadow_simulator_15m as sim
import strategy_15m as strat

CANDLE = pd.Timedelta(minutes=config.M15_TIMEFRAME_MINUTES)


def decision_times(m1, start=None, end=None):
    """Every 15m candle close inside the data, aligned to the 15m grid."""
    first = m1["open_time"].iloc[0] + base.ONE_MINUTE
    last = m1["open_time"].iloc[-1] + base.ONE_MINUTE
    start = max(pd.Timestamp(start), first) if start is not None else first
    end = min(pd.Timestamp(end), last) if end is not None else last
    t = start.ceil(f"{config.M15_TIMEFRAME_MINUTES}min")
    times = []

    while t <= end:
        times.append(t)
        t += CANDLE

    return times


def replay_decisions(candles, start=None, end=None, limit=None):
    """
    `candles` maps (market, symbol) to a 1m frame. Returns one row per
    15m close: reason (qualified, score_below_threshold, no_direction,
    indicators_not_ready, INSUFFICIENT_DATA ...), plus the signal when it
    qualified.
    """
    limit = limit or config.CRYPTO_CANDLE_LIMIT
    rows = []

    for (market, symbol), frame in sorted(candles.items()):
        m1 = base.prepare_candles(frame)

        if len(m1) < 3:
            continue

        view = base.ClosedView(m1)

        for t in decision_times(m1, start, end):
            window = view.frame(15, t, limit)
            signal, reason, detail = strat.analyze_15m(
                window, symbol, market, now=t)
            row = {"market": market, "symbol": symbol,
                   "decision_time": t.isoformat(), "reason": reason,
                   "signal": signal, **detail}
            row.setdefault("candle_open", (t - CANDLE).isoformat())
            rows.append(row)

    return rows


def simulate_signals(rows, candles, now, latency_seconds=0, cost_fn=None,
                     enforce_rules=True, cooldown_minutes=None):
    """
    Simulate every qualified row, chronologically per (market, symbol), with
    the live registration rules of signal_tracker.can_register:

      * at most ONE open signal per symbol (a registered signal is open
        until the live system knows it is finished);
      * a cooldown of COOLDOWN_MINUTES[market] (30) after the stored exit
        time of the previous signal (stop, TP3, timeout, cancel, expiry).

    A candidate that fails the reaction-time or the price check is never
    registered live, so it neither blocks nor starts a cooldown. Candidates
    refused by the rules are returned as stage "rules" (CANCELLED with the
    reason open_signal_exists or cooldown) and are never simulated.
    """
    frames = {key: base.prepare_candles(frame)
              for key, frame in candles.items()}
    qualified = [row for row in rows if row["reason"] == "qualified"]

    def published(row):
        return pd.Timestamp(row["signal"]["candle_close"]) + pd.Timedelta(
            seconds=latency_seconds)

    qualified.sort(key=lambda r: (r["market"], r["symbol"], published(r)))
    results = []
    last = {}

    for row in qualified:
        market, symbol = row["market"], row["symbol"]
        signal = dict(row["signal"])
        signal["market"] = market
        moment = published(row)
        previous = last.get((market, symbol))

        if enforce_rules and previous is not None:
            known_at, exit_time = previous
            minutes = (config.COOLDOWN_MINUTES.get(market, 0)
                       if cooldown_minutes is None else cooldown_minutes)

            if known_at is None or moment < known_at:
                results.append(sim.rejected_by_rules(
                    signal, moment, "open_signal_exists"))
                continue

            if minutes > 0 and moment < exit_time + pd.Timedelta(
                    minutes=minutes):
                results.append(sim.rejected_by_rules(
                    signal, moment, "cooldown",
                    cooldown_ends=(exit_time + pd.Timedelta(
                        minutes=minutes)).isoformat()))
                continue

        result = sim.simulate_m15_candidate(
            signal, frames[(market, symbol)], now,
            latency_seconds=latency_seconds, cost_fn=cost_fn)
        results.append(result)
        registered, known_at, exit_time = sim.live_status(result)

        if registered:
            last[(market, symbol)] = (known_at, exit_time)

    return results


def summarize(rows, results, data_label, rules_applied=True):
    """
    Counts per stage and descriptive R statistics. `data_label` must say
    whether the candles were SYNTHETIC or REAL. This is DESCRIPTIVE ONLY;
    it is not evidence of profitability.
    """
    reasons = {}

    for row in rows:
        reasons[row["reason"]] = reasons.get(row["reason"], 0) + 1

    outcomes = {}

    for result in results:
        key = (f"{result['stage']}:{result['outcome']}"
               + (f":{result['reason']}" if result["outcome"] in (
                   sim.CANCELLED, sim.EXPIRED, sim.INSUFFICIENT_DATA)
                  else ""))
        outcomes[key] = outcomes.get(key, 0) + 1

    priced = [r for r in results
              if r["outcome"] in sim.PRICED and r["gross_r"] is not None]
    gross = [r["gross_r"] for r in priced]
    net = [r["net_r_est"] for r in priced if r["net_r_est"] is not None]
    wins = sum(g for g in gross if g > 0)
    losses = -sum(g for g in gross if g < 0)

    return {
        "strategy": sim.STRATEGY,
        "data": data_label,
        "descriptive_only": True,
        "note": ("DESCRIPTIVE ONLY. Not evidence of profitability. "
                 "Threshold and weights are not calibrated."),
        "decisions": len(rows),
        "by_reason": dict(sorted(reasons.items())),
        "qualified": sum(1 for r in rows if r["reason"] == "qualified"),
        "simulated": sum(1 for r in results if r["stage"] != "rules"),
        "by_outcome": dict(sorted(outcomes.items())),
        "filled": sum(1 for r in results if r["fill_time"]),
        "priced": len(priced),
        "mean_gross_r": round(sum(gross) / len(gross), 4) if gross else None,
        "mean_net_r_est": round(sum(net) / len(net), 4) if net else None,
        "profit_factor_gross": round(wins / losses, 3) if losses else None,
        "cost_basis": sim.COST_BASIS,
        "position_rules_applied": bool(rules_applied),
        "rules_refused": sum(1 for r in results if r["stage"] == "rules"),
    }
