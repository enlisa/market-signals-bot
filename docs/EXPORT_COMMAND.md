# /export (administrator only)

Sends the historical signal data to the administrator in Telegram. Read-only:
nothing in the database is written, migrated or deleted. Paper trading data
only; no change to signals, scoring, SL/TP or trading behaviour.

## Who may use it

All of the following must hold, otherwise the bot answers "This command is
restricted to the administrator." and sends nothing:

* `ADMIN_CHAT_IDS` is set (unlike /scan, /export is never open when it is empty);
* the SENDER's own Telegram user id is in `ADMIN_CHAT_IDS` (a group id in that
  list does not authorise the group's members);
* the command is sent in a private chat with the bot.

It is not listed in /start or /status.

## Use

* `/export` : zip with `tracked_signals.csv`, `signal_events.csv` and
  `manifest.json`.
* `/export db` : the same, plus a consistent SQLite copy
  (`marketscope-backup-<UTC>.db.gz`).

Limits: one export at a time, 60 seconds between exports per admin, Telegram's
upload limit (45 MB used); larger files are refused with a message.

## What is in the files

* Every column that exists in the database, unchanged, in id order, including
  the legacy `event_price` (and `price` when present). NULL = empty cell.
* All tables are read inside one read transaction (consistent snapshot).
* `manifest.json`: UTC export time, rows, column list and SHA-256 per CSV,
  and event_price facts (column present, non-null count, rows where it differs
  from `price`). The archive is re-read and checked before sending.
* The SQLite copy is made with SQLite's online backup API, integrity-checked,
  and has the subscriber and user-activity tables EMPTIED IN THE COPY ONLY (they
  hold Telegram ids). The live database is untouched.

No token, environment variable, path or Telegram id is included in any file or
message. Errors shown to the admin are generic; details go to the server log
without ids or paths.

## Verify a download

    sha256sum marketscope-export-*.zip   # starts with the sha256 in the caption
    unzip -p marketscope-export-*.zip manifest.json
    gunzip marketscope-backup-*.db.gz && sqlite3 marketscope-backup-*.db "PRAGMA integrity_check"

The copy can be used directly with `shadow_validate.py --db`.
