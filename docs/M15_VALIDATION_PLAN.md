# M15_ONLY_V1: technical plan for historical validation

STATUS: CODE AND TESTS PREPARED, NOTHING RUN. `shadow_backfill_15m.py` and
`shadow_simulator_15m.py` exist and are tested on SYNTHETIC data only. They
are not wired into `validation_job.py`, no historical simulation was started
and no result exists. Every execution step needs separate approval. The
LEGACY pipeline files are unchanged (SHA-256 pinned in
`tests/test_m15_validation.py`).

Rules applied in the replay (as `signal_tracker.can_register`): one open
signal per symbol (open until the live system KNOWS it is finished, i.e. the
closing of its last candle) and a 30-minute cooldown counted from the
stored exit time (candle open for stop/TP3/cancel, deadline for an expiry).
Candidates cancelled before registration (reaction time, price already
passed) block nothing. Prefix tests prove the rule outcome of each candidate
uses only information available at its publication time.

Known limits of the prepared code: the live Binance bid/ask check is
approximated with the last closed 1m close (at most 180 s old); the live
monitor can learn about a finished signal up to ~60 s later than the replay;
the entry cost for a pending fill is the conservative market-style
ESTIMATE; Forex session filtering is not applied; `validation_job.py
--strategy` dispatch is not implemented.

## 1. Why the current pipeline cannot be reused as it is

| Where | What it assumes (LEGACY) | Problem for 15M |
|---|---|---|
| `shadow_backfill.backfill` | replays `signal_engine.analyze_symbol` / `forex_signal_engine.analyze_forex_symbol` every `step_minutes` (5 or 15) | calls the LEGACY engines; 15M needs `strategy_15m.analyze_15m` once per closed 15m candle |
| `shadow_ledger` hook | records a candidate with `signal_time` = candle time of a 1m-driven decision | `signal_engine_15m` never calls it; there is no 15M candidate record, so rejected candidates (below 70, price passed, no reaction) are not stored |
| `shadow_simulator._simulate` (l. 259, 291) | `entry_time = signal_time + 1 min`; reads 1m candles with `open_time > signal_time`; entry is a MARKET fill at `entry` | if `signal_time` were the 15m OPEN, minutes 10:01-10:14 INSIDE the signal candle would be replayed after the "entry" (look-ahead); even with `signal_time` = candle close the fill model is wrong: the 15M entry is a fixed-price PENDING order with a 2-minute activation cutoff, a stop-before-entry cancellation and a 15-minute deadline |
| `shadow_validate.anchor_time` / `validate_signals` | published signals are replayed from the stored `entry_time` floor to the minute | for a published M15 LIMIT signal `entry_time` is the FILL candle, so the fill candle itself is skipped and the pre-fill window is ignored |
| `cost_model` | market-style entry (fee + slippage + half spread both ways) | a limit/pending entry has a different cost; the assumption must be decided, not copied |

## 2. Design (additive; LEGACY code paths stay byte-identical)

New modules, so `shadow_simulator.py`, `shadow_backfill.py` and
`shadow_validate.py` are not edited except for one dispatch line each:

1. `shadow_backfill_15m.py`
   * Uses `ClosedView.frame(15, t, limit)` with `t` = each 15m CLOSE time
     (`side="right"` already returns only candles with `close_time <= t`).
   * Calls the pure `strategy_15m.analyze_15m(frame, symbol, market, now=t)`
     (the same function the live scanner calls; no re-implementation).
   * Records EVERY gate-passing candidate, qualified or not, with reason
     (`no_direction` counts only), score, breakdown, entry, SL, TP1-3,
     `candle_open`, `candle_close`, `valid_until`. Scratch SQLite only.
2. `shadow_simulator_15m.py`
   * `published_at = candle_close + latency` (latency is a parameter,
     reported at 0 s, 30 s and 60 s; live scans every 60 s).
   * Reaction check: `entry_rules_15m.reaction_ok(published_at, valid_until)`.
   * Approach check: the CLOSE of the last 1m candle closed at or before
     `published_at` through `entry_rules_15m.approach_ok`. Binance bid/ask
     history does not exist, so this approximates the live quote check; the
     report must say so.
   * Entry replay: call `entry_rules_15m.evaluate_entry` on the 1m candles
     (the same pure function the unit tests tie to the tracker), so
     simulator and live rules cannot drift apart.
   * After the fill: replay as the tracker does (fill candle evaluated as a
     post-entry candle, stop priority, TP1/TP2/TP3, MAX_HOLD counted FROM
     THE FILL, `TIMEOUT` at the last close). Reuse `_priced` and
     `cost_model` unchanged except for the entry-cost decision below.
3. `validation_job.py`: new flag `--strategy M15_ONLY_V1` (default unchanged =
   LEGACY, so `run1` is reproducible). All existing refusals stay: no bot
   DB, no Telegram token, no network, candle files and `manifest.json`
   read-only, SHA-256 before and after, status COMPLETE only when everything
   finishes.
4. `shadow_validate.validate_signals`: for rows whose strategy is
   `M15_ONLY_V1`, anchor at `activation_not_before` and replay the PENDING
   window (not at the fill candle).

## 3. Look-ahead rules (each one gets a test BEFORE any run)

1. Decision at `t` sees only candles with `close_time <= t`; indicators are
   computed on that frame only.
2. Changing or deleting every candle after `t` must not change any decision
   at `t` (mutation test on the 1m store).
3. Backfill decision at `t` equals what `signal_engine_15m` returns for the
   same frame (equivalence test: replay vs live code path).
4. `signal_time` for 15M is the candle CLOSE; the simulator never uses
   `signal_time + 1 min` for 15M.
5. A 1m candle may fill the entry only if `open_time > floor(published_at +
   2 min)` and `open_time + 1 min <= deadline`.
6. Simulator and tracker give the same event for the same synthetic 1m
   sequences (fill, stop-first, same-candle ambiguity, expiry, gap).
7. Threshold (70), weights, RSI gates, ATR bands are FROZEN before the first
   run. No parameter is tuned on the data that is then reported.
8. Warm-up: `M15_MIN_CANDLES = 250` (62.5 h). Decisions before the warm-up
   are INSUFFICIENT_DATA and excluded, never filled with LEGACY data.
9. Gaps in 1m data inside a pending window or a position: `INSUFFICIENT_DATA`
   (existing behaviour), never interpolated.

## 4. Decisions needed from the owner (not assumed)

* Entry cost for a pending/limit fill (fee side, slippage 0 or not).
* Latency grid (0/30/60 s proposed).
* Data length. 30 days of 1m data give about 2,880 15m candles per symbol;
  after the warm-up this yields very few qualified signals, far too few for
  any conclusion. A 365-day collection would be needed and is NOT approved.
* Whether Forex is included (needs the Twelve Data key and a collector run;
  not approved).

## 5. Reporting rules

Counts per stage (candidates, below threshold, no reaction time, price passed,
filled, expired, stop-before-entry, ambiguous, closed by result), fill rate,
gross R, estimated net R, profit factor and drawdown per symbol, with sample
sizes and the sentence: DESCRIPTIVE ONLY, synthetic or historical, not
evidence of profitability. A run that does not finish COMPLETE is not
presented as valid.

## 6. Effort and order

1. Equivalence and no-look-ahead tests (synthetic data, no network).
2. `shadow_backfill_15m.py` and `shadow_simulator_15m.py` with their tests.
3. Dispatch in `validation_job.py`, tests for refusals and LEGACY identity
   (a golden test that the LEGACY path produces identical output on a fixed
   synthetic data set).
4. Owner approval, then one validation run on the existing 30-day candles
   (descriptive, small sample) in the test project only.
