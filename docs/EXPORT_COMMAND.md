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
* Before anything is sent, the row count of EVERY table in the copy is compared
  with the source (counted in the same read transaction as the copy, so live
  writes cannot cause a false alarm). `subscribers` and `user_activity` must be
  empty in the copy, every other table must match exactly. On any mismatch
  nothing is sent (not even the CSV zip) and the admin sees "Export failed".

## WARNING: the SQLite copy is NOT a restore backup

The exported SQLite database **excludes the contents of `subscribers` and
`user_activity`** (both are emptied in the copy). It is meant for analysis
(`shadow_validate.py`, audits), **not** for restoring production. Restoring it
would delete every subscriber, so nobody would receive signals, and would reset
the user statistics shown by `/users`. For disaster recovery use the verified
full backup of `python db.py --backup` or the Railway volume backup instead.
The bot repeats this warning in the usage text and in the caption of the file.

## Audit log

Every export writes lines to the server log (never to Telegram):

    EXPORT_AUDIT ts=<UTC ISO> event=start   outcome=started   kind=csv|csv+sqlite
    EXPORT_AUDIT ts=<UTC ISO> event=success outcome=delivered kind=... signals=N events=N counts_verified=True|False
    EXPORT_AUDIT ts=<UTC ISO> event=failure outcome=refused   kind=... reason="<fixed message>"
    EXPORT_AUDIT ts=<UTC ISO> event=failure outcome=error     kind=... error_type=<ExceptionClass>
    EXPORT_AUDIT ts=<UTC ISO> event=failure outcome=partial   kind=csv+sqlite delivered=csv_zip delivery_unconfirmed=sqlite_copy error_type=<ExceptionClass>
    EXPORT_AUDIT ts=<UTC ISO> event=failure outcome=cancelled kind=... delivered=... delivery_unconfirmed=...

## Partial delivery

If the CSV zip reached Telegram but the second file (`/export db`) failed, the
admin gets an "Export PARTIAL" message that names the delivered file and says
that the SQLite copy **may not have been delivered** (an upload that raised,
for example on a timeout, can still have arrived; check the chat before
retrying). The audit line is `outcome=partial` with `delivered=csv_zip` (confirmed:
the upload call returned) and `delivery_unconfirmed=sqlite_copy`. A partial
delivery is never logged as `success` or `delivered`.

Never logged: Telegram ids, tokens, environment values, file paths, exception
messages or tracebacks for unexpected errors (only the class name). Requests
from non-admins, usage errors, cool-down and "already running" replies are not
export attempts and are not audit-logged.

No token, environment variable, path or Telegram id is included in any file or
message. Errors shown to the admin are generic; details go to the server log
without ids or paths.

## Verify a download

    sha256sum marketscope-export-*.zip   # starts with the sha256 in the caption
    unzip -p marketscope-export-*.zip manifest.json
    gunzip marketscope-backup-*.db.gz && sqlite3 marketscope-backup-*.db "PRAGMA integrity_check"

The copy can be used directly with `shadow_validate.py --db`.

## Robustness details

* **Replies never raise.** Status replies go through a wrapper that logs only
  the exception class if Telegram rejects them; the audit line is written
  first, so the outcome is recorded either way.
* **Edited messages.** The handler answers through the update's effective
  message; an update with no message at all is ignored (no cooldown is used,
  nothing is exported).
* **Row counts.** Besides the rows read for the CSV, the manifest records
  `source_row_count`, an independent `COUNT(*)` taken in the same read
  transaction. A difference refuses the export and verification re-checks it.
* **Uploads.** Each upload has explicit read/write/connect/pool timeouts
  (120 s) and a hard 150 s limit. A stalled upload ends as a reported failure
  (or PARTIAL if the first file already arrived). How Telegram itself behaves
  on a real timeout has not been tested against the real service.
* **Cancellation.** If the bot stops mid-export, the build thread is allowed to
  finish before the temporary folder is removed, the event is audited as
  `outcome=cancelled`, and the busy flag is released. Temporary-folder cleanup
  errors cannot turn a delivered export into a failure.

