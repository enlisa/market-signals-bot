# 4H PAPER strategy (separate strategy)

PAPER ONLY. No order execution exists. Disabled unless `FOURH_ENABLED=true`.
It never reads or writes `tracked_signals` / `signal_events` and uses its own
tables, jobs, messages and `/performance4h` report.

## Why

The audit showed the 1m Crypto stop is about 0.19% of price, so assumed
round-trip fees of 0.2% cost about one full R per trade. A 4H stop is
typically 1-3% of price, so the same costs are a small fraction of R and the
strategy can be judged on its own merits.

## Data and candles

* Crypto: Binance 4h and 1d klines. Forex: Twelve Data native 4h and 1day
  (UTC). One evaluation per closed 4H candle and market (`fourh_scan_log`).
* Only fully closed candles are used: a candle opening at T is usable when
  T + 4h <= now. The signal candle must be the one that just closed; a lagging
  feed or a weekend therefore produces no late signal. A scan with a data
  failure or a not-yet-published candle is retried, not marked done.
* Forex 4H scanning is skipped on Saturday and Sunday (UTC).

## Setup (LONG; SHORT mirrors)

1. Daily structure: last closed daily EMA20 > EMA50 and close > EMA50.
2. 4H trend: EMA20 > EMA50 > EMA200 and EMA50 rising over 6 candles.
3. Pullback: within the previous 6 candles price reached the EMA20 zone.
4. Trigger: bullish candle closing above its EMA20 and above the previous high.
5. Not extended: close - EMA20 <= 1.5 ATR.
6. Momentum: RSI 45-65 and rising (SHORT 35-55 and falling).
7. Crypto volume ratio >= 1.0 (Forex has no volume feed).
8. Stop: pullback swing -/+ 0.25 ATR; risk must be 1.0-3.0 ATR.
9. Cost cap: estimated costs <= 0.25 R.

## Trade management (R model)

* Entry: close of the signal candle (reference price).
* TP1 at 1.5 R: half closes, stop moves to entry. TP2 at 3.0 R: the rest.
* Outcomes (gross): stop -1.00 R, TP1 then entry-stop +0.75 R, TP1 then TP2
  +2.25 R, timeout at the 18th candle close at the market R.
* A candle that touches both stop and target counts as stopped, and a TP1
  candle that also returns to entry closes at entry: conservative, flagged
  `ambiguous`, and counted in the report.

## Costs (assumptions, not market data)

Crypto: 2 x (0.10% fee + 0.05% slippage). Forex: 1.0 pip spread + 2 x 0.2 pip
slippage. Configurable (`FOURH_CRYPTO_FEE_RATE`, `FOURH_CRYPTO_SLIPPAGE_RATE`,
`FOURH_FOREX_SPREAD_PIPS`, `FOURH_FOREX_SLIPPAGE_PIPS`). Reports show gross R,
estimated cost R and net R.

## Duplicates and limits

Signal key `FOURH_V1|market|symbol|direction|candle_open` (unique); one active
signal per symbol (unique partial index); at most 2 active per market;
cooldown of 2 candles after a close; opposite direction locked for 4 candles.

## Report

`/performance4h`: per market published/open/closed, result counts, gross, cost
and net R, max drawdown. Win rate, its 95% Wilson range and profit factor are
shown only with at least `MIN_SAMPLE_SIZE` (30) closed trades.

## Not claimed

All thresholds are provisional design values. There is no backtest or
forward evidence yet; nothing here is a prediction of profit.

## Enabling and rollback

Enable by setting `FOURH_ENABLED=true` (restart). To stop, unset it. The 4H
tables are additive and can stay; they are never read by the other strategies.
