"""
Read-only audit of historical paper trades.

    python audit_history.py /path/to/COPY_of_signals.db [--out report.md]

Opens the database in SQLite read-only mode (mode=ro): it cannot write,
migrate, repair or delete anything, and it does not call the application's
migration code. Run it on a COPY of the production database.

It looks for records whose recorded result may not be reliable, explains
why, proposes a correction and shows the effect on the statistics. It
never rewrites history.
"""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone

import sqlite_readonly
from signal_tracker import (
    _summarise,
    classify_signal,
    scaled_r,
)

QUICK_STOP_MINUTES = 3   # a stop this soon after the fill deserves a look


def _parse(value):
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc)


def open_read_only(path):
    # Percent-encoded URI + proof of which file was opened: a '#', '?' or
    # '%' in a folder name must not open (or create) a different file.
    connection = sqlite3.connect(
        sqlite_readonly.readonly_uri(path), uri=True)
    connection.row_factory = sqlite3.Row

    try:
        sqlite_readonly.verify_opened(connection, path)
    except sqlite_readonly.OpenedDatabaseMismatch:
        raise SystemExit(
            "The opened database differs from the requested file; "
            "nothing was read.") from None

    return connection


def load(path):
    with open_read_only(path) as conn:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

        if "tracked_signals" not in tables:
            raise SystemExit("No tracked_signals table: not a MarketScope DB")

        signals = [dict(r) for r in conn.execute(
            "SELECT * FROM tracked_signals ORDER BY id")]

        events = []

        if "signal_events" in tables:
            events = [dict(r) for r in conn.execute(
                "SELECT id, signal_id, event_type, event_time "
                "FROM signal_events ORDER BY id")]

    return signals, events


def audit(signals, events):
    by_signal = {}

    for event in events:
        by_signal.setdefault(event["signal_id"], []).append(event)

    findings = {
        "A_no_fill_evidence": [],
        "B_assumed_fill_quick_stop": [],
        "C_events_contradict_status": [],
        "D_old_r_model": [],
        "E_duplicate_events": [],
        "F_flag_event_mismatch": [],
    }

    for s in signals:
        sid = s["id"]
        evs = by_signal.get(sid, [])
        types = [e["event_type"] for e in evs]
        mode = s.get("entry_mode") or "LEGACY"
        closed = s["status"] == "CLOSED"

        # A: a pending-style (LEGACY) row that was CLOSED with a result but
        #    has no ENTRY event: nothing proves a position ever opened.
        if closed and mode == "LEGACY" and "ENTRY" not in types and \
                s.get("result") in ("SL", "TP3", "TIMEOUT"):
            findings["A_no_fill_evidence"].append({
                "id": sid, "symbol": s["symbol"], "market": s["market"],
                "result": s["result"], "mode": mode,
                "why": "Closed with a trade result but no ENTRY event; a "
                       "position may never have opened (false SL/TP).",
                "proposal": "Reclassify as ENTRY NOT FILLED (not a loss).",
            })

        # B: immediate-fill rows (MARKET / PAPER_REFERENCE) closed on the
        #    stop shortly after the assumed fill.
        if closed and mode in ("MARKET", "PAPER_REFERENCE") and \
                s.get("result") == "SL":
            filled = _parse(s.get("entry_time"))
            exited = _parse(s.get("exit_time"))

            if filled and exited:
                minutes = (exited - filled).total_seconds() / 60

                if minutes <= QUICK_STOP_MINUTES:
                    findings["B_assumed_fill_quick_stop"].append({
                        "id": sid, "symbol": s["symbol"],
                        "market": s["market"], "mode": mode,
                        "minutes_to_stop": round(minutes, 1),
                        "why": "The fill was ASSUMED at publication (no "
                               "ENTRY event). Stopped within "
                               f"{minutes:.1f} min: the fill may not match "
                               "what price actually did.",
                        "proposal": "Review against candle data; if the "
                                    "entry level never traded after "
                                    "publication, reclassify as ENTRY "
                                    "NOT FILLED.",
                    })

        # C: events that cannot belong to the recorded status
        if s["status"] in ("PENDING_ENTRY", "EXPIRED") and any(
                t in ("TP1", "TP2", "TP3", "SL", "STOP_LOSS")
                for t in types):
            findings["C_events_contradict_status"].append({
                "id": sid, "symbol": s["symbol"], "status": s["status"],
                "events": types,
                "why": "TP/SL events exist for a signal that never "
                       "activated.",
                "proposal": "Treat the TP/SL events as invalid.",
            })

        # D: stop after TP1/TP2 stored as a full -1R (old model)
        if closed and s.get("result") == "SL" and \
                (s.get("tp1_hit") or s.get("tp2_hit")):
            stored = s.get("realized_r")
            correct = scaled_r(s)

            if stored is None or (
                    correct is not None and abs(stored - correct) > 1e-6):
                findings["D_old_r_model"].append({
                    "id": sid, "symbol": s["symbol"],
                    "stored_r": stored, "model_r": correct,
                    "why": "Stop after a target: the thirds scale-out "
                           "model gives a different R.",
                    "proposal": "Derive R from the hit flags (the "
                                "dashboard already does).",
                })

        # E: duplicated events of one type for one signal
        for kind, count in Counter(types).items():
            if count > 1:
                findings["E_duplicate_events"].append({
                    "id": sid, "symbol": s["symbol"], "event": kind,
                    "count": count,
                    "why": "The same event was stored more than once.",
                    "proposal": "Count it once.",
                })

        # F: hit flags without the corresponding event (or reverse)
        for flag, kind in (("tp1_hit", "TP1"), ("tp2_hit", "TP2")):
            if s.get(flag) and kind not in types and evs:
                findings["F_flag_event_mismatch"].append({
                    "id": sid, "symbol": s["symbol"], "flag": flag,
                    "why": f"{flag} is set but there is no {kind} event.",
                    "proposal": "Verify against candle data.",
                })

    return findings


def stats_text(label, signals):
    d = _summarise(signals, [])

    r = "n/a" if d["avg_r"] is None else f"{d['avg_r']:+.2f}R"
    net = "n/a" if d["net_r"] is None else f"{d['net_r']:+.2f}R"
    rate = d["full_win_rate"]
    rate_text = (
        "n/a" if not rate["denominator"]
        else f"{rate['pct']}% ({rate['numerator']}/{rate['denominator']})"
    )

    return (
        f"| {label} | {d['published']} | {d['activated']} | "
        f"{d['full_wins']} | {d['stop_losses']} | {d['break_even']} | "
        f"{d['not_filled']} | {r} | {net} | {rate_text} |"
    )


def render(path, signals, events, findings):
    ids_a = {f["id"] for f in findings["A_no_fill_evidence"]}
    ids_b = {f["id"] for f in findings["B_assumed_fill_quick_stop"]}

    # The sensitivity views change only how the rows are COUNTED.
    def reclassified(drop):
        out = []

        for s in signals:
            if s["id"] in drop:
                s = dict(s, status="EXPIRED", result="EXPIRED")

            out.append(s)

        return out

    lines = [
        "# Historical trade audit",
        "",
        f"Database (read-only): `{path}`",
        f"Signals: {len(signals)} · events: {len(events)}",
        "",
        "Nothing was changed. The tables below show how statistics would "
        "move if flagged rows were counted differently. They are "
        "sensitivity views, not corrections.",
        "",
        "| View | Published | Activated | Full wins | Stop losses | "
        "Break-even | Not filled | Avg R | Net R | Full-win rate |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        stats_text("As stored", signals),
        stats_text("Without A (no fill evidence)", reclassified(ids_a)),
        stats_text("Without A and B (quick stops)",
                   reclassified(ids_a | ids_b)),
        "",
    ]

    titles = {
        "A_no_fill_evidence":
            "A. Results recorded without evidence of an entry",
        "B_assumed_fill_quick_stop":
            "B. Assumed fills stopped within "
            f"{QUICK_STOP_MINUTES} minutes",
        "C_events_contradict_status":
            "C. TP/SL events on signals that never activated",
        "D_old_r_model":
            "D. Stops after TP1/TP2 recorded with the old R",
        "E_duplicate_events": "E. Duplicate events",
        "F_flag_event_mismatch": "F. Hit flags without events",
    }

    for key, title in titles.items():
        rows = findings[key]
        lines.append(f"## {title} ({len(rows)})")
        lines.append("")

        if not rows:
            lines.append("None found.")
            lines.append("")
            continue

        lines.append(f"Why: {rows[0]['why']}")
        lines.append(f"Proposed correction: {rows[0]['proposal']}")
        lines.append("")

        for row in rows:
            extras = {
                k: v for k, v in row.items()
                if k not in ("why", "proposal")
            }
            lines.append(f"- {json.dumps(extras, default=str)}")

        lines.append("")

    lines += [
        "## Notes",
        "",
        "* Rows from the immediate-fill model (MARKET, PAPER_REFERENCE) "
        "have no ENTRY event by design; their fill is an assumption made "
        "at publication. Category B lists the ones most likely to be "
        "questionable. Confirming them needs candle data after "
        "publication, which this tool does not fetch.",
        "* The dashboard already derives R from the stored hit flags, so "
        "category D rows are reported correctly without a rewrite.",
        "* To apply any correction, a separate, reviewed, backed-up "
        "migration is required. This report is the evidence for it.",
        "",
    ]

    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("database")
    parser.add_argument("--out")
    args = parser.parse_args(argv)

    signals, events = load(args.database)
    findings = audit(signals, events)
    report = render(args.database, signals, events, findings)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(report)
    else:
        sys.stdout.write(report)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
