# NEXUS ops: open items

Recorded at the approval of Task A (commit 6ba6e7c). Each item needs its own brief.

## (a) A failed deploy leaves the checkout on the new commit

`nexus-ops deploy` fast-forwards `/home/nexus/nexus` first, then runs migrations and preflight.
If either fails, it stops before any restart, as designed. But the checkout stays on the new
commit while `nexus.service` keeps running the old code. If the service then crashes and
systemd restarts it, it starts on code whose migrations may not have run.

Wanted: on any failure after the fast-forward, reset the checkout to the commit it was on
before the deploy (as nexus, `git reset --hard <previous>`). Then report the reset in the
`DEPLOY FAILED <step>` output.

## (b) Model spend needs a durable ledger

The doctrine's budget guard (`ai/doctrine.py`, locked) keeps today's spend in memory only, so
a restart resets it to zero. The evening report therefore shows model spend as GREY. The only
persisted figure is `ops_heartbeats.budget_today_usd`, which counts the learning-loop prose
calls only.

Wanted: a durable ledger of every model call's cost (plan A4), built with the ticket composer
in session D. Then the report's spend line can turn GREEN or RED.

## (c) Next.js upgrade notice

During the Task A build of the Observatory web app, the first `next build` stopped with a
Next.js security and upgrade notice that recommended running `next upgrade`. It was not run
(out of scope).

Wanted: review the advisories for the pinned Next.js version, upgrade if needed, rebuild
`observatory/static/`, and keep the vitest and lint checks green.

## (d) The test suite still adds rows to kernel_events and stage_events

Each full test run on nexus_dev adds about 160 `kernel_events` rows and about 61
`stage_events` rows. These rows are not dated 2099, so `ops/maintenance/archive_test_residue.py`
does not catch them. The 2099 `validator_log` rows are fixed (F-38: the count stays at 1,152
across a full run).

The Task A investigation found a reliable rule to identify them:

- On production, every row older than the first Frankfurt BOOT (2026-09-20) is an iMac copy.
- After that date, these signatures mark a test row:
  - `kernel_events`: a `client_order_id` like `test-%` or `NEXUS-T21-%`, a burst of at least
    10 rows within 60 s, or a macOS temp path.
  - `stage_events`: a stage that is not PAPER, `DEMOTION_WRITTEN`, a burst within 60 s, or a
    BOOT with a reason.

Wanted:
- tests that write these tables clean up their own rows (or use a marked id);
- an archive rule for the residue already on production, built on the rule above. Move
  nothing until the architect approves it.
