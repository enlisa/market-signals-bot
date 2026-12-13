# M15_ONLY_V1: Telegram delivery, the two-minute rule and the request budget

STATUS: implemented and tested with fakes. No Telegram request, no live API
request and no migration of an existing database was made.

## 1. Two separate states

A signal has its own state in `tracked_signals` (PENDING_ENTRY, ACTIVE,
CLOSED, EXPIRED). Its notification has a different state in `m15_outbox`
(migration v7), and each recipient has one in `m15_outbox_deliveries`.

One transaction writes the signal, the outbox row (QUEUED) and the decision
(`m15_decisions`: PUBLISHED, reason `published_queued`). If any of the three
fails, none is stored. **PUBLISHED means "registered and queued", not
"delivered".**

| Outbox | Meaning |
|---|---|
| QUEUED | registered, nothing sent yet (what a crash before sending leaves) |
| SENDING | claimed by a process (deliveries created, one atomic claim) |
| SENT | at least one recipient accepted it |
| UNKNOWN | nobody confirmed, at least one outcome unknown (timeout / crash) |
| CANCELLED | nobody got it and nobody may have it; the signal is ended |

| Delivery | Meaning |
|---|---|
| PENDING | never started |
| SENDING | stored BEFORE the Telegram call (a crash leaves this) |
| SENT / BLOCKED / FAILED | accepted / user blocked the bot / definitely rejected |
| LATE | skipped at send time: the time rules no longer held |
| UNKNOWN | timeout, network error or crash: may or may not have arrived |

## 2. What is and is not guaranteed

* **Not exactly-once.** The Telegram Bot API has no idempotency key. After a
  timeout or a crash during the call, whether the message arrived cannot be
  known. Such a recipient is stored as UNKNOWN and is **never retried**: a
  possible missed message is preferred over a possible duplicate
  (at-most-once for ambiguous cases). Only outcomes where Telegram did not
  send (flood control, rejected markup) are retried.
* A recipient already SENT, UNKNOWN, FAILED, BLOCKED or LATE is never sent
  again, in the same or another process (two concurrent deliveries send each
  chat once; the recipient list is fixed at the first claim).
* Crash before sending: the row stays QUEUED, visible in the database. A
  later process (`m15_outbox` job, every 30 s, and at start) sends it only
  while the time rules below still hold; otherwise it cancels the signal.
* Crash during/after a call: the delivery is SENDING, turned into UNKNOWN by
  recovery after 15 s (so a live process is not overruled) and not resent.
  Recipients that were never started may still be sent, time permitting.
* A signal is withdrawn (EXPIRED, reason `notification_cancelled:<why>`, no
  fill, no loss) only when no recipient has received or may have received
  it. If it is already ACTIVE the cancellation is recorded in the outbox
  only (`signal_already_active`) and a warning is logged.
* Side effects of a cancellation: the tracker counts it as an EXPIRED signal
  (a 30-minute cooldown follows). Statistics that must exclude unnotified
  signals should join `m15_outbox` (state CANCELLED).

## 3. The two-minute rule (what it means now)

The message no longer says that 2 minutes "were left at publication". Rules,
checked **when the bot sends, for every recipient** (and again before every
retry):

1. at least `M15_MIN_REACTION_MINUTES` (default 2) must remain before the
   entry deadline (candle close + `M15_ENTRY_VALIDITY_MINUTES`), and
2. the send must happen before the activation cutoff
   (`floor(registration + 2 min)`), the earliest moment a 1m candle may fill
   the entry, so the notification cannot arrive after a fill was possible.

If not, that recipient is skipped (LATE); if nobody was reached the signal is
cancelled and nothing is sent.

Limit of the guarantee: the time is measured when the bot hands the message
to Telegram. Telegram delivery latency, a phone in standby and the person's
own reaction are outside the code. The message says so: "Telegram delivery
delay is not included ... no reaction time is guaranteed". The rule checked
at registration (`reaction_ok`) still exists and is the first filter.

## 4. Message content from configuration

SL multiple, TP multiples, risk/reward, minimum time and the validity come
from `config` (or from the signal): `ATR_MULTIPLIER`, `TP_MULTIPLES`,
`M15_MIN_REACTION_MINUTES`. No strategy number is a literal in
`notifications_15m.py` (a test scans the source and tests change the config
and check the text).

## 5. `MAX_COST_TO_RISK`

The optional cost filter exists only on the LEGACY registration path
(`main.register_new_signal_sync`, Crypto). It is **not** applied to M15
signals. Default: off (`MAX_COST_TO_RISK` unset), so there is no difference
by default. If an operator sets it while `STRATEGY_MODE=M15_ONLY`, the bot
logs a startup warning and still does not apply it. `cost_to_risk` is
computed and stored for Crypto M15 signals (spread + two fees over risk) so a
later decision can use it. Applying it would change which signals are
published; that is a strategy decision and was not made.

## 6. Twelve Data request budget (no live request was made)

Counts come from code and tests, not from the provider. The quota is NOT
confirmed (800 requests/day was an assumption in earlier notes), and the
credit cost per request and any per-minute limit are unconfirmed too.

| Item | Requests | Where it is bounded |
|---|---|---|
| scan (per pair, per new 15m candle, session Mon-Fri 07-20 Zurich) | 1 each, about 260/day for 5 pairs | `signal_engine_15m`; retries per candle <= 3 (`m15_decisions.attempts`, total 4 with the first) |
| current price for a qualified signal (`publish_15m.forex_last_price`) | exactly 1 (`1min`, 5 candles) | only after the decision is owned, `can_register` passed, `ENTRY_MODEL` is PENDING and >= 2 min remain; **not counted in the retry budget** |
| monitor, PENDING signal | up to 15 (60 s ticks x 15 min) | `forex_monitor_interval` |
| monitor, ACTIVE signal | up to 144 (300 s ticks x 720 min `MAX_HOLD`) | `forex_signal_due` |
| one signal over its whole life | up to about 160 | sum of the three rows above |

Worst case: with 5 pairs each holding a full-length position the same day,
5 x 160 = 800 plus the scan (about 260) exceeds 800. Under the assumed quota
roughly three full-length positions per day fit next to the scan. The
cooldown (30 min) and one-open-signal rule limit new signals per pair. Crypto
uses Binance public data (no Twelve Data requests).

Tests: `tests/test_m15_outbox.py` (one price request per qualified signal; no
price request when the signal is refused first; one request of five 1m
candles; `MAX_COST_TO_RISK` not applied; startup warning) and
`tests/test_m15_persistence.py` (retry budget, monitor cadence).
