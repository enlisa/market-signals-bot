# Shadow research foundation

Research-only layer. It records and measures; it never changes, blocks or
sends a public signal. Paper trading only.

## What it does

`shadow_ledger.observe_candidate()` is called by `signal_engine.analyze_symbol`
and `forex_signal_engine.analyze_forex_symbol` right after the legacy score
is computed and BEFORE the `MIN_SCORE` threshold. Every candidate that passed
the entry gate is stored in `shadow_candidates`, whether the threshold then
rejects it (`score_passed=0`, `rejection_reason`) or accepts it.

The hook never raises, never alters the return value and never sends
anything. It is **OFF by default**: it only runs when `SHADOW_ENABLED` is
explicitly set to a true value (`1`, `true`, `yes`, `on`). The ledger writes
to the same database as the live signals and has no retention policy yet, so
it must stay disabled in production until a separate explicit approval and a
retention policy exist. The isolated test service sets `SHADOW_ENABLED=true`
explicitly.

## Modules (all independent, none imported by main, notifications, tracker or db)

| Module | Purpose |
| --- | --- |
| `shadow_ledger.py` | additive table `shadow_candidates`, created lazily (`CREATE TABLE IF NOT EXISTS`, no migration) |
| `market_regime.py` | TRENDING / RANGING / HIGH_VOLATILITY / UNCLEAR on closed candles |
| `market_structure.py` | confirmed pivots, HH/HL/LH/LL, BOS, CHOCH (no repainting) |
| `entry_quality.py` | EMA20 distance in ATR, momentum, candle confirmation, lateness |
| `exposure_filter.py` | signed exposure legs and MEASURED correlation; clusters; blocks nothing |
| `cost_model.py` | Crypto (fees, spread, slippage) and Forex (spread, slippage, commission) costs, labelled MEASURED/ESTIMATE |

Regime, structure and the correlation context are computed on the 15m frame,
entry quality on the 1m frame (recorded in each JSON under `timeframe`).

## Rules that are tested

* Closed candles only; no look-ahead (indicators and regime at candle k are
  identical with or without later candles).
* A pivot needs `STRUCTURE_PIVOT_STRENGTH` candles on each side and is known
  only after they close; appending candles never moves an earlier pivot.
* A wick beyond a swing is not a break: BOS/CHOCH need a CLOSE.
* No correlation value is invented. Without enough aligned data the status
  is `NO_DATA` and nothing is merged on numbers.
* Gross R and net R are separate; `net_r` is `None` when gross R is unknown.
  Every cost component is labelled `MEASURED` or `ESTIMATE`.
* Historical tables, rows and `event_price` are untouched.

## Configuration (`config.py`)

`SHADOW_ENABLED` (env, default **false**; the test service sets it to true), `CORRELATION_THRESHOLD` (env, default
0.7), plus research constants for regime, structure, entry quality and the
cost ESTIMATES. None are calibrated on data.

## Limitations

* Only candidates that pass the entry gate are recorded. Candidates the gate
  rejects are not.
* Only the first scan to see a closed 1m candle is stored (one row per
  market, symbol, direction, candle).
* The live engines pass no spread, so shadow costs are estimates.
* Outcomes of shadow candidates are not simulated yet; the ledger stores the
  levels so a later, separate job can evaluate them on closed candles.
* Correlation is measured only against peers seen within
  `CORRELATION_WINDOW_MINUTES` in the same process.
