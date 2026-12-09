# Test report

Environment (the only one available here; Railway's Python version is unknown): Python 3.13, pandas 3.0.5, numpy 2.5.3, pytest 9.1.1. All tests use
temporary databases. No real network access, no real API keys, no production
data.

## Passed: 176 of 176

Command: `python -m pytest tests` (about 9 seconds).

| File | Tests | What it proves |
| --- | --- | --- |
| `test_db_migrations.py` | 18 | Fresh database reaches v5; migration is idempotent; a legacy copy (no `price`, no `details`) keeps every row with identical original values; backup is created, verified (integrity, counts, SHA-256), holds the pre-migration content and never overwrites another backup; a failed backup aborts with no change; an unknown NOT NULL column without default, a missing required column and duplicate events stop the migration with the file byte-identical; a crash mid-migration rolls everything back; `--check` is read-only; `DB_AUTO_MIGRATE=false` refuses pending migrations; subscribers survive and the blocked flag works; an unknown nullable column is preserved and reported |
| `test_railway_event_price.py` | 27 (tests that run on both layouts, nullable and NOT NULL, count twice) | The exact Railway failure: a database whose `signal_events` has `event_price` (nullable, and NOT NULL) no longer stops the migration; `event_price` and every original value in every table are unchanged; `price` is back-filled from it; second run is a no-op; backup holds the pre-migration layout; new databases do not get `event_price`; register / TP1-TP3 / stop / TIMEOUT-without-price work and write both columns; performance and subscribers read correctly; extra nullable columns are preserved; unknown NOT NULL column still stops with the file byte-identical; migration code contains no DROP, RENAME or DELETE; `python main.py` starts on that layout |
| `test_tracker.py` | 28 | The original `price` failure is gone on a migrated legacy copy (register and close a stuck signal); TP3, stop, stop after TP1, stop after TP1+TP2, short mirror, same-candle stop priority; idempotent updates; scaled R for every case; stable duplicate key; one open signal per symbol; cooldown on and off; 8 threads registering and 6 threads updating produce exactly one signal / one event; pending-entry, expiry, timeout; statistics on empty and legacy data, Wilson interval values, score-band sample sizes, fee-adjusted R |
| `test_http_and_data.py` | 31 | Retry on 5xx, timeouts and connection errors; exponential backoff and cap; Retry-After; 429 exhaustion; no retry on 451/403/400; invalid JSON; body-level 429; errors never contain the URL or key; rate limiter blocks a full window; Binance failover on 451 and on 5xx; preference window and primary probe; both hosts down; closed-candle filter; book ticker; Twelve Data success, missing key, body 429, HTTP 429, error payload, unsupported symbol, request counter; incomplete higher-timeframe buckets dropped |
| `test_engines.py` | 21 | Strategy constants unchanged; indicator sanity; regression for text `trend`; crypto LONG and SHORT signals generated with exact 2R/3R/4R levels, 1.5 x ATR stop, RSI bounds and score breakdown summing to the score; no signal in a flat market; direction always matches the market trend; 1000 candles requested; threshold respected; forex signals with reference candle and no volume score; forex gaps give a warning (never an ERROR or traceback) and no signal, at every clock alignment; a genuine failure still logs ERROR; no unfinished candle used |
| `test_telegram_security.py` | 31 | All six commands registered with the same job schedule; missing token error unchanged; `/start` keeps existing subscribers; `/status` and `/performance` work for non-admins; the three admin commands refuse non-admins without scanning, allow admins (also by user id in a group), and stay open when unset; id parsing; manual scan cooldown; publish registers, broadcasts and dedupes, runs blocking work off the event loop; optional cost filter; forex reference entry; blocked chats and flood control; late-alert flag; TIMEOUT via the monitor; **`python main.py` run as a subprocess** on a legacy database copy (backup, migration, polling, token not in output, second start does nothing) and refusing a mismatched schema with the file unchanged; token, API keys, auth headers and tracebacks are redacted; httpx logger silenced; no order-execution or broker code in the source; only public GET endpoints; environment variable names backward compatible |
| `test_future_extensibility.py` | 2 | A future migration (simulated v5) can add a table with backup and verification and does not break the schema check; status and event types are unconstrained free text |
| `test_backtest.py` | 18 | Hand-computed trade outcomes (+3R, -1R, 0R after TP1, end of data, short mirror, same-candle stop priority); fee and spread drag matches the hand calculation; metrics (win rate, profit factor, drawdown, intervals); chronological 70/30 split; the evidence statement never claims profit on small or noisy samples; the full pipeline runs on synthetic frames with the real indicator columns; one position at a time and cooldown; costs never improve results; no look-ahead in the timeframe merge; entry rules match the live engine |

## Revision 3: production `event_price` deployment failure

Railway error: `signal_events: unexpected column(s) not in any known layout: ['event_price']`.
Root cause and fix are in `AUDIT_RESULTS.md` and `CHANGED_FILES.md`. Evidence:

* Old rule applied to a fixture with `event_price`: flags `['event_price']`
  (the Railway message). New code: no problems, `event_price` reported as a
  preserved legacy column.
* Full suite: **176 passed** (was 148); also run at clock shifts 0, 3, 7 and 14:
  176 passed each time.
* Rehearsal on a temporary copy of the layout (CLI): `--check` read-only (file
  hash unchanged), `--migrate` applied v1 to v5, backup verified, row counts
  4/4/2 before and after, `price` equals `event_price` on every event, SQLite
  `integrity_check` ok, a second `--check` shows no pending migrations.
* The original (pre-audit) code reads that migrated copy correctly.
* **Not proven:** the real production table. Only the column `event_price` is
  known from the error message. Its NOT NULL / default / other properties are
  unknown, so both variants are tested. Run `python db.py --check` first.

## Revision 2: the failing test reported by the independent review

`test_forex_insufficient_candles_warns_and_returns_none` failed on the
reviewer's run and passed on mine. Cause, reproduced:

* **Product defect.** When 1m gaps left no complete 15m (or 5m) candle,
  `resample_forex_data` raised a plain `ValueError`, and `analyze_forex_symbol`
  logged it as `ERROR` with a traceback, not the intended WARNING. The result
  was still `None`, so no wrong signal, but the log level was wrong.
* **Why it was intermittent.** The test data is anchored to the wall clock.
  Whether a complete 15m bucket exists depends on where the data falls relative
  to the quarter hour. For this seed, 3 of the 15 alignments (data shifted by
  2, 3 or 4 minutes) have none. The test passed on the clock minute I ran it
  and failed when the minute fell on one of those alignments. This was my
  test's flaw, and I did not catch it because I ran the suite only at one
  moment.
* **Fix.** `forex_data.InsufficientDataError` (a `ValueError` subclass) is
  raised when no complete bucket exists; `analyze_forex_symbol` logs it as a
  WARNING without a traceback and returns `None`. Unexpected exceptions still
  log ERROR (tested).
* **Tests.** The original test now also asserts no ERROR record. A new test runs
  all 15 clock alignments plus a deterministic every-third-candle-missing
  pattern and asserts WARNING only, no traceback. I confirmed the new test fails
  on the previous code.
* **Clock sweep.** `TEST_CLOCK_SHIFT_MIN` (test helper only, default 0) shifts
  the synthetic data. The whole suite was run at shifts 0 to 14:
  **176 passed at every one of the 15 alignments.**

Run it yourself: `for k in $(seq 0 14); do TEST_CLOCK_SHIFT_MIN=$k python -m pytest tests -q; done`

## Also run (not part of pytest)

* Python syntax check of all `.py` files: passed.
* Import of every module, and of `main` with the stub: passed.
* Rehearsal of `db.py --check` then `--migrate` on a temporary legacy copy: no
  problems found, counts 4/4/2 before and after, backup verified.
* Previous code run against the migrated copy: registered and closed a signal and
  read statistics and subscribers, which supports the rollback plan.

## Not performed

| Not done | Why | Consequence |
| --- | --- | --- |
| Real `python-telegram-bot` import and handler behaviour | Library not installed, installs are blocked | A stub proves command names, wiring and handler logic only. `Forbidden`, `RetryAfter` and `Application` usage follows the v20 to v22 API from memory |
| Live Binance, `data-api.binance.vision` and Twelve Data calls | No outbound access to those hosts, no API key | Retry, failover and limiter are tested with mocked responses. That the fallback host serves klines and bookTicker is an assumption |
| pandas 2.x and other Python versions | Only one environment available | `requirements.txt` allows pandas 2. The text-`trend` bug was only observed on pandas 3.0.5 |
| Migration on the real production database | Not available, and you asked not to touch it | The schema was inferred from the error message. The tool stops on any difference; run `python db.py --check` first |
| Backtest on real market data | No network | The pipeline is tested on synthetic data only. No backtest result exists and none is claimed |
| Railway deployment and its start command | Not allowed, and no Railway config in the repository | Entry point verified as `python main.py` via subprocess; the real Railway command must be read from the service |
| Load and long-run behaviour (days of running, large database) | Not feasible here | Unknown |
| Real signal frequency | Needs live data | Unknown. See the note in `AUDIT_RESULTS.md` |

## Reliability upgrade: 304 passed, 0 failed

## Signal limit upgrade: 338 passed, 0 failed
