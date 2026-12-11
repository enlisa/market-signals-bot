"""
Shadow strategy comparison (research only, descriptive statistics only).

Compares two sets of shadow candidates that have a simulated outcome:

  A  BASELINE  candidates the public threshold accepted (legacy score
     >= MIN_SCORE, `score_passed = 1`): what the live bot would publish.
  B1 FILTERED  the subset of A that also passes the research filters.
  B2 FILTERED, SCORE-AGNOSTIC: every simulated candidate that passes the
     research filters, including those the score threshold rejected.
     (Shows whether the filters could replace the score; not a subset of A.)

Research filters (defaults, NOT calibrated on data)
  1. regime is TRENDING
  2. structure state agrees with the direction (LONG: UPTREND,
     SHORT: DOWNTREND)
  3. entry quality is known and not too late
  4. not a duplicate inside a correlated cluster (the best score of a
     correlated cluster is kept; see `mark_cluster_duplicates`)

Fair comparison
  * Position-aware: per market and symbol a candidate is skipped while the
    previous ACCEPTED candidate of the same set is still open or inside the
    cooldown, exactly like the live tracker (one open signal per symbol,
    COOLDOWN_MINUTES). Without this, consecutive scans of the same setup
    would be counted as many independent trades.
  * R statistics use only priced outcomes. INSUFFICIENT_DATA and AMBIGUOUS
    are counted but have no R.
  * Gross R and estimated net R are separate; net is an ESTIMATE.
  * Nothing is called significant. Below MIN_SAMPLE_SIZE no comparison is
    made at all. At or above it the difference is shown with an
    approximate interval that ignores overlap and serial correlation, and
    is labelled DESCRIPTIVE ONLY.
"""

import argparse
import json
import math
import sqlite3
import sys

import pandas as pd

import config
import exposure_filter
import shadow_simulator as sim
import sqlite_readonly

JSON_COLUMNS = (
    "score_breakdown", "regime_detail", "structure",
    "entry_quality", "exposure", "costs",
)

ALIGNED = {"LONG": "UPTREND", "SHORT": "DOWNTREND"}


# ---------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------

def _decode(row):
    item = dict(row)

    for column in JSON_COLUMNS:
        value = item.get(column)

        if isinstance(value, str):
            try:
                item[column] = json.loads(value)
            except ValueError:
                item[column] = None

    return item


def load_rows(conn):
    """Candidates joined to their outcome (None while unsimulated)."""
    conn.row_factory = sqlite3.Row
    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }

    if "shadow_candidates" not in tables:
        return []

    if "shadow_outcomes" not in tables:
        query = "SELECT c.* FROM shadow_candidates c ORDER BY c.id"
    else:
        query = (
            "SELECT c.*, o.outcome, o.gross_r, o.net_r_est, o.cost_r "
            "AS outcome_cost_r, o.cost_basis, o.exit_time, "
            "o.same_candle_conflict "
            "FROM shadow_candidates c "
            "LEFT JOIN shadow_outcomes o ON o.candidate_id = c.id "
            "ORDER BY c.id"
        )

    return [_decode(r) for r in conn.execute(query).fetchall()]


# ---------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------

def score_band(row):
    score = row.get("legacy_score")

    if score is None:
        return "NO_SCORE"

    if score >= 90:
        return "90-100"

    if score >= 80:
        return "80-89"

    return "<80"


def structure_alignment(row):
    state = (row.get("structure") or {}).get("state")

    if state in (None, "NONE"):
        return "NONE"

    if state == "MIXED":
        return "MIXED"

    return "ALIGNED" if ALIGNED.get(row["direction"]) == state \
        else "AGAINST"


def mark_cluster_duplicates(rows, provider=None):
    """
    Flag candidates that duplicate a correlated, better-or-equal candidate
    seen within CORRELATION_WINDOW_MINUTES in the same market.

    Correlation comes from HISTORICAL closed candle returns when a
    `provider(market, symbol, start, end)` is given: the 1m returns before
    the candidate, aligned on common timestamps (never after). Without a
    provider, or when there is not enough data, the correlation recorded
    by the ledger is used; pairs with no data are NEVER merged.
    Sets row["cluster_duplicate"] (bool) and row["cluster_note"].
    """
    window = pd.Timedelta(minutes=config.CORRELATION_WINDOW_MINUTES)
    ordered = sorted(
        rows,
        key=lambda r: (-(r.get("legacy_score") or 0), r["id"]),
    )
    kept = []

    for row in ordered:
        row["cluster_duplicate"] = False
        row["cluster_note"] = None
        when = pd.Timestamp(row["signal_time"])
        me = {"symbol": row["symbol"], "direction": row["direction"]}

        for other in kept:
            if (
                other["market"] != row["market"]
                or other["symbol"] == row["symbol"]
                or abs(pd.Timestamp(other["signal_time"]) - when) > window
            ):
                continue

            peer = {"symbol": other["symbol"],
                    "direction": other["direction"]}
            status = None

            if provider is not None:
                lookback = pd.Timedelta(
                    minutes=max(config.CORRELATION_MIN_BARS * 2, 120)
                )
                start = when - lookback
                end = when + pd.Timedelta(minutes=1)
                frame_a = provider(row["market"], row["symbol"],
                                   start, end)
                frame_b = provider(row["market"], other["symbol"],
                                   start, end)
                measured = exposure_filter.aligned_correlation(
                    frame_a, frame_b, as_of=when
                )

                if measured["status"] == "OK":
                    signed = exposure_filter.signed_correlation(
                        me, peer, measured["value"]
                    )
                    status = (
                        "CORRELATED"
                        if signed >= config.CORRELATION_THRESHOLD
                        else "INDEPENDENT"
                    )

            if status is None:
                stored = (row.get("exposure") or {}).get(
                    "correlated_with", []
                )
                status = (
                    "CORRELATED" if other["symbol"] in stored
                    else "NO_DATA"
                )

            if status == "CORRELATED":
                row["cluster_duplicate"] = True
                row["cluster_note"] = f"duplicate of {other['symbol']}"
                break

        if not row["cluster_duplicate"]:
            kept.append(row)

    return rows


def research_filter(row):
    """(passes, reasons-for-rejection). Defaults are not calibrated."""
    reasons = []

    if row.get("regime") != "TRENDING":
        reasons.append("regime_not_trending")

    if structure_alignment(row) != "ALIGNED":
        reasons.append("structure_not_aligned")

    quality = row.get("entry_quality") or {}

    if quality.get("verdict") in (None, "UNKNOWN") \
            or quality.get("too_late"):
        reasons.append("entry_late_or_unknown")

    if row.get("cluster_duplicate"):
        reasons.append("correlated_duplicate")

    return (not reasons), reasons


# ---------------------------------------------------------------------
# Position-aware thinning
# ---------------------------------------------------------------------

def position_aware(rows):
    """
    Keep a candidate only if the previous accepted candidate of the same
    market and symbol has finished AND its cooldown has passed. Unknown
    exits (INSUFFICIENT_DATA, pending) block until the holding deadline.
    """
    accepted = []
    blocked_until = {}

    for row in sorted(rows, key=lambda r: (r["signal_time"], r["id"])):
        key = (row["market"], row["symbol"])
        when = pd.Timestamp(row["signal_time"])

        if key in blocked_until and when < blocked_until[key]:
            continue

        accepted.append(row)
        hold = config.MAX_HOLD_MINUTES.get(row["market"], 720)
        cooldown = config.COOLDOWN_MINUTES.get(row["market"], 30)
        exit_time = row.get("exit_time")
        end = (
            pd.Timestamp(exit_time) if exit_time
            else when + pd.Timedelta(minutes=hold + 1)
        )
        blocked_until[key] = end + pd.Timedelta(minutes=cooldown)

    return accepted


# ---------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------

def _mean(values):
    return round(sum(values) / len(values), 4) if values else None


def _sd(values):
    if len(values) < 2:
        return None

    mean = sum(values) / len(values)
    return math.sqrt(
        sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    )


WIN = ("TP3",)
LOSS = ("STOP_LOSS",)
PARTIAL = ("BREAK_EVEN", "PARTIAL_TP1", "PARTIAL_TP2")
UNKNOWN = ("INSUFFICIENT_DATA", "AMBIGUOUS")

METRIC_KEYS = (
    "avg_gross_r", "avg_net_r_est", "sum_gross_r", "sum_net_r_est",
    "positive_rate_pct", "positive_rate_ci95_pct",
    "profit_factor_gross", "profit_factor_net",
    "max_drawdown_r_gross", "max_drawdown_r_net_est",
)


def profit_factor(values):
    """Sum of gains / sum of losses; None without any loss or gain."""
    gains = sum(v for v in values if v > 1e-9)
    losses = -sum(v for v in values if v < -1e-9)

    if losses <= 0 or gains <= 0:
        return None

    return round(gains / losses, 3)


def max_drawdown(values):
    """
    Largest peak-to-trough fall of the cumulative R curve (in R), starting
    from 0, in the order given. Defensible only for a chronological list of
    NON-OVERLAPPING trades; callers pass the position-aware set.
    """
    if not values:
        return None

    peak = equity = worst = 0.0

    for value in values:
        equity += value
        peak = max(peak, equity)
        worst = max(worst, peak - equity)

    return round(worst, 3)


def _chronological(rows):
    return sorted(
        rows,
        key=lambda r: (r.get("exit_time") or r["signal_time"], r["id"]),
    )


def summarize(rows):
    simulated = [r for r in rows if r.get("outcome")]
    priced = [r for r in simulated if r["outcome"] in sim.PRICED]
    ordered = _chronological(priced)
    gross = [r["gross_r"] for r in priced if r["gross_r"] is not None]
    net = [r["net_r_est"] for r in priced if r["net_r_est"] is not None]
    gross_time = [r["gross_r"] for r in ordered
                  if r["gross_r"] is not None]
    net_time = [r["net_r_est"] for r in ordered
                if r["net_r_est"] is not None]
    counts = {o: 0 for o in sim.OUTCOMES}

    for row in simulated:
        counts[row["outcome"]] += 1

    positive = sum(1 for v in gross if v > 1e-9)
    n = len(gross)
    interval = signal_interval(positive, n)
    unknown = sum(counts[o] for o in UNKNOWN)

    return {
        "candidates": len(rows),
        "simulated": len(simulated),
        "unsimulated": len(rows) - len(simulated),
        "priced": n,
        "outcomes": counts,
        "distribution": {
            "win_tp3": sum(counts[o] for o in WIN),
            "loss_stop": sum(counts[o] for o in LOSS),
            "partial_or_break_even": sum(counts[o] for o in PARTIAL),
            "timeout": counts["TIMEOUT"],
            "unknown_no_r": unknown,
        },
        "positive_rate_pct": (
            round(positive / n * 100, 2) if n else None
        ),
        "positive_rate_ci95_pct": interval,
        "avg_gross_r": _mean(gross),
        "avg_net_r_est": _mean(net),
        "net_basis": "ESTIMATE",
        "sum_gross_r": round(sum(gross), 2) if gross else None,
        "sum_net_r_est": round(sum(net), 2) if net else None,
        "profit_factor_gross": profit_factor(gross),
        "profit_factor_net": profit_factor(net),
        "max_drawdown_r_gross": max_drawdown(gross_time),
        "max_drawdown_r_net_est": max_drawdown(net_time),
        "drawdown_basis": (
            "cumulative R of position-aware trades in exit-time order; "
            "1R per trade, no compounding, symbols pooled within a market"
        ),
        "missing_data_rate_pct": (
            round((len(rows) - n) / len(rows) * 100, 2) if rows else None
        ),
        "sample_ok": n >= config.MIN_SAMPLE_SIZE,
        "note": (
            "descriptive only"
            if n >= config.MIN_SAMPLE_SIZE else
            f"INSUFFICIENT SAMPLE (n={n} < {config.MIN_SAMPLE_SIZE}): "
            "no conclusion can be drawn"
        ),
        "_gross": gross,
    }


def redact(summary):
    """Hide every performance figure below MIN_SAMPLE_SIZE."""
    out = {k: v for k, v in summary.items() if not k.startswith("_")}

    if summary["sample_ok"]:
        out["status"] = "DESCRIPTIVE ONLY"
        return out

    for key in METRIC_KEYS:
        out[key] = None

    out["status"] = "INSUFFICIENT SAMPLE"
    return out


def signal_interval(successes, total):
    from signal_tracker import wilson_interval

    return wilson_interval(successes, total)


def compare(a, b):
    """
    Compare two summaries. No comparison below MIN_SAMPLE_SIZE in EITHER
    set. The interval is approximate (Welch) and ignores that B overlaps A
    and that trades are serially correlated, so it is NOT a significance
    test.
    """
    base = {"a_n": a["priced"], "b_n": b["priced"]}

    if not (a["sample_ok"] and b["sample_ok"]):
        return {
            **base, "status": "NOT_COMPARABLE",
            "reason": (
                f"need n >= {config.MIN_SAMPLE_SIZE} in both sets "
                f"(A={a['priced']}, B={b['priced']}); no claim is made"
            ),
        }

    ga, gb = a["_gross"], b["_gross"]
    diff = sum(gb) / len(gb) - sum(ga) / len(ga)
    se = math.sqrt(_sd(ga) ** 2 / len(ga) + _sd(gb) ** 2 / len(gb))
    return {
        **base, "status": "DESCRIPTIVE_ONLY",
        "avg_gross_r_difference_b_minus_a": round(diff, 4),
        "approx_ci95": [round(diff - 1.96 * se, 4),
                        round(diff + 1.96 * se, 4)],
        "caveat": (
            "approximate; sets overlap, trades are serially correlated; "
            "not a significance test and not evidence of an edge"
        ),
    }


def _public(summary):
    return redact(summary)


def _breakdown(rows, key):
    groups = {}

    for row in rows:
        groups.setdefault(str(key(row)), []).append(row)

    return {name: _public(summarize(items))
            for name, items in sorted(groups.items())}


DIMENSIONS = {
    "market": lambda r: r["market"],
    "symbol": lambda r: f"{r['market']}:{r['symbol']}",
    "direction": lambda r: r["direction"],
    "score_band": score_band,
    "regime": lambda r: r.get("regime"),
    "structure_state": lambda r: (r.get("structure") or {}).get("state"),
    "structure_alignment": structure_alignment,
    "entry_quality": lambda r: (r.get("entry_quality") or {}).get(
        "verdict"
    ),
}


def build_report(rows, provider=None):
    """Full comparison report from joined candidate rows."""
    rows = [dict(r) for r in rows]
    mark_cluster_duplicates(rows, provider)

    for row in rows:
        row["passes_filters"], row["filter_reasons"] = research_filter(row)

    simulated = [r for r in rows if r.get("outcome")]
    sets = {
        "A_baseline": [r for r in simulated if r["score_passed"] == 1],
        "B1_baseline_and_filters": [
            r for r in simulated
            if r["score_passed"] == 1 and r["passes_filters"]
        ],
        "B2_filters_any_score": [
            r for r in simulated if r["passes_filters"]
        ],
    }
    thinned = {name: position_aware(items) for name, items in sets.items()}
    summaries = {name: summarize(items) for name, items in thinned.items()}
    reasons = {}

    for row in simulated:
        for reason in row["filter_reasons"]:
            reasons[reason] = reasons.get(reason, 0) + 1

    return {
        "method": {
            "baseline": "score_passed = 1 (legacy score >= MIN_SCORE)",
            "filters": ["regime TRENDING", "structure aligned",
                        "entry not late", "no correlated duplicate"],
            "position_aware": True,
            "costs": "ESTIMATE (config), never measured",
            "min_sample": config.MIN_SAMPLE_SIZE,
        },
        "totals": {
            "candidates": len(rows),
            "simulated": len(simulated),
            "unsimulated": len(rows) - len(simulated),
            "filter_rejections": reasons,
        },
        "sets": {n: {**_public(s), "after_position_rule": len(thinned[n]),
                     "before_position_rule": len(sets[n])}
                 for n, s in summaries.items()},
        "comparison": {
            "B1_vs_A": compare(summaries["A_baseline"],
                               summaries["B1_baseline_and_filters"]),
            "B2_vs_A": compare(summaries["A_baseline"],
                               summaries["B2_filters_any_score"]),
        },
        "breakdown": {
            set_name: {
                dim: _breakdown(thinned[set_name], fn)
                for dim, fn in DIMENSIONS.items()
            }
            for set_name in ("A_baseline", "B1_baseline_and_filters")
        },
    }


def coverage(rows):
    """Data coverage of one market's candidates."""
    total = len(rows)
    outcome = [r.get("outcome") for r in rows]
    priced = sum(1 for o in outcome if o in sim.PRICED)
    return {
        "candidates": total,
        "priced": priced,
        "insufficient_data": outcome.count("INSUFFICIENT_DATA"),
        "ambiguous": outcome.count("AMBIGUOUS"),
        "unsimulated": sum(1 for o in outcome if o is None),
        "missing_data_rate_pct": (
            round((total - priced) / total * 100, 2) if total else None
        ),
    }


DISCLOSURES = (
    "SELECTION BIAS: only candidates that passed the entry gate exist; "
    "baseline A is selected by the public score; B1/B2 are selected again "
    "by filters that were chosen with knowledge of this kind of data and "
    "are not calibrated or tested out of sample.",
    "MISSING DATA: candidates without a complete candle record are counted "
    "as INSUFFICIENT_DATA and carry no R; the rate is shown per market. "
    "Results describe only the candidates that could be replayed.",
    "NOT INDEPENDENT: signals on correlated symbols and consecutive scans "
    "of one setup are not independent observations. The position rule "
    "removes overlaps per symbol only; cross-symbol correlation remains.",
    "COSTS are ESTIMATES (fees, slippage and, unless stored, spread). "
    "Net R is an estimate and is never mixed with gross R.",
    "No statistical significance is claimed anywhere in this report.",
)


def build_market_reports(rows, provider=None):
    """Separate reports per market. Crypto and Forex are never pooled."""
    result = {}

    for market in sorted({r["market"] for r in rows}):
        subset = [r for r in rows if r["market"] == market]
        result[market] = {
            "coverage": coverage(subset),
            **build_report(subset, provider),
        }

    return {"markets": result, "disclosures": list(DISCLOSURES)}


def format_report(report):
    lines = ["SHADOW REPORT (descriptive, research only)"]
    totals = report["totals"]
    lines.append(
        f"candidates {totals['candidates']}, simulated "
        f"{totals['simulated']}, unsimulated {totals['unsimulated']}"
    )

    for name, s in report["sets"].items():
        lines.append(
            f"{name}: n={s['priced']} gross_avg={s['avg_gross_r']} "
            f"net_est_avg={s['avg_net_r_est']} ({s['note']})"
        )

    for name, c in report["comparison"].items():
        lines.append(f"{name}: {c['status']} "
                     f"{c.get('reason') or c.get('caveat')}")

    return "\n".join(lines)


def open_database_read_only(path):
    """
    mode=ro with a percent-encoded path, then proof of which file SQLite
    opened. Exits (nothing read) if it is not the requested file.
    """
    conn = sqlite3.connect(sqlite_readonly.readonly_uri(path), uri=True)

    try:
        sqlite_readonly.verify_opened(conn, path)
    except sqlite_readonly.OpenedDatabaseMismatch:
        raise SystemExit(
            "The opened database differs from the requested file; "
            "nothing was read.") from None

    return conn


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Shadow comparison report from a COPY of a database "
        "(opened read-only)."
    )
    parser.add_argument("database")
    args = parser.parse_args(argv)
    conn = open_database_read_only(args.database)
    report = build_report(load_rows(conn))
    conn.close()
    print(json.dumps(report, indent=2, default=str))
    print(format_report(report), file=sys.stderr)


if __name__ == "__main__":
    main()
