# Historical shadow validation (manual, read-only)

PAPER TRADING ONLY. Not connected to Telegram, scanning, publishing, the
tracker or `main.py`. It changes no signal, Quality Score, SL/TP or threshold.

## Command

    python shadow_validate.py --db COPY_OF_signals.db \
        --candles-dir ./candles --out-dir ./report \
        [--backfill] [--step-minutes 5] [--days N] [--execution MODEL|REFERENCE]

Exit codes: 0 ok, 2 refused (bad/missing DB), 3 database changed (must never happen).

## Required input

1. `--db`: a SQLite backup/export (a LOCAL COPY, never the Railway database).
2. `--candles-dir`: 1m CLOSED candles, one CSV per instrument, named
   `CRYPTO_BTCUSDT.csv`, `FOREX_EURUSD.csv` (market, underscore, symbol without `/`).
   Columns `open_time,open,high,low,close[,volume]`; ISO-8601 or epoch s/ms.
   The database holds no candles, so without these files nothing can be replayed.
   `--backfill` needs about 3000 minutes of history before the first candidate.

## What it does

* Opens the DB with `immutable=1` (no -wal/-shm created; `mode=ro` only when a
  non-empty -wal file is present), `query_only`, `PRAGMA integrity_check`, no
  migration, SHA-256 and sidecar listing before and after (`input.unchanged`).
* Replays each closed `tracked_signals` row and lists EVERY discrepancy
  (`discrepancies.csv`): level geometry, risk distance, outcome class,
  stored vs replayed gross R, stored R vs hit flags, entry time/price,
  exit time/price, same-candle SL/TP, event_price vs price, legacy result
  names, missing events, missing candles/gaps. Stored data is never altered.
* `--backfill`: runs the LIVE engines over the candles into a temporary
  scratch DB (deleted afterwards), simulates with the execution model, and
  reports sets A, B1, B2 per market.

## Execution and costs

* Crypto `CRYPTO_BID_ASK`: fill at ask (LONG) / bid (SHORT), same risk distance.
  Spread MEASURED only if the row has bid/ask, else ESTIMATE.
* Forex `FOREX_REFERENCE_PRICE`: reference price, all costs ESTIMATE.
* Costs split into fee, spread, slippage (commission for Forex), in R. Gross
  and estimated net R are always separate columns.

## Sample-size and honesty rules

n < 30: INSUFFICIENT SAMPLE, all performance figures hidden. n >= 30:
DESCRIPTIVE ONLY. No significance claims. Crypto and Forex never pooled.
Selection bias, missing data and correlation are disclosed in every report.

## Known limitations

Backfill uses 1m candles for 5m/15m (not native klines), steps at
`--step-minutes`, spread is estimated; filters are uncalibrated; Forex weekend
closure approximate; stop-wins-ties is conservative; the ledger only knows
candidates that passed the entry gate; the production DB has no shadow rows
so B1/B2 come only from the backfill.

Examples (synthetic data only): `docs/examples/SYNTHETIC_*`.
