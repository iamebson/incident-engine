# ADR 0006 — Probe failures are data; only execution failures are retried

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** what "retry with backoff" means in a monitoring system

## Context

The natural reading of "the worker retries failed probes with exponential backoff,
up to N attempts, then dead-letters" is wrong for this product, and expensively
so.

Consider a target that returns `503`. There are two things it could mean:

1. The target is unhealthy. That is exactly the fact the product exists to
   record, and the user wants to know about it.
2. Our worker failed to do its job.

If a failing probe is retried, the retries *also fail*, and each failure is a
sample. Three retries turn one outage sample into four. The
`consecutive_failures_to_open` counter — which exists to absorb transient blips —
is consumed instantly, and an incident opens on the first genuine failure instead
of the third. The monitoring system would be manufacturing the outages it reports.

## Decision

**Split the two cases explicitly, at the boundary of the prober.**

- **A probe that completes is recorded, never retried.** This includes HTTP
  responses that are not the expected status, connection refusals, DNS failures,
  and timeouts. `probe_monitor` catches `httpx.TimeoutException`,
  `httpx.ConnectError`, and every other `httpx.HTTPError`, and converts them into
  a `ProbeOutcome`. A completed attempt resets `lease_attempts` to zero.

- **An exception escaping the prober is an execution failure**, and is the only
  thing retried. It increments `lease_attempts`, schedules a jittered retry, and
  after `probe_max_attempts` writes a dead letter and parks the monitor for an
  hour.

The dead-letter table therefore contains only signals about *our* side: bugs,
broken configuration, database failures. Every row is actionable by an operator.

## Consequences

**Good**

- The consecutive-failure counter means what it says: one bad probe is one sample.
- Retrying is reserved for the condition where retrying can actually help.
- "How many dead letters are there?" is a meaningful health metric for the
  monitoring system itself, rather than a mix of our bugs and our customers'
  outages.
- The rule is testable from both sides, and both tests exist:
  `test_worker_does_not_retry_a_probe_that_completed` and
  `test_worker_retries_when_our_own_code_breaks`.

**Bad**

- **A transient network fault on our side is recorded as a target failure.** If
  our egress blips, the target is recorded as down. This is the strongest
  argument *for* the multi-vantage quorum planned in M3: with 2-of-3 agreement,
  one vantage's network problem cannot open an incident. Until then, the
  `consecutive_failures_to_open` threshold absorbs single-sample noise.
- **Requiring `probe_max_attempts` execution failures before dead-lettering means
  a deterministic bug wastes a few cycles** before parking. Acceptable: the
  backoff makes those cycles cheap, and parking too eagerly would hide a
  transient database hiccup as a dead letter.
- **The dead-letter table is not a general-purpose error log.** Deliberate.

## Alternatives considered

- **Retry failing probes N times, record the last result.** Rejected: corrupts
  the failure counter, as described above, and makes incident timing depend on
  retry policy rather than on the target's actual behaviour.
- **Retry failing probes and record *all* attempts.** Rejected: multiplies
  time-series rows by the retry count, and weights a flapping target by how
  expensive our retry policy happens to be.
- **Never retry anything; treat every exception as a dead letter immediately.**
  Rejected: one transient database blip would park a healthy monitor for an hour.
- **Retry only connection errors, on the theory that they may be our fault.**
  Rejected as a heuristic that cannot be validated locally — and it is the
  quorum (M3) that solves this properly, not retry semantics.