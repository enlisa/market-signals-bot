# Entry lifecycle and expiry

## Lifecycle (paper trading only)

PENDING_ENTRY -> ACTIVE -> TP1 / TP2 / TP3 / STOP_LOSS / BREAK_EVEN (closed)
PENDING_ENTRY -> EXPIRED (entry not filled) or AMBIGUOUS (order unknowable)

* LONG activates when `high >= entry`; SHORT when `low <= entry` (stop-entry).
* A pending signal never produces TP/SL/close events and never counts as a loss.
* Stop level touched before entry -> EXPIRED, reason `stop_level_reached_before_entry`.
* Entry and stop in the same candle: entry-first only if the candle OPEN is at or
  beyond the entry level; otherwise the signal is closed as AMBIGUOUS. No tick
  order is ever invented.
* Pending/active state is stored in SQLite and recovered after a restart.
* `ENTRY_MODEL=IMMEDIATE` restores the previous behaviour (emergency switch).

## Expiry (PROVISIONAL values)

| Market | Validity | Data grace |
|--------|----------|-----------|
| Crypto | 15 min   | 10 min    |
| Forex  | 30 min   | 45 min    |

Env overrides: `ENTRY_VALIDITY_MINUTES_CRYPTO`, `ENTRY_VALIDITY_MINUTES_FOREX`.

Reasoning (no production data was available, so these are NOT empirically derived):
* Crypto scans every 5 min and monitors every 60 s; 15 min allows one confirming
  15m candle.
* Forex scans/monitors every 15 min on delayed data; 30 min = two cycles.
* Expiry does not differ by timeframe yet; calibrate from the dashboard's
  "minutes to fill" statistics once >= 30 fills exist.

Rules: the deadline is computed from the original publication time, stored in
`expires_at` with a reason, never reset by restart or notification. A candle is
eligible only if it closes by the deadline; late data after expiry is ignored.
An expired signal never becomes active and is shown separately, never as a loss.

## Entry models (MARKET vs LIMIT)

| entry_mode | Used for | Start status | Expiry |
|---|---|---|---|
| MARKET | Crypto: simulated Binance ask (LONG) / bid (SHORT) at publication, label "CRYPTO PAPER MARKET ENTRY" | ACTIVE, ENTRY event at publication | none: it is already a position |
| PAPER_REFERENCE | Forex: last closed 1m close | ACTIVE | none |
| LIMIT | An entry level that must be reached later | PENDING_ENTRY | yes (provisional minutes above) |

The bot's current scanners publish MARKET (Crypto) and PAPER_REFERENCE (Forex)
signals, so they behave as before. LIMIT is available to the tracker for
signals that genuinely wait. `ENTRY_MODEL=IMMEDIATE` makes LIMIT behave as immediate.
The dashboard reports each model separately ("Entry models (kept separate)").
