# Historical audit

No production data was available while building this release, so affected
records could NOT be listed. Run the read-only tool on a COPY of the database:

    python audit_history.py signals_copy.db --out audit_report.md

The tool opens SQLite with `mode=ro`; nothing is rewritten or deleted.

Categories: A no fill evidence; B assumed-fill quick stop (<=3 min);
C events contradict status; D old R model (e.g. stop after TP1 stored as -1R);
E duplicate events; F flag/event mismatch.

For each record the report gives why it may be wrong, a proposed correction and
the effect on statistics (as stored / without A / without A+B). Corrections are
proposals only and need explicit approval.
Dashboard note: stored `realized_r` is trusted; legacy rows without it use the
thirds scale-out model. Crypto fees (0.1%/side) are an assumption; Forex
spread/slippage are not modelled.
