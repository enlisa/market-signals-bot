# Historical collector service (design, NOT created yet)

PAPER TRADING ONLY. Separate Railway service in the TEST project
`accomplished-manifestation`. Never in `skillful-solace` (production).

## Scope of the first milestone

* Crypto only (Binance spot klines, 1m), 30 days, one manual run.
* Not approved yet: 365-day collection, daily Cron, Forex.

## Configuration (to be approved before anything is created)

| Item | Value |
|---|---|
| Service name | `historical-collector` |
| Project / environment | `079555ad-87d9-4eca-8471-0332104c3cb8` / `5791c2da-69a4-42d2-8587-1d3c97f411b0` |
| Source | `enlisa/market-signals-bot`, branch `feature/marketscope-selective-foundation` |
| Builder | RAILPACK |
| Start command | `python collector_job.py --out-dir /data/candles --days 30` |
| Volume | `collector-volume`, mount `/data`, region `europe-west4-drams3a`, 0.5 GB (see plan limits) |
| Cron schedule | none for the first milestone (single run) |
| Variables | none. NEVER set `TELEGRAM_BOT_TOKEN`, `DATABASE_PATH`, `ADMIN_CHAT_IDS`, `SHADOW_ENABLED` |

`collector_job.py` refuses to start if any of those four variables is present,
if `--days` is outside 1..30, or if the output folder contains a SQLite file.
It prints one report between `===== COLLECTOR REPORT BEGIN/END =====`:
coverage, gaps, duplicates, SHA-256 per file and the storage actually used.

## Isolation

Its own volume (Railway volumes belong to one service), no database code
(`tests/test_collector_isolation.py`, `tests/test_collector_job.py` check a fresh
interpreter loads neither `sqlite3` nor `db`), no Telegram, no Forex code path.

## Plan limits found (Railway bill, 2026-12-12)

The workspace is on the TRIAL plan (no paid plan). Published trial/free limits:
volume 0.5 GB, 3 volumes per project during the trial and 1 afterwards, 0.5 GB RAM
on the free tier. A 1 GB volume is therefore not available; 30 days of crypto needs
about 9 MB, so 0.5 GB is ample. After the trial a second volume, and Cron, may
need the Hobby plan.

## Cost (published rates: RAM $10/GB-month, CPU $20/vCPU-month, volume $0.15/GB-month)

* Volume 0.5 GB: about $0.08 per month.
* One run of a few minutes at under 0.5 GB RAM: well under $0.01.
* Current workspace usage this period: $0.28 against $5.00 trial credit.
These are estimates from published prices, not measured on this service.

## validation_job: states, interruption and leftovers

Each run writes `/data/validation/<run>/STATUS.json`:

| status | meaning | `report/` |
|---|---|---|
| `RUNNING` | started; if no process is alive it was interrupted | never |
| `COMPLETE` | finished, candles verified unchanged (SHA-256 before and after) | yes |
| `FAILED` | the engine failed; candles verified unchanged | never (partial one renamed `report_INCOMPLETE`) |
| `CANDLES_CHANGED` | a candle file changed; the job stopped (exit 3) | never |

SIGTERM (for example a redeploy during a run) leaves `STATUS.json` at
`RUNNING` and creates no valid `report/`. The run's `tmp/` folder may remain
and must not be deleted without first checking that no process is still
running. A run folder is never reused; use a new `--run-name`.

