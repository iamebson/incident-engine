# ADR 0003 — Partition `check_results` by month, with a DEFAULT safety net

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** time-series storage layout and retention strategy

## Context

`check_results` is append-only and grows without bound: one row per monitor, per
vantage point, per interval. A modest deployment — 20 monitors, 3 vantages, a
60-second interval — writes about 2.6 million rows a month, and never stops.

Unpartitioned, that table has three problems that all arrive at once:

1. **Retention is expensive.** Deleting rows older than N months is a mass
   `DELETE` that leaves dead tuples, bloats indexes, and triggers an autovacuum
   spike that competes with ingest.
2. **Index size degrades reads.** Time-window queries must traverse an index that
   covers the entire history, not just the window.
3. **`VACUUM` has more to do** on every pass, forever.

## Decision

**Declaratively partition `check_results` by month on `checked_at`**
(`PARTITION BY RANGE`), with one partition per calendar month.

Maintenance creates the rolling window (previous month through three months
ahead) with `CREATE TABLE ... PARTITION OF`; retention becomes
`DETACH PARTITION` followed by a drop, which is a metadata operation rather than
a row-by-row delete.

**Keep a `DEFAULT` partition as a safety net.** The migration creates only the
parent plus `DEFAULT`; the rolling window is created at runtime by
`ensure_partitions`, which keeps the migration deterministic regardless of the
date it is first applied. Rows that land in `DEFAULT` (because maintenance was
late) are relocated into their proper partition by a detach → create → move →
reattach sequence, under a transaction-scoped advisory lock and one
`ACCESS EXCLUSIVE` lock on the parent.

## Consequences

**Good**

- Retention is O(1) metadata instead of an unbounded `DELETE`.
- Each partition has its own indexes, so time-window queries touch a small index.
- New partitions inherit indexes and constraints from the parent automatically.
- **Ingestion can never fail because partition maintenance was late** — the
  `DEFAULT` partition absorbs the write. Availability over tidiness.

**Bad**

- Every unique constraint must include the partition key, so the primary key is
  `(id, checked_at)` rather than `id` alone. Callers must not assume `id` is
  globally unique on its own.
- `DEFAULT` is not free: while rows sit in it, `CREATE TABLE ... PARTITION OF`
  must scan it to prove no overlap. The maintenance job therefore runs *ahead* of
  the current month so `DEFAULT` stays empty in steady state.
- Relocating rows out of `DEFAULT` takes an `ACCESS EXCLUSIVE` lock on the parent,
  briefly blocking ingest. Acceptable because it only happens after maintenance
  has already failed to run for a month.
- Cross-partition queries without a `checked_at` predicate scan every partition.
  All read paths in this codebase are time-bounded by design.

## Alternatives considered

- **No partitioning, delete old rows on a schedule.** Rejected for the bloat and
  vacuum cost described above.
- **`pg_partman` extension.** Rejected as a dependency: it solves this well, but
  the free-tier managed Postgres (Neon) and a stock local Postgres both need it
  installed, and the maintenance logic here is ~60 lines that are fully unit
  tested. Also, an extension is one more thing a reviewer must trust.
- **`TIMESCALEDB`.** Rejected: excellent for this workload, but it is an
  extension not available on the chosen free tier, and it would move the
  interesting partitioning logic out of the repository.
- **No `DEFAULT` partition.** Considered, and it is the purist choice. Rejected
  because the failure mode is that *all* ingestion stops the moment maintenance
  lags — for a monitoring product, silently accepting a slightly untidy
  partition layout is strictly better than dropping the data it exists to keep.