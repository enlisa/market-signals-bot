# Selective signals and Quality Score v2

Goal: fewer, better-filtered signals for the existing 1m/5m/15m Crypto and
Forex strategies. Entry rules, stop-loss (1.5 x ATR), take-profit levels
(2/3/4 R), the scale-out R model and `MIN_SCORE = 80` are unchanged.
Everything below can be switched off (see Rollback).

## Why the old score did not select

An engine only scored a direction after the entry gate had already
required: 15m and 5m trend agreeing, price on the right side of EMA20 and
RSI inside a range. The legacy score then paid points for those same facts:

| Legacy component | Points | Already guaranteed by the gate |
|---|---|---|
| Trend (15m 15, 5m 10) | 25 | yes, always full |
| Timeframe confirmation (close vs EMA20 on 15m/5m) | 20 | almost always, and it is the same idea as the trend stack |
| RSI zone (8) | 8 | nearly always (gate 50-70, score 50-68) |
| Entry: price vs EMA20 (8/10) | 8-10 | yes, always |
| Entry: EMA20 slope (7/10) | 7-10 | correlated with the trend stack |
| ATR quality (crypto 15) / volatility (forex 20) | 15-20 | broad band, almost always full |

So a signal began at roughly 55 of 100 points before any real evidence,
and the 80 threshold removed little. Correlated readings of one idea
(trend stack, close above EMA20, EMA20 slope) were counted three times.

## Quality Score v2

Only information the gate does not decide, one family per independent idea:

| Family | Crypto | Forex | Measures |
|---|---:|---:|---|
| Trend strength | 25 | 30 | 15m EMA20-EMA50 gap in ATR (0.5 / 1.0 / 1.5 / 2.0) |
| Entry location | 25 | 25 | distance from EMA20 in ATR: <=0.5 best, >1.5 scores 0 |
| Momentum | 15 | 20 | RSI sweet zone (LONG 52-65, SHORT 35-48) + 3-bar RSI direction |
| Volume | 20 | - | relative volume (1.0 / 1.2 / 1.5 / 2.0); Forex has no volume feed |
| Volatility regime | 15 | 25 | ATR against its own 50-bar median (0.8-1.6 best) |

Not scored: the 5m trend and EMA slope (correlated with the trend stack),
price above EMA20 (gate), and fees. Round-trip fees are reported as `fee_r`
but kept out of the score on purpose: a cost is not evidence of setup
quality, and including it would turn the score into a near-switch for 1m
Crypto, where the stop is about 0.1-0.2% of price against 0.2% round-trip
fees. Cost control stays with the existing opt-in `MAX_COST_TO_RISK`.

The score ranks setup quality. It is NOT a probability of profit, and no
claim is made that v2 improves results; that needs forward paper evidence.

## Additional entry gates (selective filters)

| Rule | Default | Removes |
|---|---|---|
| Extension | `MAX_EXTENSION_ATR=1.5` | entries chasing price far from EMA20 |
| Trend separation | `MIN_TREND_SEPARATION_ATR=0.5` | EMA stacks in tight ranges (an ordered stack alone passes in chop) |
| Crypto volume | `MIN_VOLUME_RATIO_CRYPTO=1.0` | below-average-volume candles (old score still gave 3 points at 0.8) |

All are PROVISIONAL design values, not fitted to results.

## Duplicate and whipsaw rules

Tracker level (same market and symbol, any status of the earlier signal):

* Reversal lockout (`REVERSAL_LOCKOUT_MINUTES=60`): no opposite-direction
  signal within 60 min of the previous one.
* Repeat level (`REPEAT_LEVEL_MINUTES=120`, `REPEAT_LEVEL_RISK_MULTIPLE=1.0`):
  a same-direction signal inside 120 min is a duplicate unless the new entry
  is at least one previous risk distance beyond the old entry.

Scan level, before publication:

* Crypto: BTC, ETH and SOL move together, so the best score per direction.
* Forex: signals with the same signed currency exposure are one bet
  (LONG EUR/USD and LONG EUR/CHF are both long EUR); the best score stays.

Existing rules (one open signal per symbol, cooldown after close, signal-key
dedupe) are untouched.

## Expected effect (not a result)

On synthetic random-walk data the new rules passed about 2% of what the
legacy rules passed (1 of 150 runs versus 52). Synthetic data has no volume
spikes, so this is an upper bound on the reduction, not a forecast. Real
frequency must be measured on forward paper data. The extra rejections are
logged with a reason code (`extended_entry`, `weak_trend_separation`,
`low_volume`, `reversal_lockout`, `repeat_level`, `correlated_with_<symbol>`).

## Rollback (no deploy needed beyond an env change)

* `SCORE_MODEL=legacy` restores the previous score exactly.
* `SELECTIVE_FILTERS=false` removes the extra gates, the correlation filter
  and the tracker duplicate rules.

Historical records are never rewritten. New signals carry `score_model` in
memory and logs; the database schema is unchanged. Records written under v2
and legacy are not comparable by Quality Score band.

## Known limits

* Interaction with the hourly cap (PR #4) is by design additive: both can
  be active, and the cap picks from what survives these filters.
* The 1m Crypto cost problem found in the audit (fees about 1 R per trade)
  is not solved here. The separate 4H strategy addresses it structurally.
