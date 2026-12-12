# Hourly signal limit and minimum Quality Score

Configuration (all optional, validated, defaults shown):
`MAX_SIGNALS_PER_HOUR=4`, `MIN_SIGNAL_QUALITY_SCORE=80`, `SIGNAL_RATE_WINDOW_MINUTES=60`.

* **Quality filter:** only signals whose existing Quality Score is >= 80 are published
  (exactly 80 passes; missing score is rejected). The threshold is never lowered to fill the quota.
* **Selection:** per scan, eligible signals are ranked by the existing score (highest first),
  deduplicated per symbol+direction, and candidates that duplicate the exposure of an already
  selected or open signal are skipped (Forex: same net currency exposure, e.g. EUR/USD LONG and
  GBP/USD LONG are both short USD; Crypto: same base asset and direction). Fewer than four, or none, is fine.
* **Rolling window:** a signal counts for exactly `SIGNAL_RATE_WINDOW_MINUTES` after it was published
  (it leaves the window when `now - published_at >= 60 min`). No calendar-hour reset.
* **Global quota:** one counter for Crypto and Forex combined (max 4 in total).
* **Persistence / concurrency:** `signal_publication_log` (additive table, created lazily with
  `CREATE TABLE IF NOT EXISTS`, no schema migration). A slot is reserved inside a `BEGIN IMMEDIATE`
  transaction before any quote request, so concurrent scanners/threads/processes cannot exceed the limit.
  Signals already in `tracked_signals` from before this feature are counted from their `created_at`.
* **Counted when published:** RESERVED -> PUBLISHED only after Telegram delivery. If a registration is
  rejected the slot is released. If delivery fails for every subscriber (one retry), the slot is released and
  the signal stays registered, so it is never re-published (its key blocks duplicates). A reservation left by a
  crash stops counting after 10 minutes.
* Unchanged: entry models, SL/TP, RSI/volume/ATR, Quality Score formula, tracking, performance, notification formats.

Known limitation: each scan ranks its own batch. Crypto and Forex scans run at different times, so
the quota is first-come across scans; the best signal of a later scan can be blocked by an earlier lower-scored one.
