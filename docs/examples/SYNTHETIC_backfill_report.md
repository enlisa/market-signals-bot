# MarketScope historical shadow validation

## Input and safety
- database `signals.db` opened `immutable`, integrity `ok`, migrations run: False
- SHA-256 before `716b97ab10981604...` after `716b97ab10981604...`, unchanged: **True**
- event_price column present: True, non-null values: 2

## Simulator vs stored outcomes
- signals 8, closed and comparable 8, replayed 4, compared 4, outcome matches 3
- not compared (no candles or gap): 4
- issues by code: {'ENTRY_PRICE': 4, 'EVENT_MISSING': 6, 'EVENT_PRICE': 1, 'EXIT_PRICE': 1, 'GROSS_R': 2, 'LEGACY_RESULT_NAME': 1, 'LEVEL_GEOMETRY': 1, 'NO_CANDLES': 4, 'OUTCOME': 1, 'R_INTERNAL': 1}
- stored outcomes were NOT adjusted; every difference is listed in `discrepancies.csv`

## CRYPTO (reported alone)

coverage: candidates 221, priced 221, insufficient data 0, ambiguous 0, missing rate 0.0%

| set | n | gross R | net R est | PF gross | max DD (R) | status |
|---|---|---|---|---|---|---|
| A_baseline | 76 | 0.9561 | -2.2738 | 3.076 | 5.0 | DESCRIPTIVE ONLY |
| B1_baseline_and_filters | 45 | 0.6741 | -2.501 | 2.379 | 6.0 | DESCRIPTIVE ONLY |
| B2_filters_any_score | 45 | 0.6741 | -2.5086 | 2.379 | 6.0 | DESCRIPTIVE ONLY |

- B1_vs_A: DESCRIPTIVE_ONLY - approximate; sets overlap, trades are serially correlated; not a significance test and not evidence of an edge
- B2_vs_A: DESCRIPTIVE_ONLY - approximate; sets overlap, trades are serially correlated; not a significance test and not evidence of an edge

## Limitations and disclosures
- SELECTION BIAS: only candidates that passed the entry gate exist; baseline A is selected by the public score; B1/B2 are selected again by filters that were chosen with knowledge of this kind of data and are not calibrated or tested out of sample.
- MISSING DATA: candidates without a complete candle record are counted as INSUFFICIENT_DATA and carry no R; the rate is shown per market. Results describe only the candidates that could be replayed.
- NOT INDEPENDENT: signals on correlated symbols and consecutive scans of one setup are not independent observations. The position rule removes overlaps per symbol only; cross-symbol correlation remains.
- COSTS are ESTIMATES (fees, slippage and, unless stored, spread). Net R is an estimate and is never mixed with gross R.
- No statistical significance is claimed anywhere in this report.
