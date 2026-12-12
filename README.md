# MarketScope

Telegram bot that publishes **paper-trading** Crypto and Forex signals and tracks
them. **It never places orders and never connects to a broker account.**
There is no live-execution code in this project (a test enforces this).

## Telegram commands

| Command | Who | What it does |
| --- | --- | --- |
| `/start` | everyone | Subscribe to signals |
| `/status` | everyone | Bot status |
| `/performance` | everyone | Statistics (descriptive only, with sample sizes) |
| `/scan` | administrator | Scan Crypto now |
| `/scanforex` | administrator | Scan Forex now |
| `/testforex` | administrator | Test the Twelve Data connection |

"Administrator" means the chat/user ids in `ADMIN_CHAT_IDS`. If that variable is
not set, the three commands stay open to every subscriber (previous behaviour)
and a warning is logged at startup. See `docs/ADMIN_CHAT_IDS.md`.

## Environment variables

Existing names are unchanged:

| Variable | Purpose |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | required |
| `TWELVE_DATA_API_KEY` | Forex data (Forex is skipped without it) |
| `DATABASE_PATH` | SQLite file. On Railway it must be `/app/data/signals.db` (the volume) |

New, all optional (defaults in `config.py`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `ADMIN_CHAT_IDS` | unset | Comma-separated ids allowed to run the three scan commands |
| `DB_AUTO_MIGRATE` | `true` | `false` = refuse to start while migrations are pending |
| `COOLDOWN_MINUTES_CRYPTO` / `_FOREX` | `30` | No new signal for a symbol this long after its last one closed (`0` disables) |
| `MAX_HOLD_MINUTES_CRYPTO` / `_FOREX` | `720` | An ACTIVE signal older than this is closed as TIMEOUT |
| `CRYPTO_FEE_RATE` | `0.001` | Assumed fee per side, used for estimates only |
| `MAX_COST_TO_RISK` | unset | Optional cost filter for crypto. Off by default |
| `BINANCE_PRIMARY_URL` / `BINANCE_FALLBACK_URL` | `https://api.binance.com` / `https://data-api.binance.vision` | Market-data hosts |
| `TWELVE_DATA_MAX_PER_MINUTE` | `8` | Client-side request limiter |
| `HTTP_MAX_ATTEMPTS`, `HTTP_BASE_DELAY`, `HTTP_MAX_DELAY` | `4`, `1.0`, `30.0` | Retry/backoff |
| `MANUAL_SCAN_COOLDOWN_SECONDS` | `60` | Minimum gap between manual scans |
| `SHADOW_ENABLED` | `false` | Shadow research ledger (writes to the same database). Off unless set to a true value; only the isolated test service enables it |
| `BACKTEST_DAYS` | `7` | Backtest window |

## Start command

`python main.py` (unchanged). The repository now contains a `Procfile`
(`worker: python main.py`), which Railway's builder (Railpack) uses only when no
start command is set in the Railway service settings. A start command set in the
service settings, or the `RAILPACK_START_CMD` variable, takes priority, so an
existing service keeps behaving as configured. There is no `railway.json` and no
Dockerfile. The bot is a long-running polling worker: it opens no port and needs
no public domain.

## Layout

| File | Role |
| --- | --- |
| `main.py` | Telegram handlers, jobs, startup |
| `config.py` | Single source for symbols, constants, optional settings |
| `db.py` | Connections, transactions, verified backups, versioned additive migrations, subscribers |
| `signal_tracker.py` | Registration rules, monitoring, R maths, statistics |
| `signal_engine.py`, `forex_signal_engine.py` | Signal generation (rules unchanged) |
| `market_data.py`, `forex_data.py` | Data access with retry, failover and rate limiting |
| `http_client.py` | Retry/backoff/429/failover primitives |
| `logging_utils.py` | Secret redaction, httpx log silencing |
| `indicators.py` | EMA, RSI, ATR, volume, trend (unchanged) |
| `backtest.py`, `run_backtest.py` | Exploratory backtest with explicit costs |
| `tests/` | 176 tests |
| `docs/` | Audit results, test report, deployment, rollback, admin setup |

## Running the tests

```
pip install -r requirements-dev.txt
python -m pytest tests
```

Tests use temporary databases only. If `python-telegram-bot` is not installed,
`tests/stubs/` provides a minimal stand-in; with the real library installed the
real one is used.

## Database tool

```
python db.py --check   [path]   read-only report (schema, pending migrations, row counts)
python db.py --backup  [path]   verified backup only
python db.py --migrate [path]   backup, verify, migrate
```

## What the statistics mean

* Quality Score is a heuristic count of agreeing conditions. It is **not** a
  probability of winning and has not been calibrated.
* `/performance` shows TP3-versus-SL rate with a 95% confidence interval and
  marks samples under 30 decided trades as too small to judge.
* R figures use a thirds scale-out model (1/3 at TP1, TP2, TP3; stop not moved).
* Crypto fees are an assumption. Forex spread and slippage are not modelled.
* Nothing in this project is evidence of profitability.
