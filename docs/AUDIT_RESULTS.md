# Audit results and fixes

Source audited: `market-signals-bot-main_1.zip` (11 Python files, empty README,
no tests, no Railway config). Evidence levels: **Reproduced** = run against the
original code; **Code-read** = traced in source.

## Correction to the first audit

The first audit report said the engines were sound. That was wrong. While writing
signal-generation tests I found a **critical** defect that the audit missed:

| # | Severity | Finding | Evidence | Status |
| --- | --- | --- | --- | --- |
| 0 | Critical | `valid_indicator_values` in both engines converts every column to a number, including `trend`, which holds text such as `BULLISH`. `BULLISH` becomes NaN, the check fails, and `analyze_symbol` / `analyze_forex_symbol` return no signal on every call. | Reproduced on the unmodified code (pandas 3.0.5). Not tested on pandas 2.x | Fixed, regression tests added |

I cannot tell from here whether production behaved differently (a different
pandas version, or an earlier code version produced the historical signals in
your database). What is certain: as supplied, the code could not produce a
signal in the environment I tested.

## Second correction: the production `signal_events` layout (found at deployment)

Railway stopped the first deployment with
`signal_events: unexpected column(s) not in any known layout: ['event_price']`.
The schema gate worked as designed and changed nothing, but my assumption was
wrong: I inferred the legacy table from the original code's error ("no column
named price") and assumed it had no price column at all. Production actually
stores the price in an older column called `event_price`, and my layout list
did not know it.

| # | Severity | Finding | Status |
| --- | --- | --- | --- |
| 0b | High (deployment blocker) | Known-layout list lacked the legacy column `signal_events.event_price` | **Fixed**: `event_price` is a known legacy column, preserved untouched. New `price` is added beside it and back-filled from it; new events write both. Unknown columns no longer block unless they are NOT NULL without a default. Regression tests added |

## Findings from the first audit and their status

| # | Severity | Finding | Status |
| --- | --- | --- | --- |
| 1 | Critical | `signal_events` lacks `price` (and possibly `details`); registration, TP and SL writes fail and roll back; signals stay ACTIVE | **Fixed**: `db.py` migrations add both columns; legacy-copy tests pass |
| 2 | High | Duplicate key included scan time; no cooldown; race between scans | **Fixed**: key from market, symbol, direction and closed-candle time; one open signal per symbol checked inside a `BEGIN IMMEDIATE` transaction plus a database guard index; 30-minute cooldown; 8-thread race test |
| 3 | High | No authorization on `/scan`, `/scanforex`, `/testforex` | **Fixed**: `ADMIN_CHAT_IDS`; also a per-market manual scan cooldown |
| 4 | High | Telegram token could be logged by httpx at INFO | **Fixed** (defence in depth): httpx/httpcore/telegram loggers at WARNING, redacting formatter on the only handler. The original behaviour could not be reproduced here (httpx not installed), so the fix is verified on log lines containing the token, not on the real library's output |
| 5 | High | `DATABASE_PATH` default is relative | **Mitigated**: unchanged default for compatibility; startup warns when the path is not absolute; deployment doc requires `/app/data/signals.db`. Needs your confirmation on Railway |
| 6 | High | Stop after TP1/TP2 stored as full -1R loss | **Fixed**: thirds scale-out R model; legacy rows are not rewritten, their R is derived from stored flags |
| 7 | High | 1.5 x 1m ATR stop may be smaller than costs; costs not tracked | **Mitigated, not resolved**: estimated cost/risk is stored and shown for crypto, average R after assumed fees is reported, an optional `MAX_COST_TO_RISK` filter exists and is off. No threshold was changed. Whether the strategy survives costs is still unknown |
| 8 | Medium | Backtest column names | **Fixed**; plus one position per symbol, live cooldown, explicit costs, in/out-of-sample split, confidence intervals |
| 9 | Medium | No max holding time; 1000-candle window | **Fixed**: TIMEOUT after 12 hours (configurable), reported separately and excluded from the TP3/SL rate |
| 10 | Medium | Entry candle skipped for crypto | **Documented, unchanged**: 1m data cannot tell whether the range pre-dates the entry |
| 11 | Medium | Forex silent no-signal when candles are missing | **Improved**: now a WARNING with counts. Behaviour unchanged |
| 12 | Medium | No retry, backoff, 429 handling; Binance 451 | **Fixed**: backoff with jitter, Retry-After, body-level 429 for Twelve Data, client-side limiter, request counter, failover to `data-api.binance.vision` |
| 13 | Medium | Blocking calls on the event loop | **Fixed**: registration, quote, subscribers and statistics run in worker threads |
| 14 | Medium | Broadcast sequential, dead chats retried forever | **Fixed**: throttle, flood-control retry, blocked chats marked (row kept) |
| 15 | Medium | Win rate without sample size | **Fixed**: counts, 95% Wilson interval, "too few to judge" below 30 |
| 16 | Low | Unused config, duplicated constants | **Fixed**: `config.py` is the single source (XAU/USD and the unused API key removed) |
| 17 | Low | Connections closed by garbage collection | **Fixed**: explicit close in every path |
| 18 | Low | `tzdata` missing | **Fixed**: added to `requirements.txt` |
| 19 | Low | No README, tests, deployment docs | **Fixed** |

## What was deliberately not changed

* All strategy constants: score threshold 80, ATR multiplier 1.5, TP at 2R/3R/4R,
  RSI bands, EMA periods, symbols. A test pins them.
* Paper trading only. No order or broker code exists, and a test searches the
  source for order endpoints, signing, brokers and `requests.post`.
* Command names, subscriber table and its rows, existing environment variable names.
* `indicators.py` and `run_backtest.py` (byte-identical to the original).

## Things you should know

* **Signal frequency is unknown.** Fixing bug 0 lets the engines emit signals as
  designed. On synthetic trending data many candles qualify, but synthetic data
  says nothing about real markets. Watch the first days.
* **No profitability claim is made or supportable.** The backtest has not been
  run on real data here, excludes the Quality Score filter, and uses assumed
  costs. Its output says so.
* `data-api.binance.vision` is assumed to serve the same klines and bookTicker
  endpoints. This could not be confirmed here (no network access).
