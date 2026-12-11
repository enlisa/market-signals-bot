# Shadow outcome simulator and comparison report

Research only. Nothing here reaches Telegram, the live tracker or any
historical row. It is not wired into `main.py`: it is run by hand or by a
separate job, on a copy of the data or in a test.

## Simulator (`shadow_simulator.py`)

`run_pending(provider, now)` replays closed 1m candles for every candidate in
`shadow_candidates` that has no row in `shadow_outcomes`.

* Evaluation starts strictly after the candidate's candle (entry time =
  candle open + 1 minute). Only candles fully closed at `now` and not later
  than the holding deadline are read.
* Same candle touches stop and target: the STOP wins and that candle's
  targets are not counted (same as `signal_tracker.update_signal`).
* Holding period: `config.MAX_HOLD_MINUTES`. R: `signal_tracker.scaled_r`.
* Outcomes: TP3, STOP_LOSS, BREAK_EVEN (TP1 then stop), PARTIAL_TP1 (TP1 then
  TIMEOUT), PARTIAL_TP2 (TP1+TP2 then stop or TIMEOUT), TIMEOUT,
  INSUFFICIENT_DATA (gap or data ends before the deadline; forex weekend
  gaps are tolerated), AMBIGUOUS (NaN, high < low, duplicate candle, invalid
  levels). Unknown outcomes carry no R.
* Gross R and `net_r_est = gross_r - cost_r` are separate. `cost_r` comes
  from the candidate's stored cost model and is an ESTIMATE.
* A finished outcome is stored once (`INSERT OR IGNORE`, UNIQUE candidate id)
  and never changes. Running candidates are re-simulated from scratch, so
  restarts and duplicate jobs are safe. One failing candidate never blocks
  the others.

`live_provider` reads the existing Binance/Twelve Data integrations. It can
only reach the last ~1000 (Binance) / 5000 (Twelve Data) minutes, so older
candidates become INSUFFICIENT_DATA instead of being guessed.

## Report (`shadow_report.py`)

`python shadow_report.py /path/to/COPY.db` (opened read-only).

* **A baseline**: candidates the public score accepted (`score_passed=1`).
* **B1**: the subset of A that also passes the research filters.
* **B2**: every simulated candidate passing the filters, whatever its score.
* Filters: regime TRENDING, structure aligned with the direction, entry not
  late, not a duplicate inside a correlated cluster. Defaults, uncalibrated.
* Each set is thinned with a position rule (one open candidate per symbol and
  the market cooldown), like the live tracker, so repeated scans of one setup
  are not counted as separate trades.
* Breakdowns: market, symbol, direction, score band (80-89, 90-100), regime,
  structure state and alignment, entry quality.
* No comparison below `MIN_SAMPLE_SIZE` (30) in both sets. At or above it the
  difference carries an approximate interval labelled DESCRIPTIVE_ONLY; it is
  not a significance test (sets overlap, trades are serially correlated).

## Cost model review (`cost_model.py`)

Units: price figures are quote per base for one round trip; R = price cost /
risk distance. Per-side rates (fee, slippage) are charged twice. A full
spread is charged once per round trip unless the entry price is already the
ask/bid, in which case `entry_includes_half_spread=True` charges half (no
double counting). Components `fee_r`, `spread_r`, `slippage_r` sum to
`cost_r`. Everything is ESTIMATE unless the caller passes a measured value.

The 2.87R in the earlier synthetic example is arithmetic: fees 0.1% per side
(0.2%) + estimated spread 0.01% + slippage 0.05% per side (0.1%) = 0.31% of
entry, against a stop only 0.108% of entry away (1.5 x ATR of a quiet
synthetic 1m series). 0.31 / 0.108 = 2.87. With an assumed taker fee, a stop
this tight cannot be paid for; the number says the cost assumption is large
relative to a 1m ATR stop, not that real trades cost 2.87R.

## Correlation (`exposure_filter.py`)

`aligned_correlation` uses log returns of closed candles on common
timestamps only, drops returns across gaps, ignores anything after `as_of`
and returns INSUFFICIENT_DATA / ZERO_VARIANCE explicitly. The live ledger
feeds it from an in-process cache (lost on restart, not shared between
processes), so it is NOT a portfolio-wide exposure control; it only
annotates shadow rows. The report can recompute correlation from historical
candles when given a provider.
