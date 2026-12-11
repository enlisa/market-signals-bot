# First real historical validation: runbook

Status when written: NO real data collected, NO production database copy
received. Everything below is the exact procedure; nothing here is a result.

## 1. Collect candles (needs network access to the providers)

    python market_data_collector.py crypto --out-dir ./candles --days 30
    export TWELVE_DATA_API_KEY=...          # not printed, not stored
    python market_data_collector.py forex  --out-dir ./candles --days 30

Forex history depth depends on the Twelve Data plan and its daily/minute
limits. Run again with `--incremental` (or a smaller `--days`) if the
request budget (`--max-requests`, default 200) stops the run. Nothing is
filled or invented.

## 2. Verify before use (offline, read-only)

    python dataset_verify.py --candles-dir ./candles --expected-days-crypto 30

Per instrument: SHA-256 against manifest.json, duplicates, invalid OHLC,
gaps, coverage (also excluding the weekend closure), days left after the
3300-minute indicator warm-up. SUITABLE requires: manifest hash match, no
duplicates/invalid rows, coverage >= 99%, no unexplained gap > 60 min,
>= 7 days after the warm-up, and (Crypto) span >= 97% of 30 days.
Exit code 0 only if all 8 instruments are SUITABLE.

## 3. Local copy of the production database (supplied by the user)

Export it OUTSIDE this tool (never connect to Railway from here), copy it
to a local folder and keep the original. `shadow_validate.py` opens the
copy read-only (`immutable=1`), runs `PRAGMA integrity_check`, runs no
migration and prints the SHA-256 before and after.

## 4. First validation run (only when 2 and 3 are done)

    python shadow_validate.py --db ./COPY_signals.db --candles-dir ./candles \
        --out-dir ./report_crypto --market CRYPTO --backfill --step-minutes 5
    python shadow_validate.py --db ./COPY_signals.db --candles-dir ./candles \
        --out-dir ./report_forex  --market FOREX  --backfill --step-minutes 5

Outputs per market: `report.md`, `report.json`, `discrepancies.csv`.
Check `input.unchanged` is true in both. Results with n < 30 are
"INSUFFICIENT SAMPLE"; n >= 30 is "DESCRIPTIVE ONLY"; no significance claim.
