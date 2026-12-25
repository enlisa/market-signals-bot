# V1-E1 PREVIEW switch (MarketScope Test, PAPER ONLY)

Status: prepared locally. NOT committed, NOT pushed, NOT migrated on any live
database, NOT deployed. Each of those needs a separate approval.

## 1. What a "V1-E1 PREVIEW" signal is, and what an authentic V2 signal needs

**Source today.** The signal comes from the V1 generator (`M15_ONLY_V1`). V2,
as validated so far, has no generator of its own. The only pre-registered
candidate (C1) is the E1 cost filter (fee-only cost/risk <= 0.25) applied to
V1 signals. E2 (regime) and E5 (entry model) were not supported by the
development data, so they are not part of the preview.

Therefore a preview message is "a V1 signal that passed the pre-registered
filter E1" and is named V1-E1 PREVIEW. It is never described as a V2 signal:

- the message says so on its second line ("Source: V1 signal (M15_ONLY_V1) +
  pre-registered filter E1 (cost/risk <= 0.25). Not a V2 signal.");
- every decision row stores `source = V1:M15_ONLY_V1+E1<=0.25`.

**Architecture for authentic V2 signals (proposal, not implemented).**

1. Own generator and identity: a `strategy_v2` module with its own strategy id
   (for example `M15_V2_C1`), pre-registered rules and a version hash. It
   reads closed candles only, never the V1 signal.
2. Own storage: tables `v2_signals` and `v2_events`, never `tracked_signals`.
   The V1 forward sample (sealed test, 21 Dec to 4 Feb) must stay uncontaminated.
3. Own tracker: the `replica_1m` semantics already validated against V1
   (72 of 73 same outcome class), with V2 costs.
4. Own exports and registry entries (hash chained), with a separate window.
   A new forward period starts on the day the generator is deployed.
5. Publishing only through `telegram_v2.gate` with `validation_status` taken
   from the registered result of a run on V2's own forward data. PASS is
   required before anything but a labelled PREVIEW is sent.
6. Decision needed first: whether V2 is still "V1 + cost filter" (then the
   honest name is "V1-E1") or a real new strategy (then C2/C3 need a new
   pre-registration before any look at test data).

## 2. Behaviour with `PUBLISH_MODE=V1E1_PREVIEW`

- V1 still generates, registers, tracks and exports its paper signals as before.
- V1 sends nothing to Telegram: guards in `broadcast`, `deliver_m15_signal`,
  the outbox job and the signal publication path.
- A V1 signal is previewed only if the V2 gate passes (BTC/ETH/SOL, E1,
  geometry, validity <= 15 min, age <= 120 s, daily cap 4, kill switch off,
  fits one message, validation status not FAIL).
- Follow-ups (fill, stop, TP) go only to chats that really received the
  signal, per chat (never broadcast):
  - preview signals: chats whose preview delivery is confirmed `SENT`;
  - V1 signals that were delivered BEFORE the switch (option A): chats whose
    original V1 delivery (`m15_outbox_deliveries`) is `SENT`. Their message
    says "Follow-up of a V1 signal that was sent before the switch to V1-E1
    PREVIEW. Not a V1-E1 preview signal." This is a read-only lookup.
  - `UNKNOWN`, `FAILED`, `BLOCKED`, `PENDING`, `SENDING` get nothing, and
    new V1 signals (state `SUPPRESSED`, no `SENT` delivery) get nothing.
- Kill switch: `V2_PREVIEW_STAND_DOWN=true` or `/v1e1preview off|on|status`
  (admin only, registered only in this mode). An unreadable state means silent.
- Default `PUBLISH_MODE=V1` changes nothing. A typo falls back to V1.

## 3. V1 outbox states when the mode is switched on

| State | What the code does | Sent after switch-on |
|---|---|---|
| QUEUED | job sets it to SUPPRESSED (only that row, the signal is not touched) | no |
| SENDING with PENDING deliveries | untouched, `recover()` is not called, nobody delivers | no |
| SENDING with stale SENDING delivery | untouched, never resent | no |
| UNKNOWN | untouched (history) | no |
| SENT | untouched (history) | no |
| SUPPRESSED | never QUEUED again, so not recovered even after a rollback to V1 | no |

Tested with all five states present and the job run repeatedly: zero Telegram
calls, deliveries unchanged. Rollback to V1 does not resend suppressed signals.

## 4. Forward sample and weekly exports

Two tests run the same signal flow in `V1` and `V1E1_PREVIEW`:

- `tracked_signals`, `signal_events`, `m15_decisions` are identical row by row
  (only `id` and wall-clock bookkeeping columns `decided_at`/`updated_at` of
  `m15_decisions` are excluded);
- the weekly export ZIP has the same file list and byte-identical CSV files.
  The export only reads `tracked_signals` and `signal_events`, so the v8 tables
  are not in it.

## 5. Migration v8, backup, isolation

Migration v8 adds three tables (`v2_preview`, `v2_preview_deliveries`,
`v2_preview_control`) and one index. It reads, changes and copies nothing that
exists. Checked on a realistic copy (103 signals and 220 events from the
week0 baseline, loaded into a v7 database created by the deployed code
`ddbc9de`):

- applied `[8]`, row counts equal before and after, a second run applies nothing;
- verified backup `signals-pre-v8-...db` made first, integrity ok, its data
  identical to the pre-migration data;
- `PRAGMA integrity_check` ok, `foreign_key_check` empty, existing tables identical;
- the migration runs at the first start of the Test process against its own
  `DATABASE_PATH` (the Test volume). It cannot reach Production, whose volume
  and `DATABASE_PATH` are separate.

Limit: the live Test database was not available here. The check used a copy
built from the real export, not the live file. The backup written on the Test
volume at start-up is the real safeguard.

## 6. Impact

- Files touched: `config.py`, `db.py`, `main.py`, `outbox_15m.py`,
  `research_v2/telegram_v2.py` (`Policy.preview`), new `preview_v2.py`,
  new `tests/test_v2_preview.py`, six existing test files whose pinned facts
  changed (migration version 8, env variable names, command list, the v7
  migration test now isolates v7).
- The Test branch (from `ddbc9de`, which has no `research_v2` package) also
  carries `research_v2/__init__.py`, `research_v2/telegram_v2.py` (standard
  library only: `Policy`, `gate`, `publish_gated`, `validate`) and its test
  file `tests/test_research_v2_telegram.py`. No other research module, no
  candle data and no registry file goes to Test.
- Not touched: strategy, entry rules, indicators, cost model, signal engine,
  tracker, pre-registration criteria, collector, candle data, final-run code.
- Production runs `main` of the same repository from another Railway project.
  It is affected only if this change is merged into `main`; even then
  `PUBLISH_MODE` defaults to `V1`. Test runs the branch
  `feature/marketscope-15m-outbox` at `ddbc9de`, so deploying needs a Test-only
  branch (proposal: `feature/marketscope-v2-preview` from `ddbc9de`).
- Telegram: the real `python-telegram-bot` library is not installed here and
  there is no network, so every Telegram test uses the repository's stub and
  fake bots. They prove the logic and the calls the code makes, NOT delivery.
  Real delivery can be checked only after deploy.

## 7. Rollback

1. Fast (seconds, no code change): set `PUBLISH_MODE=V1` on the Test service
   (or `/v1e1preview off` to silence V2 only). V1 resumes for new signals.
   Suppressed signals are not resent.
2. Code: redeploy the previous Test commit `ddbc9de`. Verified: the old code
   runs on a v8 database (`migration_status` version 8, no pending, no
   problems, `ensure_ready` ok, tracker and export work). The v8 tables stay
   unused.
3. Data: the verified pre-v8 backup remains in the Test volume backups folder.
   Restoring it is a last resort, since it would drop signals made after
   the migration.

## 8. Deploy plan (NOT authorised yet, each step needs its own approval)

1. Local commit of the files in section 6 only (no research files).
2. New branch `feature/marketscope-v1e1-preview` created from `ddbc9de`
   with that commit applied on top. `main` and the research branch are not
   touched. Push of that branch only.
3. Before any change on Railway: read-only checks of the Test service (source
   `ddbc9de`, no staged changes, 5 variables) and of Production (unchanged).
4. Set on the Test service only: `PUBLISH_MODE=V1E1_PREVIEW` (optional:
   `V1E1_PREVIEW_MAX_PER_DAY`, default 4). `ADMIN_CHAT_IDS` is already set.
5. Switch the Test service source to the new branch. The deploy is confirmed
   by the user in the Railway dashboard.
6. First start: migration v8 runs once with a verified backup in the Test
   volume. Check the log line "Database migrated to v8 (applied [8])" and the
   backup line.
7. Post-deploy checks (read-only): `/v1e1preview status` shows mode
   V1E1_PREVIEW; no V1-format message is sent; the first qualifying signal
   arrives labelled V1-E1 PREVIEW; `m15_outbox` rows show SUPPRESSED;
   `tracked_signals` keeps growing; the next weekly export is unchanged in format.
8. The first real Telegram delivery is the first real test of delivery. The
   automated tests use fakes.

Rollback: section 7. Order of preference: `PUBLISH_MODE=V1` (or
`/v1e1preview off`), then the previous source (`ddbc9de`), then the backup.

## 9. Remaining risks

- Telegram delivery is untested against the real API (stub only).
- The live Test DB was not available: the migration was verified on a copy
  built from the real export, not on the live file.
- Only V1 signals that pass E1 are sent. Few messages are expected (a cap of 4
  per day and the E1 filter). The 8 variants and 50 closed development
  trades behind E1 are weak evidence: the preview is a shadow, not a result.
- Signals blocked by the preview gate, or sent only in a later period, are
  never shown to subscribers although V1 still tracks them (subscribers see a
  subset of the forward sample). This is intended and recorded in the `v2_preview` table (table names keep the v2_ prefix of migration v8; renaming them would need a new migration).
- Rollback to `ddbc9de` leaves three empty or small unused tables in the DB.
- A restart during the send of a preview message can leave a delivery
  `SENDING`/`UNKNOWN`; it is not resent (at-most-once), so a message may be
  missed, never duplicated.
- The follow-up of a signal is sent only to chats with a confirmed `SENT`; a
  chat whose delivery is `UNKNOWN` receives no follow-up.
