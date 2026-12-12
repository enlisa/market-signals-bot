# Historical validation pipeline (runbook)

PAPER TRADING ONLY. Everything here is offline and read-only with respect to
the live database; no strategy parameter is involved.

## Stages

1. **Collect** 1m candles (needs network access to the data hosts)

       python market_data_collector.py crypto --out-dir ./candles --days 30
       python market_data_collector.py forex  --out-dir ./candles --days 30 \
           --max-requests 200        # needs TWELVE_DATA_API_KEY in the environment

   Hosts needed: `api.binance.com` (crypto), `api.twelvedata.com` (forex).
   Add `--incremental` to extend an existing dataset; `--overwrite --yes` is
   the only way to replace files.

2. **Verify** the dataset (gaps, duplicates, ordering, coverage)

       python dataset_verify.py --candles-dir ./candles --expected-days-crypto 30

3. **Validate** against a LOCAL COPY of a database (never the live one)

       python shadow_validate.py --db COPY.db --candles-dir ./candles \
           --out-dir ./report --backfill --market CRYPTO --step-minutes 5

   Output: `report.md`, `report.json`, `discrepancies.csv`. The run proves
   `database unchanged: True`. Crypto and Forex are reported separately and
   never pooled; fewer than 30 samples shows INSUFFICIENT SAMPLE and no
   performance figures.

4. **Report** ledger-vs-outcome comparison on a copy: `python shadow_report.py COPY.db`.

## Status of verification

* Stages 2-3 were exercised end to end on SYNTHETIC candles (a 6000-minute
  random walk): the report was written, `database unchanged: True`, and
  28 backfilled candidates correctly showed INSUFFICIENT SAMPLE. This proves
  the wiring only; it says nothing about the strategy.
* Stage 1 has NOT been run against real data: the development sandbox cannot
  reach the data hosts (HTTP 403 from its proxy). No real historical dataset
  exists yet, so no historical performance figure may be quoted.
* While history is short, the backfill logs one expected "Not enough valid
  candles" traceback per early step; it is handled and not a failure.

## Collecting on Railway

Railway's test service can reach Binance (the live scans prove it), but it has
no job runner for this tool. Running the collector there needs a decision from
the owner (for example a separate one-off service on the TEST project that
writes to its own volume). Nothing is deployed for this.

## Forex test checklist (test service only)

1. Owner adds `TWELVE_DATA_API_KEY` to `illustrious-analysis` (value never
   shared in chat) and redeploys.
2. Startup log shows `forex_api_key_configured=True`.
3. Mon-Fri 07:00-20:00 Europe/Zurich the log shows Forex scans instead of
   "Forex scan skipped". The Forex scan budget on the free Twelve Data plan
   is limited; check `--max-requests` before large collections.
