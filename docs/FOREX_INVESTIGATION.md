# Forex performance investigation (code review; no filters changed)

Findings: entry is the last closed 1m close; spread and slippage are not
modelled; the stop (1.5x 1m ATR) can be smaller than real spreads; data is
delayed/stale and the monitor runs every 15 min; no volume score; prices are
paper reference prices.

Recommendations (need evidence and approval): record bid/ask at publication,
model spread in R, require entry confirmation on a higher timeframe, widen the
stop floor relative to spread, and compare Forex vs Crypto on the dashboard
before changing any filter.
