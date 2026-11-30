# ADR 0010 — Escalation is data, not timers; claim before you send

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** how escalation policies advance, how alerts are deduplicated, and where the network call happens relative to the transaction

## Context

M3 gave incidents a lifecycle and an outbox, but nothing left the system: an
incident opened and nobody was told. M5 adds the part that makes this a paging
tool rather than a dashboard — notification channels and multi-step escalation.

Three decisions carry all the risk:

1. **How does "page the secondary in 10 minutes" survive a restart?** The window
   in which you most need escalation to work is the window in which the process
   holding the schedule is most likely to be restarted.
2. **How do you avoid paging twice?** Evaluation runs on every sample, and a
   retry, a duplicate webhook, or a second worker can all re-reach the same code.
3. **When do you release the row lock?** Sending inside a transaction holds locks
   for the duration of the channel's network timeout.

## Decision

**Escalation steps are rows with a `due_at`, not timers.** When an incident opens,
the policy's steps are materialised into `alert_deliveries`:

```
due_at = now() + step.delay_seconds
```

A worker then claims whatever is due, exactly as it claims monitors. Nothing
lives in memory, so a restart mid-escalation resumes the schedule instead of
forgetting it. Escalation state is also *inspectable*: "did the secondary get
paged?" is a query, not a log hunt.

**`dedup_key` is unique, and the insert is `ON CONFLICT DO NOTHING`.** The key is
`{incident_id}:{step_index}:{channel_id}` — the stable identity of "this step of
this incident on this channel". Evaluating the same monitor five times cannot
produce five pages, because four of the inserts do nothing. Idempotency is a
database constraint rather than a discipline the caller has to maintain.

**Claim in a short transaction, commit, then send.** The dispatcher sets
`status='sending'`, increments `attempts`, and pushes `due_at` forward by the
claim window — then commits, and only then does network I/O. A crash mid-send
leaves a row whose claim expires and becomes claimable again, rather than one
stuck in `sending` forever. This is the same reasoning as the probe lease
([ADR 0002](0002-postgres-as-queue-and-idempotency.md)); the mistake it avoids is
identical, and it is worth avoiding twice.

**Retry classification is per-error, not per-attempt.** A 4xx means we sent
something the provider rejected — retrying burns the delivery's attempts on a
permanent failure. `ChannelError.retryable` returns `False` for 4xx (except 408
and 429, which are genuinely transient), and the delivery is dead-lettered
immediately with the reason preserved.

**Recovery cancels what has not fired.** When an incident resolves,
`cancel_for_incident` marks pending and in-flight deliveries `cancelled`. Without
it, an incident that clears in two minutes still pages the secondary on-call ten
minutes later. That difference — escalation policy versus nuisance — is the whole
feature.

**Email goes over an HTTP API, never SMTP.** Render's free tier blocks outbound
ports 25/465/587. An SMTP implementation would work perfectly on a laptop and fail
silently in the deployment it was built for. Since the zero-cost target is the
point ([ADR 0004](0004-free-tier-first-aws-lab-second.md)), the transport is
chosen to be one that exists there.

## Consequences

**Good**

- Escalation survives restarts, deploys, and crashes, because it is data.
- Duplicate pages are prevented by a unique index, not by hoping the caller is
  careful.
- No row locks are held across network I/O; a slow provider cannot stall the
  dispatcher's other work.
- Webhook payloads are HMAC-signed over `timestamp.body`, so a captured request
  cannot be replayed later — a receiver that rejects stale timestamps makes the
  signature time-bound.
- The dispatch loop reports `claimed/sent/retrying/dead/skipped`, which is enough
  to see a failing channel from metrics rather than from a user complaint.

**Bad**

- **The claim window is a guess.** Too short and a slow-but-alive send is
  re-claimed and delivered twice; too long and a genuinely crashed send delays
  the retry. 60 seconds against a 10-second channel timeout is a wide margin, but
  it is a margin, not a guarantee.
- **At-least-once, not exactly-once.** The claim/commit boundary cannot be made
  atomic with an HTTP request to a third party. A crash between a successful send
  and `_mark_sent` produces a duplicate page. `dedup_key` stops *scheduling*
  duplicates, not *delivery* duplicates; the receiver has to be tolerant, which is
  why webhook payloads carry the incident id and step index.
- **Channel config is unvalidated JSON.** A malformed Slack URL is discovered at
  dispatch time, not at write time, so the first page to a broken channel fails.
  Adapters raise `ChannelError` with a specific message, which helps, but the
  feedback arrives too late.
- **No rate limiting per channel.** A pathological incident could fan out to one
  channel faster than it accepts, and the retries would compete with each other.
  Deferred; the batch size bounds a single pass.
- **`policy_for` silently falls back to the default policy.** A monitor whose own
  policy was deactivated starts using the default one rather than paging nobody.
  That is the safer failure, but it is a failure with no signal attached.

## Alternatives considered

- **In-memory `asyncio.sleep` timers per incident.** Simplest to write, and loses
  every pending escalation on restart — precisely when the system is unhealthy.
  Rejected outright.
- **A dedicated `scheduled_alerts` table with cron-style polling.** Equivalent
  machinery, one more table, and no reuse of the claim pattern the worker already
  implements. The `due_at` column *is* the schedule.
- **Send inside the claim transaction.** Rejected: holds locks across network I/O,
  and makes a slow provider able to block the whole dispatcher.
- **Celery / an external task queue.** Correct at scale, and a second piece of
  infrastructure to run, deploy, and explain for a system whose whole premise is
  "free tier, few moving parts". Postgres already provides the queueing primitive
  this needs.
- **SMTP for email.** Rejected above: blocked by the target platform, and would
  have tested a code path that cannot run where it ships.
- **Deduplicating in application code.** Rejected: correct only until the second
  worker, the retry, or the duplicate webhook. A unique index is correct under all
  three.