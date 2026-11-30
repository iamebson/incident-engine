# ADR 0002 — PostgreSQL is the queue, and the natural key is the idempotency mechanism

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** ingestion concurrency model, scheduler queue mechanism

## Context

Two independent problems, with one shared answer.

**Problem 1: duplicate probe results.** Probes run from CI cron jobs, Cloudflare
Workers, and a server-side scheduler. All three deliver over HTTP, which means:
retries on timeout, at-least-once delivery from the CI runner, and human re-runs
of a failed workflow. The same probe can arrive two or three times. A monitoring
product that counts a duplicated failure twice will declare an outage one check
early — an alerting correctness bug, not a cosmetic one.

**Problem 2: concurrent workers must not double-claim work.** The scheduler (M2)
will run N workers. Two workers must not probe the same monitor simultaneously,
and a crashed worker's in-flight work must be reclaimed rather than lost.

The obvious answer to the second problem is Celery plus Redis. That brings a
second datastore to operate, a serialization format to version, and a delivery
semantic that still requires idempotent handlers — while the durable state lives
in PostgreSQL anyway.

## Decision

**Use PostgreSQL for both**, via three mechanisms, and add Redis only later and
only for pub/sub fan-out (ADR to come in M4).

1. **The natural key is the deduplication key.**
   `UNIQUE (monitor_id, vantage, checked_at)` defines what a distinct sample *is*.
   Ingest is then `INSERT ... ON CONFLICT DO NOTHING RETURNING`, which both
   suppresses duplicates and reports exactly which rows were new — so the
   monitor's counters are folded once and only once.

2. **`Idempotency-Key` is an optimisation, not the correctness mechanism.** It
   replays the original HTTP response to a retrying client. If the ledger row is
   lost in a race, correctness is unaffected because the natural key already
   prevents duplicate rows. This is why no two-phase claim is needed: both racing
   transactions converge on the same row set.

3. **Work is leased, not held.** `monitor_state` carries `lease_owner` and
   `lease_expires_at`; workers claim due rows with
   `SELECT ... FOR UPDATE SKIP LOCKED`, and an expired lease is reclaimable. A
   `kill -9` costs at most one lease duration of latency, and no state is lost.

## Consequences

**Good**

- One datastore to run, back up, and reason about. No dual-write problem between
  Redis and PostgreSQL.
- Idempotency is enforced by the database, not by application timing.
- `SKIP LOCKED` gives lock-free claiming; correctness does not depend on any
  worker's uptime.
- Testable with a real PostgreSQL and no extra infrastructure.

**Bad**

- Ingest throughput is bounded by one primary's write capacity. Fine at this
  scale; would need partitioning across primaries (Citus, or per-tenant shards)
  well before it became the bottleneck.
- Long-running work must not be done inside the claiming transaction, or the row
  lock is held for the probe duration. The lease exists precisely to avoid this:
  claim briefly, work outside the transaction.
- Upstash's free tier allows 500K Redis commands/month, which a polling consumer
  would exhaust in about six days. This decision keeps Redis off the critical
  path, so that quota is not a constraint.

## Alternatives considered

- **Celery + Redis Streams.** The conventional choice, and the one most tutorials
  show. Rejected: adds a datastore to operate for functionality PostgreSQL
  already provides, and consumers still need idempotency (ADR-002's natural key)
  — so it buys throughput this project does not need, at the cost of a second
  consistency boundary.
- **Kafka.** Rejected as disproportionate: operational weight far beyond a
  throughput requirement measured in checks-per-minute.
- **Dedup in application memory (an LRU of seen keys).** Rejected: incorrect
  across restarts and across worker processes, and silently so.
- **`ON CONFLICT DO UPDATE` to make ingest idempotent by overwriting.** Rejected:
  a probe result is an immutable fact. Overwriting would let a late-arriving
  sample rewrite history and would break the append-only time series.