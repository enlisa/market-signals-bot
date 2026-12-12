# Changed files

Compared with `market-signals-bot-main_1.zip`.

| File | Status | Change |
| --- | --- | --- |
| `db.py` | **new** (revision 3 adds legacy-column handling and migration 5) | Connections, `BEGIN IMMEDIATE` transactions, verified backup, schema inspection that stops on any difference, four additive migrations, row-count check before commit, subscribers helpers, CLI (`--check`, `--backup`, `--migrate`) |
| `http_client.py` | **new** | Retry, backoff with jitter, Retry-After, geo-block detection, body-level rate limit, sliding-window limiter; never logs URLs or headers |
| `logging_utils.py` | **new** | Redacting formatter (token URLs, env secrets, auth headers, tracebacks); httpx/httpcore/telegram at WARNING |
| `config.py` | rewritten | Single source of constants and optional settings; removed XAU/USD and unused API key; paper-only flags kept |
| `signal_tracker.py` | rewritten | All SQL through `db.py`; atomic registration; stable duplicate key; open-signal and cooldown rules; scale-out realized R; TIMEOUT; statistics with sample size and confidence intervals; no work at import time |
| `main.py` | rewritten | Admin authorization; manual scan cooldown; token-safe logging; backup/migration at startup that stops on mismatch; blocking work in threads; throttled broadcast with flood control and blocked-chat handling; shared monitor with timeout and late-alert flag; clearer messages; same commands, jobs and variable names |
| `market_data.py` | modified | Retry/backoff, host failover to `data-api.binance.vision`, `get_book_ticker`; symbols from config |
| `forex_data.py` | modified | Retry/backoff, `InsufficientDataError`, body-level 429, client-side limiter, request counter, no key in errors |
| `signal_engine.py` | modified | **Trend validation bug fixed**; 1000 candles; `signal_candle_time`; constants from config (values unchanged) |
| `forex_signal_engine.py` | modified | **Trend validation bug fixed**; `signal_candle_time`; warning (no traceback) when candles are insufficient, including when no complete 5m/15m candle exists; constants from config |
| `backtest.py` | rewritten | Correct columns, live-matching entry rules, one position per symbol plus cooldown, explicit per-leg costs, gross and net results, chronological split, confidence intervals, cautious wording |
| `requirements.txt` | modified | Added `tzdata` (timezone data for `Europe/Zurich` on slim images) |
| `requirements-dev.txt` | **new** | `pytest`, development only |
| `README.md` | rewritten | Was empty |
| `.gitignore` | **new** | Databases, backups, caches, backtest output, `.env` |
| `docs/` | **new** | `AUDIT_RESULTS.md`, `TEST_REPORT.md`, `CHANGED_FILES.md`, `DEPLOYMENT.md`, `ROLLBACK.md`, `ADMIN_CHAT_IDS.md`, `EARLY_ENTRY_ARCHITECTURE.md` (design only) |
| `tests/` | **new** | 176 tests, helpers, and a Telegram stand-in used only when the real library is absent |
| `indicators.py` | unchanged | Byte-identical |
| `run_backtest.py` | unchanged | Byte-identical |

## Dependencies

Only `tzdata` was added to production requirements (the time zone database that
`zoneinfo` needs for Zurich time on minimal images). It is free and has no
network behaviour. `pytest` is for development only. No paid API or service was
added; `data-api.binance.vision` is a free public Binance host.

## Removed functionality

* `XAU/USD` in `config.py` and the unused `ANTHROPIC_API_KEY` constant. Neither
  was used by any module, and `/status` already says Gold is not enabled.
* The per-module symbol lists and multipliers (now in `config.py`, same values).
* The `signal_already_registered` check by timestamp key is replaced by the
  candle-based key (the function name remains).

## Changes between the previous ZIP and this one

| File | Change |
| --- | --- |
| `forex_data.py` | New `InsufficientDataError(ValueError)`, raised instead of a plain `ValueError` when gaps leave no complete 5m/15m candle |
| `forex_signal_engine.py` | Imports it; `analyze_forex_symbol` logs it as WARNING without traceback and returns `None`. Other exceptions still log ERROR. No strategy logic changed |
| `tests/test_engines.py` | Original test now asserts no ERROR; new all-alignments regression test; new test that real failures still log ERROR (19 to 21 tests) |
| `tests/helpers.py` | Optional `TEST_CLOCK_SHIFT_MIN` env var for the clock-alignment sweep (default 0, no behaviour change) |
| `docs/TEST_REPORT.md`, `docs/CHANGED_FILES.md`, `README.md` | Test counts (148) and the revision explanation |

Everything else is byte-identical to the previous ZIP (including `docs/EARLY_ENTRY_ARCHITECTURE.md`; the Early Entry module is not implemented).

## Changes in revision 3 (production `event_price` failure)

| File | Change |
| --- | --- |
| `db.py` | `event_price` is a known legacy column (`EVENTS_LEGACY_KNOWN`): tolerated, never required, never created on new databases, never dropped or renamed. `inspect_schema_details` returns (blocking problems, preserved-column notes). Unknown columns now block only if NOT NULL without a default (the application could not fill them); nullable or defaulted extras are preserved and reported. `--check` shows `notes`. New migration 5 copies `event_price` into the new `price` column where `price` is empty (writes only the new column; idempotent) |
| `signal_tracker.py` | `insert_event` detects `event_price` and writes it together with `price`, so old and new readers agree. If `event_price` is NOT NULL without a default and an event has no price, it stores 0.0 to satisfy the constraint (`price` stays NULL) |
| `tests/test_railway_event_price.py` | **new**, 27 tests for the exact failure |
| `tests/helpers.py`, `tests/test_db_migrations.py`, `tests/test_telegram_security.py`, `tests/test_future_extensibility.py` | Fixtures for the `event_price` layout; expectations moved from v4 to v5; the "unknown column stops" tests now use NOT NULL / missing required columns, since nullable extras are tolerated by design |
| `docs/DEPLOYMENT.md`, `docs/ROLLBACK.md`, `docs/AUDIT_RESULTS.md`, `docs/TEST_REPORT.md`, `README.md` | v5, `event_price`, results |

Not changed: strategy thresholds, engines, backtest, Telegram commands, admin
rules, the HTTP layer. Engines and backtest do not read the database.

Behaviour change to be aware of: the schema gate is less strict than before
(nullable unknown columns pass). This follows your instruction to preserve
compatibility with the existing database; it is safe because migrations only
add columns and indexes.

## Reliability upgrade (marketscope-reliability-upgrade)
Modified: config.py, main.py, signal_tracker.py, tests/conftest.py,
tests/test_telegram_security.py, tests/test_tracker.py.
New: notifications.py, audit_history.py, tests/test_lifecycle.py,
tests/test_notifications.py, tests/test_dashboard_and_audit.py,
docs/ENTRY_EXPIRY.md, docs/HISTORICAL_AUDIT.md, docs/FOREX_INVESTIGATION.md.
New optional env vars: ENTRY_MODEL, ENTRY_VALIDITY_MINUTES_CRYPTO/FOREX.
No schema migration added; event_price preserved.

## Signal limit (marketscope-signal-limit)
New: signal_limits.py, tests/test_signal_limits.py, docs/SIGNAL_LIMITS.md.
Modified: config.py, main.py (publish_new_signals, broadcast return value), tests/test_telegram_security.py (env allow-list).
New env vars: MAX_SIGNALS_PER_HOUR, MIN_SIGNAL_QUALITY_SCORE, SIGNAL_RATE_WINDOW_MINUTES.
