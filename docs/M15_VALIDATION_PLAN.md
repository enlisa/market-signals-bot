# M15_ONLY_V1: historical validation (what exists, what does not)

STATUS: CODE, RUNNER AND TESTS PREPARED. NOTHING HAS BEEN RUN ON MARKET DATA.
Every test uses SYNTHETIC candles in temporary folders. No historical
simulation was started and no result exists. A run needs a separate written
approval (the runner refuses to start without `--approval-ref`). The LEGACY
pipeline files are unchanged (SHA-256 pinned in `tests/test_m15_validation.py`
and `tests/test_m15_runner.py`).

This document describes the code as it is. Delivery, the two-minute rule and
the request budget are in `docs/M15_DELIVERY_AND_BUDGET.md`.

## 1. Components

| File | Role | Status |
|---|---|---|
| `strategy_15m.py` | pure decision function `analyze_15m` (also used by the live scanner) | used live and in replay |
| `entry_rules_15m.py` | pure entry rules: reaction time, approach check, activation cutoff, `evaluate_entry` | used live and in replay |
| `shadow_backfill_15m.py` | `replay_decisions` (one decision per 15m close), `simulate_signals` (live one-open-signal + 30 min cooldown rules), `summarize` | prepared, tested on synthetic data |
| `shadow_simulator_15m.py` | `simulate_m15_candidate`: publication, reaction, approach, pending fill, position replay | prepared, tested on synthetic data |
| `validation_runner_15m.py` | runner: guards, manifest, SHA-256, `STATUS.json` COMPLETE/FAILED, `--verify` | prepared, tested on synthetic data |
| `validation_job.py` | LEGACY runner (`run1`) | unchanged; there is NO `--strategy` flag and no dispatch to M15 |
| `shadow_validate.py`, `shadow_backfill.py`, `shadow_simulator.py` | LEGACY | unchanged; M15 reuses `ClosedView`, `prepare_candles`, `CandleStore` and `_simulate` by import only |

Not implemented (and not planned unless approved): an M15 branch inside
`shadow_validate.validate_signals`; comparing stored M15 signals with a
replay; a Forex replay.

## 2. How the replay works (as coded)

1. `CandleStore` reads the 1m CSV files (read only).
2. `replay_decisions`: for every 15m close `t` it takes `ClosedView.frame(15,
   t, limit)` (candles with `close_time <= t` only; `limit` =
   `CRYPTO_CANDLE_LIMIT`, so early decisions see fewer candles than live) and
   calls `strategy_15m.analyze_15m(window, symbol, market, now=t)`. Every row
   keeps its reason (`qualified`, `score_below_threshold`, `no_direction`,
   `indicators_not_ready`, `INSUFFICIENT_DATA`...). Rows are Python objects in
   memory; nothing is written to SQLite by the replay.
3. `simulate_signals` handles qualified rows chronologically per symbol. A
   candidate is refused as `open_signal_exists` or `cooldown` exactly like
   `signal_tracker.can_register`, using only what the live system would know
   at publication time (`live_status`: `known_at`, `exit_time`).
4. `simulate_m15_candidate` (per candidate, `now` = end of data):
   * `published_at` = candle close + latency (parameter);
   * reaction: `reaction_ok(published_at, deadline)`, else CANCELLED;
   * approach: close of the last 1m candle closed at `published_at`, at most
     180 s old (`price_at`), through `approach_ok`, else CANCELLED;
   * entry: `entry_rules_15m.evaluate_entry` on 1m candles; only candles
     opening after `floor(published_at + 2 min)` can fill; stop first or
     entry+stop in one candle CANCELS; no fill by the deadline EXPIRES;
   * position: the LEGACY `_simulate` (`legacy._simulate`) starting AT the
     fill candle (evaluated as a post-entry candle), holding time counted
     from the fill. (Earlier drafts called this `_priced`; the code calls
     `_simulate`.)
   * a gap in the pending window or position is `INSUFFICIENT_DATA`, never
     interpolated.
5. `summarize` counts every stage and reports gross R, estimated net R and
   profit factor, always labelled DESCRIPTIVE ONLY.

## 3. The runner (`validation_runner_15m.py`)

```
python validation_runner_15m.py --run-name NAME --data-label REAL|SYNTHETIC \
    --approval-ref TEXT [--latency-seconds 0,30,60] [--days N]
python validation_runner_15m.py --verify RUN_FOLDER
```

Fixed locations (same as `validation_job.py`): candles `/data/candles`
(read only), outputs `/data/validation/<run-name>` (new folder, never
reused). CRYPTO only.

Refusals (exit 2, nothing created): missing `--run-name`, `--data-label` or
`--approval-ref`; latency outside 0..600 s; a bot variable present
(`TELEGRAM_BOT_TOKEN`, `DATABASE_PATH`, `ADMIN_CHAT_IDS`, `SHADOW_ENABLED`);
missing candle folder or `manifest.json`; a candle file without a manifest
entry or whose SHA-256 differs from it; a SQLite file in the candle folder;
an existing run folder. There is no command-line option for any strategy
parameter (score threshold, ATR multiple, weights, TP multiples): the code and
configuration are used exactly as they are.

Run life cycle in `STATUS.json`:

| Status | Meaning |
|---|---|
| RUNNING | started. If no process works on it, the run was interrupted: not valid |
| COMPLETE | written LAST, only after every check below passed |
| FAILED | exception, no decision evaluated, an input file not processed, or a failure while hashing/writing. No `report/` exists; a half-written one is renamed `report_INCOMPLETE` |
| CANDLES_CHANGED | a candle file's SHA-256, size or mtime changed (exit 3). Report withheld |

COMPLETE requires: all input files processed; at least one decision
evaluated; candle files identical before and after (SHA-256, size, mtime,
also watched while the run goes); `report.json`, `report.md` and the
per-latency result files written; `SHA256SUMS` written and every file
re-hashed; `manifest.json` written and `MANIFEST.sha256` equal to its hash;
`report/` in its final place; STATUS carries `manifest_sha256`.

`manifest.json` records: complete flag, strategy, runner version, run name,
approval reference, data label, start/finish, latencies, `--days`, the
parameters in force (every `M15_*` setting, `ATR_MULTIPLIER`,
`TP_MULTIPLES`, cooldown, hold limit, fee rate, candle limit, entry model),
SHA-256 of every code file involved (strategy, entry rules, replay,
simulator, cost model, indicators, config, the runner itself), the SHA-256
before and after and the source of every input file, and the SHA-256 of
every output file.

`--verify RUN_FOLDER` re-checks all of it later: status, `report/` present,
`SHA256SUMS`, `MANIFEST.sha256`, the manifest's `complete` flag, input hashes
before = after, and (when the candle folder is available) that the input
files are still the ones used. Any problem means NOT VALID.

A run labelled SYNTHETIC says "not a market result" in its report and on the
console. A run that does not end COMPLETE must not be presented as valid.

## 4. Look-ahead rules and where each is tested

| # | Rule | Test (`tests/test_m15_validation.py`) |
|---|---|---|
| 1 | decision at `t` sees only candles closed at `t` | `test_replay_uses_only_closed_15m_candles_at_each_time` |
| 2 | changing/deleting candles after `t` changes no decision at `t` | `test_decisions_do_not_depend_on_anything_after_the_decision_time` |
| 3 | replay decision = live scanner decision | `test_replayed_decision_equals_the_live_scanner_decision` |
| 4 | `signal_time` is the candle close, never open + 1 min | `test_no_decision_input_comes_from_the_entry_or_position_candles` |
| 5 | fill only after `floor(published_at + 2 min)` | `test_candles_before_publication_plus_two_minutes_never_fill` |
| 6 | simulator = tracker on the same sequences | `test_simulator_matches_the_live_tracker` |
| 7 | threshold 70, weights, gates frozen | no parameter option in the runner; values recorded in the manifest |
| 8 | warm-up: decisions before `M15_MIN_CANDLES` are `INSUFFICIENT_DATA` | `test_replay_produces_candidates_and_records_every_reason` |
| 9 | gaps are `INSUFFICIENT_DATA` | `test_gap_inside_the_entry_window_is_insufficient_data` |
| 10 | position rules (one open, cooldown) use only what was known at publication | `test_rules_use_only_what_was_known_at_publication_time`, `test_replay_rules_match_the_live_tracker_on_the_same_sequence` |
| 11 | a result does not depend on candles after its last event | `test_a_final_result_does_not_depend_on_candles_after_its_last_event` |

## 5. Known limits (the replay is NOT yet a reliable validation)

* Approach check uses the last 1m close (<= 180 s old); historical bid/ask
  does not exist. The fill is a touch of a 1m high/low: no queue, no
  slippage on the fill.
* The cost of a pending fill is the LEGACY market-style ESTIMATE
  (`ESTIMATE_MARKET_STYLE`); it was not re-audited for M15.
* The live fail-closed behaviour, `DATA_UNAVAILABLE`, monitor lag and
  Telegram delivery (see the delivery document) are not modelled.
* 15m candles are rebuilt from 1m candles, not native klines.
* Early decisions see fewer candles than live (`limit`).
* 30 days, 3 Crypto symbols, one market regime: very few qualified signals,
  no out-of-sample period. The threshold 70 was never calibrated and must
  not be tuned on the same data that is reported.
* Forex is not validated (no session filter, no spread, no API key).
* `validation_job.py --strategy` does not exist; the runner is a separate
  entry point.

## 6. Decisions still needed from the owner (not assumed)

* Entry cost for a pending/limit fill (fee side, slippage or not).
* Latency grid (default 0/30/60 s).
* Data length (a 365-day collection is NOT approved).
* Whether Forex is included (needs the Twelve Data key and a collection run).
* The written approval reference for a first run, and where it runs (test
  project only).

## 7. Reporting rules

Counts per stage (candidates, below threshold, no reaction time, price
passed, filled, expired, stop-before-entry, ambiguous, closed by result),
fill rate, gross R, estimated net R, profit factor, with sample sizes and the
sentence: DESCRIPTIVE ONLY, not evidence of profitability. Synthetic output
is never reported as a market result.
