# Railway deployment procedure

**Do not deploy until the project has been reviewed and approved.** Nothing in
this package has been deployed, and the production database has not been
touched. Every test ran on temporary copies.

## What happens at startup

1. Logging is configured with secret redaction.
2. The database is inspected. If its schema is exactly one of the known layouts:
   a backup is taken with SQLite's backup API into `/app/data/backups/` and
   verified (integrity check, per-table row counts, SHA-256), then all pending
   migrations run in **one transaction** with a row-count check before commit.
3. If the schema differs in any way, the migration is **not applied**, the log
   shows `DATABASE MIGRATION STOPPED` with the differences, the database is
   unchanged, and the process exits with code 1.
4. Row counts are logged, then the bot starts polling.

Migrations only create missing tables and add missing columns and indexes.
Nothing is dropped, renamed, deleted or recreated.

## Before deploying (read-only checks)

1. **Variables.** In Railway confirm `DATABASE_PATH` is exactly
   `/app/data/signals.db` and the volume is mounted at `/app/data`.
   `TELEGRAM_BOT_TOKEN` and `TWELVE_DATA_API_KEY` stay as they are.
2. **Start command.** Read the current one in the service settings. The code's
   entry point is unchanged (`python main.py`). The repository has a
   `Procfile` (`worker: python main.py`) that applies only when the service
   settings define no start command; the settings take priority. There is no
   `railway.json`. Compare with what Railway shows.
3. **Schema report** from a Railway shell on the existing service (read-only):

   ```
   python db.py --check /app/data/signals.db
   ```

   Expected: `"problems": []` (and, for your database, a `notes` entry saying the legacy column `event_price` is preserved), `"pending": [1, 2, 3, 4, 5]`. If `problems` is not
   empty, **stop** and send the output for review. Do not deploy.
   (If the new code is not on the service yet, `sqlite3 /app/data/signals.db .schema`
   gives the same information.)
4. **Independent manual backup** on the volume, outside the code's own backup:

   ```
   python - <<'PY'
   import sqlite3, datetime
   stamp = datetime.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
   src = sqlite3.connect("/app/data/signals.db")
   dst = sqlite3.connect(f"/app/data/manual-before-deploy-{stamp}.db")
   src.backup(dst); dst.close(); src.close()
   print("written", stamp)
   PY
   ```

   Download a copy of it to your own computer as well.
5. **Optional cost evidence** (read-only), to decide about `MAX_COST_TO_RISK`
   later:

   ```
   sqlite3 -readonly /app/data/signals.db \
     "select market, count(*), avg(risk_distance/entry), avg(spread/risk_distance) \
      from tracked_signals where risk_distance > 0 group by market;"
   ```

## Deploy

1. Add the reviewed project to the repository Railway builds from (new branch,
   then merge once approved). `requirements.txt` gains `tzdata`.
2. Set `ADMIN_CHAT_IDS` (see `docs/ADMIN_CHAT_IDS.md`). Leave all other new
   variables unset to use the defaults.
3. Deploy.

## Verify after deploying

* Logs contain, in this order:
  `Backup verified: /app/data/backups/signals-pre-v5-...db`,
  `Database migrated to v5 (applied [1, 2, 3, 4, 5]); rows {...}`,
  `Database ... ready (schema v5). Row counts: {...}`,
  `Administrator commands restricted to ...`.
* The three row counts equal the counts from the pre-deploy check
  (`counts_before` equals `counts_after`).
* `/status`, `/performance` answer. `/scan` from a non-admin account is refused.
* Search the logs for your token: it must not appear. Telegram requests no
  longer log at INFO, and any residue is redacted.
* Signals that were stuck ACTIVE because of the `price` error are replayed from
  their last saved candle. Expect a burst of alerts marked
  `Delayed alert`, and possibly `TIMEOUT` for signals older than 12 hours.
* Watch the first scans: `Twelve Data requests today (UTC): n` lines show quota
  use.

## If startup stops on a schema difference

Do not force it. The database is unchanged. Send the logged differences for
review, then redeploy the previous version (see `docs/ROLLBACK.md`) while the
migration is adjusted.

## Behaviour changes to expect (not strategy changes)

* The trend validation fix means both engines can generate signals again as
  designed. Real signal frequency has not been measured and cannot be predicted
  from synthetic data. The one-open-signal rule and 30-minute cooldown bound it.
* Crypto requests 1000 candles per timeframe (was 250) so EMA 200 settles.
* A stop after TP1 or TP2 is reported with its realized R, not as a full loss.
* New alert wording: TP3 and stop messages say the position is closed.
