"""
Verify a candle dataset folder BEFORE any validation run. Manual, read-only,
no network, no database.

    python dataset_verify.py --candles-dir ./candles [--expected-days-crypto 30]

For every CSV: recomputes SHA-256 and compares it with manifest.json,
re-derives the quality figures from the file itself (it does not trust the
manifest), and decides whether the history is sufficient for the shadow
backfill. An incomplete dataset is reported as NOT SUITABLE, never accepted
silently. Exit code 0 only if every instrument is SUITABLE.
"""

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

import config
import market_data_collector as mc

# Readiness criteria (documented, not tuned to results)
WARMUP_MINUTES = 3300            # 200 closed 15m candles + margin
MIN_ANALYSIS_DAYS = 7            # replayable history after the warm-up
MIN_COVERAGE_PCT = 99.0          # of minutes that should exist
MAX_UNEXPLAINED_GAP_MINUTES = 60


def expected_files():
    names = [mc.file_name("CRYPTO", s) for s in config.CRYPTO_SYMBOLS]
    return names + [mc.file_name("FOREX", s) for s in config.FOREX_SYMBOLS]


def verify_file(path, manifest_entry, expected_days=None):
    reasons, name = [], Path(path).name
    market = name.split("_")[0]
    raw = pd.read_csv(path)
    frame, counts = mc.clean(raw, pd.Timestamp("2262-01-01", tz="UTC"))
    sha = mc.sha256_file(path)

    if manifest_entry is None:
        reasons.append("no manifest entry (file origin unproven)")
    elif manifest_entry.get("sha256") != sha:
        reasons.append("SHA-256 differs from the manifest")

    if counts["duplicates"] or counts["invalid_ohlc"] or \
            counts["unparseable"]:
        reasons.append(
            f"file contains {counts['duplicates']} duplicate, "
            f"{counts['invalid_ohlc']} invalid-OHLC and "
            f"{counts['unparseable']} unparseable rows")

    if frame.empty:
        return {"file": name, "suitable": False, "sha256": sha,
                "reasons": reasons + ["no usable candles"]}

    quality = mc.quality_report(
        market, name, frame, counts, "verified from file", mc.now_utc(),
        (None, None))
    gaps = quality["missing_intervals"]
    span_days = quality["span_minutes"] / 1440.0
    after_warmup_days = max(0.0, (quality["span_minutes"]
                                  - WARMUP_MINUTES) / 1440.0)
    coverage = quality["coverage_excluding_weekend_closure_pct"]

    if coverage < MIN_COVERAGE_PCT:
        reasons.append(f"coverage {coverage}% < {MIN_COVERAGE_PCT}%")

    longest = max((g["minutes"] for g in gaps["listed"]
                   if not g["explained_by_weekend_closure"]), default=0)

    if longest > MAX_UNEXPLAINED_GAP_MINUTES:
        reasons.append(f"unexplained gap of {longest} min")

    if after_warmup_days < MIN_ANALYSIS_DAYS:
        reasons.append(
            f"only {after_warmup_days:.1f} days after the "
            f"{WARMUP_MINUTES}-minute warm-up (< {MIN_ANALYSIS_DAYS})")

    if expected_days and span_days < 0.97 * expected_days:
        reasons.append(f"span {span_days:.1f} d < expected {expected_days} d")

    if gaps["list_truncated"]:
        reasons.append("gap list truncated; inspect the file")

    last = frame["open_time"].iloc[-1]
    return {
        "file": name, "market": market, "suitable": not reasons,
        "reasons": reasons, "sha256": sha,
        "first_candle": quality["first_candle"],
        "last_candle": quality["last_candle"],
        "candles": quality["candles"],
        "span_days": round(span_days, 2),
        "days_after_warmup": round(after_warmup_days, 2),
        "duplicates": counts["duplicates"],
        "invalid_ohlc": counts["invalid_ohlc"],
        "missing_gaps": gaps["gaps"],
        "missing_minutes": gaps["missing_minutes"],
        "unexplained_minutes": gaps["unexplained_minutes"],
        "coverage_pct": quality["coverage_pct"],
        "coverage_excluding_weekend_closure_pct": coverage,
        "last_candle_age_note": last.isoformat(),
    }


def verify_dir(directory, expected_days_crypto=None):
    directory = Path(directory)
    manifest = mc.load_manifest(directory) if directory.is_dir() \
        else {"datasets": {}}
    results = []

    for name in expected_files():
        path = directory / name

        if not path.exists():
            results.append({"file": name, "suitable": False,
                            "reasons": ["file is missing"]})
            continue

        days = expected_days_crypto if name.startswith("CRYPTO_") else None
        results.append(verify_file(
            path, manifest["datasets"].get(name), days))

    return results


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--candles-dir", required=True)
    parser.add_argument("--expected-days-crypto", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    results = verify_dir(args.candles_dir, args.expected_days_crypto)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            state = "SUITABLE" if r["suitable"] else "NOT SUITABLE"
            print(f"{r['file']}: {state}")

            for reason in r["reasons"]:
                print(f"    - {reason}")

            if "candles" in r:
                print(f"    {r['first_candle']} .. {r['last_candle']}, "
                      f"{r['candles']} candles, coverage "
                      f"{r['coverage_excluding_weekend_closure_pct']}%")

    return 0 if all(r["suitable"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
