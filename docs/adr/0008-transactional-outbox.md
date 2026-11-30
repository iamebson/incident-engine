# ADR 0008 — Transactional outbox for incident events

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** how domain events leave the transaction that produced them

## Context

Opening an incident and publishing that fact are two systems. You cannot commit
to both atomically:

- **Publish first, then commit.** The database write can fail, and subscribers
  have been told about an incident that never existed.
- **Commit first, then publish.** The publish can fail (process killed, broker
  unreachable), and the incident exists forever with nobody notified.

Both failures are silent, and both are the kind that only appear under load or
during a deploy — precisely when incidents matter most.

M3 has no message broker yet. That is not a reason to skip the problem: M4 will
add Redis for real-time fan-out, and the ordering hazard exists the moment the
first consumer appears.

## Decision

**Use a transactional outbox.**

- A domain transaction writes its state change *and* an `outbox` row together.
  They commit or roll back as one, so an event can never disagree with the change
  that caused it.
- A separate **relay** reads unpublished rows with `FOR UPDATE SKIP LOCKED`,
  dispatches them to consumers, and marks `published_at`. Running several relays
  is safe: each row is claimed by exactly one, and publishing is idempotent.
- Consumers are **idempotent** through `processed_events`, whose primary key
  makes the check-and-claim a single atomic insert. Delivery is at-least-once;
  the consumer makes it effectively-once.
- The first consumer appends to `stream_events`, a durable ordered log. That is
  what M4's SSE endpoint will read to implement `Last-Event-ID` replay, so the
  outbox is not a demonstration — it feeds the next milestone.

The relay runs at the end of every worker iteration, not only when work was
claimed, because the HTTP API also produces events (manual incidents, timeline
updates).

## Consequences

**Good**

- **No lost or phantom events.** The guarantee is structural, not a retry policy
  someone has to remember to configure.
- **The relay can crash at any point.** If it dies after dispatching but before
  marking published, the event is re-delivered and the consumer deduplicates.
  That exact scenario is tested by clearing `published_at` and re-running.
- **M4 changes nothing upstream.** Replacing the stream-log consumer with Redis
  pub/sub is a new consumer, not a rewrite of every producer.
- **`pending_count()` is a genuine health signal**: a growing backlog means the
  relay is not keeping up.

**Bad**

- **Every consumer must be idempotent**, and that is a real obligation rather
  than a formality. `processed_events` makes it cheap but cannot make it
  automatic.
- **Events are published after commit**, so there is a small window where a
  committed incident is not yet in the stream log. Acceptable: the log is for
  live notifications, and the database remains the source of truth on reconnect.
- **The outbox table grows** and needs pruning of old published rows. Deferred to
  the same maintenance task that rotates partitions (M8).
- **Ordering is guaranteed per relay pass, not globally.** Two relays could
  interleave events for different aggregates. Acceptable for status events, which
  carry their own timestamps; a strict global order would need a single reader.

## Alternatives considered

- **Publish directly inside the request, accepting the dual-write problem.**
  Rejected: it is the bug this ADR exists to prevent, and it fails silently.
- **`LISTEN/NOTIFY` instead of a table.** Rejected as the *durable* mechanism:
  notifications are lost if no one is listening, which is exactly the case during
  a deploy. A good latency optimisation on top of the outbox later, not a
  replacement.
- **Two-phase commit across the database and a broker.** Rejected: 2PC is
  operationally heavy, needs a participating broker, and trades a rare silent
  failure for a common availability problem.
- **Change data capture (Debezium et al.).** Rejected as disproportionate: it
  requires Kafka Connect and a replication slot to produce events that one table
  already describes.
- **Read the outbox only when a client asks.** Rejected: that couples event
  publication to client polling and silently stops when no one is watching.