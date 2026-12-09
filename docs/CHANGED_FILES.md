# Changed files

Compared with `market-signals-bot-main_1.zip`.

| File | Status | Change |
| --- | --- | --- |
| `db.py` | **new** | Connections, `BEGIN IMMEDIATE` transactions, verified backup, schema inspection that stops on any difference, four additive migrations, row-count check before commit, subscribers helpers, CLI (`--check`, `--backup`, `--migrate`) |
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
| `tests/` | **new** | 148 tests, helpers, and a Telegram stand-in used only when the real library is absent |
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
