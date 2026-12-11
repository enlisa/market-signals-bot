# Historical candle collection (manual)

PAPER TRADING ONLY. Not connected to the bot, Telegram, the scanners or the
database. It never opens `DATABASE_PATH` and changes no signal, score, SL/TP
or strategy.

## Commands

    # Crypto (Binance public klines, no key needed)
    python market_data_collector.py crypto --out-dir ./candles --days 30
    python market_data_collector.py crypto --out-dir ./candles --symbols BTCUSDT \
        --start 2026-11-01T00:00:00+00:00 --end 2026-12-01T00:00:00+00:00

    # Forex (Twelve Data, needs TWELVE_DATA_API_KEY in the environment)
    export TWELVE_DATA_API_KEY=...        # never printed or stored
    python market_data_collector.py forex --out-dir ./candles --days 7

    # Extend an existing dataset (only newer closed candles)
    python market_data_collector.py crypto --out-dir ./candles --incremental

    # Replace a dataset (explicit confirmation required)
    python market_data_collector.py crypto --out-dir ./candles --days 30 --overwrite --yes

Then: `python shadow_validate.py --db COPY.db --candles-dir ./candles --out-dir ./report`

## Environment variables

* `TWELVE_DATA_API_KEY` (forex only, required)
* optional, same as the bot: `TWELVE_DATA_MAX_PER_MINUTE` (default 8),
  `BINANCE_PRIMARY_URL`, `BINANCE_FALLBACK_URL`, `HTTP_MAX_ATTEMPTS`,
  `HTTP_BASE_DELAY`, `HTTP_MAX_DELAY`
* `--max-requests N` (default 200) caps Twelve Data requests per run.

## Output

`CRYPTO_BTCUSDT.csv`, `FOREX_EURUSD.csv`, ... with
`open_time,open,high,low,close,volume` (UTC ISO-8601; Forex volume is 0, as in
the bot), `manifest.json` (instrument, requested range, source, download
time, SHA-256, full quality report) and `COVERAGE.md`.

## Rules

* Only closed candles. The current minute is never written.
* Nothing is invented: gaps stay gaps. Duplicates keep the last copy
  (counted), invalid OHLC rows are dropped (counted).
* Forex weekend closure (approx. Fri 21:55 to Sun 22:05 UTC) is labelled
  "explained"; holidays are not modelled and appear as UNEXPLAINED gaps.
* No overwrite without `--overwrite --yes`. `--incremental` refuses when the
  file no longer matches the manifest SHA-256, when there is no manifest
  entry, or when the provider's copy of the last stored candle differs.
* Files are written atomically (temp file, then rename). A failed instrument
  is not written; already finished instruments are kept.
* Exit codes: 0 ok, 2 refused, 4 an instrument failed.

## Limits

Twelve Data free plans limit requests per minute and per day: long ranges
need several runs with `--incremental`. Binance spot data may be blocked in
some regions (the bot's fallback host is used automatically). Provider
candles are not tick data: spread and fills remain estimates.
Examples (synthetic fake-provider data only): `docs/examples/SYNTHETIC_data_coverage.md`.
