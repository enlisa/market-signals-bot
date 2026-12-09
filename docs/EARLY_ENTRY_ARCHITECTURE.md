# Early Entry Intelligence: architecture requirements (future phase)

Status: **design only. Nothing in this document is implemented in the current
release.** The bot stays **PAPER TRADING ONLY**: no orders, no broker accounts,
no execution. Early alerts are information for a human reading Telegram.

## 1. Goal and honest limits

The module should judge, before price reaches a planned entry zone, whether a
high-quality setup is forming, and warn in time. It is not "send the existing
signal sooner".

* Nobody can guarantee price will reach a level, or reach it in 2 minutes.
  The module may only publish a **probability with an uncertainty range** and
  an **expected-arrival window**, both derived from measured history and always
  labelled as estimates. It must never print a fixed arrival time.
* "Probability" is only legitimate if it is calibrated against logged outcomes
  (see section 8). Until enough outcomes exist, show the raw state
  ("candidate, uncalibrated") instead of a percentage.
* The 2-minute target is a **target, measured and reported**, not a promise.
  Where data cadence cannot support it (forex today), the alert is not sent as
  "2 minutes before"; it is marked LATE or not produced.

## 2. Lifecycle (state machine)

```
            ┌────────────── CANCELLED (setup invalid / expired) ◄───────────┐
            │                                                               │
 (none) ─► EARLY_OPPORTUNITY ─► PRE_ENTRY_ALERT ─► ENTRY_CONFIRMED ─► existing signal lifecycle
                │                     │                 ▲             (ACTIVE → TP/SL/TIMEOUT)
                │                     └─► LATE ─────────┘
                └──────────► LATE (price reached the zone before a useful warning could be sent)
```

| State | Meaning | Rule |
| --- | --- | --- |
| EARLY_OPPORTUNITY | Conditions are forming; price still far from the zone | Internal or low-priority message. Not an entry instruction |
| PRE_ENTRY_ALERT | Price is within the model's approach distance; a warning can still be delivered | Sent only if the estimated lead time exceeds delivery latency plus a safety margin |
| ENTRY_CONFIRMED | The existing live entry conditions are met on closed data | This is the only state that creates a tracked signal, through the existing `register_signal_ex` path (same duplicate, cooldown and one-open-signal rules) |
| CANCELLED | Structure broke, trend or MTF agreement lost, volatility spike, spread/liquidity degraded, or the setup expired | Always logged with the reason. Counts as a false alert if a PRE_ENTRY_ALERT had been sent |
| LATE | Entry reached before a warning of the minimum useful lead could be delivered | Recorded, and the message says it is late. Never relabelled as early |

Transitions are driven by timestamps taken from market data and from the
bot clock, both stored, so lead time is **measured**, never assumed.

## 3. Inputs the evaluator must use

All must be computed from closed candles or explicit live snapshots, with no
look-ahead.

| Input | Source today | Notes |
| --- | --- | --- |
| Price action, market structure (swing highs/lows, break/hold of structure) | Candles | New code; not in `indicators.py` |
| Volume and volume change | Binance klines (crypto). Forex: Twelve Data volume is unreliable, so forex has no volume score today and the module must degrade gracefully | Already handled for scoring |
| Momentum, price velocity | Candles (rate of change over N bars, ATR-normalised) | New |
| Volatility, ATR | `indicators.py` (`atr14`) | Existing |
| EMA and RSI | `indicators.py` (`ema20`, `rsi14`) | Existing, strategy thresholds untouched |
| Multi-timeframe agreement (1m, 5m, 15m) | Engines already resample and merge without look-ahead | Reuse |
| Distance to planned entry zone | Last price vs. planned entry, in ATR units | New |
| Liquidity and spread | Crypto: `get_book_ticker` already exists. Forex: no reliable free source | Optional input; absent means "unknown", never "good" |
| Probability and uncertainty of reaching the zone | Calibrated model | Section 8 |

## 4. What the current code already supports

Verified by reading the code and by `tests/test_future_extensibility.py`:

* **Additive migrations.** `db.MIGRATIONS` is an ordered list. A future v5 can
  add tables; the runner backs up and verifies first, runs in one transaction,
  and the schema check does not reject extra tables. Tested with a simulated v5.
* **Free-text states.** `tracked_signals.status` and `signal_events.event_type`
  have no CHECK constraint, so new values need no table rebuild.
* **Single entry gate.** All signals pass through `register_signal_ex`, so an
  early-entry module cannot create duplicate or overlapping signals by
  construction: ENTRY_CONFIRMED just calls it.
* **Stable identity.** The duplicate key uses the closed signal candle, so an
  early candidate and its later confirmation can be linked by the same
  market, symbol, direction and candle.
* **Pure engines.** `analyze_symbol` / `analyze_forex_symbol` take no Telegram
  or database dependency, so an evaluator can share the indicator code.
* **Shared infrastructure.** `http_client` (retry, backoff, rate limiter,
  Binance failover), the request counter, redacted logging, thread offloading
  and throttled broadcast are reusable.
* **Timestamps.** `signal_candle_time`, event times and the `late_alert` flag
  exist, which are the seed of lead-time and slippage measurement.

## 5. Known gaps (deliberately not filled in this release)

1. **One event per type per signal.** `UNIQUE(signal_id, event_type)` is right
   for the current lifecycle but unsuitable for candidate history. Candidates
   need their **own table** (section 7); do not loosen this constraint.
2. **Signal is born at entry.** A tracked signal currently exists only once
   conditions are met. Pre-entry states must live in a separate candidate table
   and only create a tracked signal at ENTRY_CONFIRMED.
3. **Polling granularity.** See section 6.
4. **Planned entry zone** is currently a single price (the entry candle's
   close). A zone (price range plus validity time) must be defined by the new
   module, without changing existing strategy thresholds.
5. **No price-velocity or structure indicators** yet.
6. **No calibration data.** Section 8 produces it; until then no probability.

None of these requires changing existing behaviour, so none was changed.

## 6. Can the current intervals support it?

| Job | Interval | Verdict |
| --- | --- | --- |
| Crypto scan | 300 s | **Too slow** to find setups that form within minutes. A closed 1m candle appears every 60 s; scanning every 300 s can miss up to four of them |
| Crypto monitor | 60 s | Adequate for tracking existing signals. Marginal for a 2-minute warning: worst-case detection delay (up to 60 s) plus Telegram delivery eats half the window |
| Forex scan | 900 s | **Cannot** support it. Setups can appear and complete between two scans |
| Forex monitor | 900 s | **Cannot** support it |

Reasoning, not measurement: a warning needs detection delay + processing +
delivery < estimated time to entry − safety margin. With a 60 s poll the
detection delay alone is 0 to 60 s, so a *reliable* 2-minute warning needs a
cadence of about 15 to 30 s for the symbols that matter, or a streaming feed.
Measure the real delays (section 9) before settling parameters.

## 7. Proposed monitoring architecture

Principle: **spend the request budget only where it can change the outcome.**
Most symbols are far from any setup most of the time; only a few deserve fast
polling.

### Tiered watching (both markets)

| Tier | Which symbols | Cadence | Purpose |
| --- | --- | --- | --- |
| T0 Survey | All symbols | Existing scan cadence (crypto: tighten toward 60 s on closed-candle boundaries; forex: stay slow) | Cheap filter: trend, MTF agreement, distance in ATR |
| T1 Watch | Symbols passing the filter (EARLY_OPPORTUNITY) | 15 to 30 s (crypto), as quota allows (forex) | Track approach, volume and velocity |
| T2 Pre-entry | Symbols inside the approach distance | Fastest the budget allows | Decide PRE_ENTRY_ALERT vs. LATE vs. CANCELLED |

Promotion and demotion between tiers use hysteresis so symbols do not flap.

### Crypto: free options, in order of preference

1. **Binance public WebSocket streams** (kline and bookTicker), free, no key.
   One connection streams all five symbols, so the request budget stops being
   the constraint and detection delay drops to under a second. Needs a
   reconnect loop, heartbeat checks, a stale-data watchdog, and fallback to
   REST polling. A new runtime dependency (a WebSocket client) would be
   required: **needs your approval**, and cannot be tested here without network.
2. **REST polling of only the T1/T2 symbols** (no new dependency). Binance
   public limits are weight-based and generous for this load, but confirm the
   current numbers in Binance documentation; they were not checked here. Keep
   the existing failover host and limiter.

### Forex: the real constraint

Twelve Data's free plan is assumed to allow about 8 requests/minute and about
800 per day (the code default of 8/min reflects this; **confirm on your
plan page**). Current usage, from the code: one request per pair per scan, 5
pairs every 900 s, about 480 per day for scanning plus monitor requests for
open signals.

If 1 request ≈ 1 credit, 800/day leaves roughly 300 or fewer for early
tracking. Polling all five pairs every minute would need 7,200/day, **nine
times the free quota**, so it is impossible without paying. Therefore on the
free plan:

* Forex early alerts must be limited to the few pairs actually in T1/T2, polled
  against a per-day budget manager that refuses calls once the budget is spent.
* A 2-minute warning will often **not** be achievable for forex; the correct
  output in that case is LATE or "no early alert", reported as such.
* Options needing a decision from you (none implemented): a paid data plan
  (the brief says no paid services without approval), a different free source
  with intraday limits (unverified, not evaluated), or accepting forex as
  "confirmation only".

### Components (new modules, none exist yet)

| Module | Responsibility |
| --- | --- |
| `early_entry/evaluator.py` | Pure functions: features, state decision, expected-arrival window. No I/O |
| `early_entry/watchlist.py` | Tier promotion/demotion, per-symbol next-poll scheduling |
| `early_entry/budget.py` | Per-minute and per-day request budget per provider, built on `RateLimiter` and the request counter |
| `early_entry/store.py` | Candidate and alert tables through the migration runner |
| `early_entry/metrics.py` | Lead time, false alerts, misses, slippage, calibration |
| `main.py` hooks | One extra job per market plus an optional stream task; broadcast reuses `publish_new_signals` throttling |

The module must be switchable with an environment variable (default off) so
the bot behaves exactly as today when disabled.

### Proposed tables (migration v5+, additive only)

* `setup_candidates`: id, market, symbol, direction, signal_candle_time (link
  key), state, state_since, planned_entry_low, planned_entry_high,
  valid_until, feature snapshot (JSON), model_version, created_at.
* `setup_candidate_events`: candidate_id, state, event_time (bot clock),
  data_time (market clock), price, reason. Many rows per candidate, so
  history is kept.
* `early_alerts`: candidate_id, sent_at, estimated_lead_s, probability and
  interval (nullable until calibrated), message_id, delivery_latency_ms.
* `early_entry_outcomes`: candidate_id, outcome (CONFIRMED, CANCELLED, LATE,
  EXPIRED), entry_time, actual_lead_s, planned_entry_price, actual_entry_price,
  slippage (price and R), signal_id (nullable).

## 8. Measurement and calibration (required, not optional)

| Metric | Definition |
| --- | --- |
| Actual lead time | ENTRY_CONFIRMED time − PRE_ENTRY_ALERT delivery time, per alert. Report distribution (median, 10th percentile), not just a mean |
| Delivery latency | Telegram send completion − decision time |
| False alert rate | Pre-entry alerts followed by CANCELLED or expiry without entry ÷ pre-entry alerts |
| Missed opportunity rate | Entries confirmed that had no earlier pre-entry alert, split into LATE (could not warn) and never-detected (model miss) |
| Entry slippage | Actual entry vs. planned entry, in price and in R |
| Calibration | Predicted probability bucket vs. observed arrival frequency, with Wilson intervals (reuse `wilson_interval`) and `MIN_SAMPLE_SIZE`; no probability shown below that |
| Sample caveat | Alerts are not independent (clustered in volatile periods); say so in reports |

Success criteria must be set **before** collecting data, to avoid tuning the
module to look good. Run in shadow mode first: evaluate and log, send nothing,
then compare to what happened. Out-of-sample evaluation only, with realistic
costs, in line with the backtest rules.

## 9. Delivery plan

1. **Phase 0 (now):** this document plus extension-point tests. Done.
2. **Phase 1, shadow mode:** candidate tables, evaluator and metrics, no
   Telegram output. Measure real detection delay and data staleness per
   provider.
3. **Phase 2, crypto alerts** after your approval of the data approach (REST
   tiering, or WebSocket if you approve the dependency).
4. **Phase 3, forex** only as far as the measured quota budget allows.
5. **Phase 4, calibration:** enable probability display only once the sample
   size and calibration criteria are met.

## 10. Safety constraints that carry over

Paper trading only; no order or broker code; strategy thresholds unchanged
unless you approve; no paid APIs without approval; secrets stay redacted; no
claim of profitability or of a guaranteed arrival time; ADMIN_CHAT_IDS
restrictions unchanged; database changes only via backed-up, verified,
additive migrations tested on copies.
