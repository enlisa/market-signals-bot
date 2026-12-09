# Rollback plan

Two independent things can be rolled back: the code and the database. Do the
code first. The database only if its content is damaged.

## 1. Roll back the code (usual case)

Railway: Deployments, pick the last good deployment, Redeploy. Or revert the
merge in git and let Railway redeploy.

The migration is additive, so the previous code runs against the migrated
database. The old code only ignores the new columns and indexes. Caveats of
running the old version: the `price` error is gone (the column now exists), but
the old trend-validation bug returns, so the engines will not generate signals.

To keep the new code but stop it from touching the schema again, set
`DB_AUTO_MIGRATE=false`. It then refuses to start while migrations are pending.

## 2. Restore the database from the backup (only if data is damaged)

Backups are in `/app/data/backups/` and are never overwritten or deleted by the
code. Each has a `.json` file with its SHA-256 and row counts. Your manual
backup is `/app/data/manual-before-deploy-*.db`.

1. Stop the service (scale to zero or remove the start command temporarily).
2. Verify the backup:

   ```
   python - <<'PY'
   import hashlib, json, sqlite3, glob
   path = sorted(glob.glob("/app/data/backups/signals-pre-v5-*.db"))[-1]
   meta = json.load(open(path + ".json"))
   print(path)
   print("sha256 matches:", hashlib.sha256(open(path, "rb").read()).hexdigest() == meta["sha256"])
   con = sqlite3.connect(path)
   print("integrity:", con.execute("PRAGMA integrity_check").fetchone()[0])
   print("counts:", meta["counts"])
   PY
   ```

3. Move the current files aside. Nothing is deleted:

   ```
   cd /app/data
   mv signals.db signals.db.after-migration
   [ -f signals.db-wal ] && mv signals.db-wal signals.db-wal.after-migration
   [ -f signals.db-shm ] && mv signals.db-shm signals.db-shm.after-migration
   cp backups/signals-pre-v5-<timestamp>.db signals.db
   ```

4. Start the previous code version, confirm `/performance` counts match the
   backup's counts.

Anything recorded between the migration and the restore (new signals, new
subscribers) is only in `signals.db.after-migration`. Keep it. It can be read
or merged manually.

## 3. Roll back only the admin restriction

Remove or edit `ADMIN_CHAT_IDS` and redeploy. The commands become open to all
subscribers again.

## 4. Roll back only a behaviour setting

All optional variables can be removed to return to defaults. `COOLDOWN_MINUTES_*=0`
disables the cooldown, `MAX_HOLD_MINUTES_*=0` disables timeouts, and an empty
`MAX_COST_TO_RISK` leaves the cost filter off.
