# ADR 0005 — Scheduler state lives on `monitor_state`; there is no job table

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** the shape of the work queue

## Context

M2 introduces a worker pool that claims due monitors, probes them, and schedules
the next run. That needs a queue, which conventionally means a `jobs` (or
`probe_jobs`) table: one row per unit of work, with a status, an attempt count,
and a locked-by column.

The alternative is to reuse `monitor_state`, which already holds `next_run_at`,
`lease_owner`, and `lease_expires_at` from M1, and add `lease_attempts` and
`last_error` to it.

The question is whether one monitor can ever need more than one queued job at a
time.

## Decision

**Keep the schedule on `monitor_state`.** One row per monitor is the entire
queue.

Concretely: `next_run_at` is the due time, the row *is* the job, and claiming is a
single `UPDATE ... FROM (SELECT ... FOR UPDATE SKIP LOCKED)` that both selects due
work and leases it atomically.

A separate job table is deferred until one monitor genuinely needs several
concurrent jobs — which happens only if the server itself probes from multiple
vantage points. Today, server-side probing is a single vantage, and the other
vantages are external (CI runners, edge workers) that post to the ingest API and
never touch this queue. So the condition that would justify a job table does not
yet hold.

## Consequences

**Good**

- **One source of truth for "when does this monitor run next".** With a job
  table and a state row, the two can disagree; reconciling them is the bug you
  write next quarter.
- **Impossible to have two pending jobs for one monitor**, structurally rather
  than by convention. There is no dedup logic to get wrong.
- Claiming is one statement: no join, no insert-then-select, no orphaned jobs if
  the insert succeeds and the lease fails.
- Less code, and the concurrency test that proves exclusivity is short enough to
  actually read.

**Bad**

- **A monitor cannot have two concurrent server-side probes.** Multi-vantage
  server-side probing would require a job table, and that is a real migration
  rather than a config change.
- **`monitor_state` carries two responsibilities** (current health *and*
  scheduling), so a very long-running claim transaction would block state reads.
  Mitigated by design: the claim commits immediately and probing happens outside
  the transaction, which is the reason the lease exists at all.
- **History of individual attempts is not retained.** Only the latest
  `last_error` and a counter survive. Attempt-level forensics would need the job
  table (or the dead-letter rows, which do keep their error).

## Alternatives considered

- **A separate `probe_jobs` table.** The conventional design, and the one a
  reviewer might expect. Rejected *for now* on the grounds above. The migration
  path is well defined: add the table, make `monitor_state.next_run_at` a
  materialised projection of the earliest pending job, and move `lease_attempts`
  onto the job row. Worth doing when multi-vantage server-side probing arrives.
- **Redis as the queue.** Rejected in ADR 0002 and still rejected: a second
  datastore, a second consistency boundary, and Upstash's free tier allows 500K
  commands/month, which a polling consumer exhausts in about six days.
- **An in-process `asyncio` priority queue fed by a periodic scan.** Rejected:
  state would be lost on restart, and two workers could not share the queue.
- **`pg_cron` or a database scheduler extension.** Rejected: pushes the logic
  into an extension that must be installed, and hides it from tests.