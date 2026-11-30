# ADR 0007 — Multi-vantage quorum, with per-vantage evaluation state

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** how several vantage points combine into one monitor status

## Context

Probing from a single location cannot distinguish "the target is down" from "I
cannot reach the target". A network partition, a broken DNS resolver, or a fat
egress route on the prober's side all look identical to a real outage. The plan
has always assumed multiple vantage points for this reason — CI runners and edge
workers are free, independent networks — but M1 and M2 folded every sample into a
single counter sequence.

That folding is wrong once there is more than one vantage. Three vantages failing
at the same instant is **one** observation of an outage, not three consecutive
failures. Folded together, a monitor configured to require three consecutive
failures would open an incident on the first real outage — the monitoring system
manufacturing the incident it reports.

## Decision

**Evaluate per vantage, then aggregate by quorum.**

- `monitor_vantage_state` holds one row per (monitor, vantage) with its own
  consecutive-failure and consecutive-success streaks. A sample folds only into
  its own vantage's streak.
- `detection.aggregate_status` combines those opinions. A monitor is DOWN when at
  least `quorum_required` vantages report DOWN, UP when at least that many report
  UP, DEGRADED when the vote is contested, and UNKNOWN only when no vantage has
  produced a usable signal.
- `monitors.quorum_required` defaults to **1**, which reduces the aggregate
  exactly to the single vantage's status. This is why the entire M1 and M2 test
  suite passes unchanged after the refactor — the new mechanism is opt-in.
- Incidents are edge-triggered on the *aggregate* transition, never on individual
  samples or individual vantage changes.
- When the aggregate cannot be computed (fewer vantages have reported than the
  quorum demands) the monitor's status is left **unchanged**. Absence of evidence
  is not evidence of health; clearing an incident because a second reporter went
  quiet would be the worst possible failure mode.

## Consequences

**Good**

- A single vantage's network problem cannot open an incident when the quorum is 2.
  That is the entire point, and it is tested directly.
- Streaks keep their natural meaning: "this vantage saw N failures in a row".
- Opt-in and backward compatible, so the change could be verified against the
  existing suite rather than replacing it.
- `monitor_state` remains the aggregate view for the public status page and the
  scheduler, so nothing else had to change.

**Bad**

- **A dead vantage's stale opinion can persist.** There is no freshness check on
  `monitor_vantage_state`: a vantage that stopped reporting keeps its last status
  forever. With quorum 2 and one vantage permanently gone, the monitor can no
  longer reach a verdict at all. Deferred deliberately — the fix is a per-vantage
  TTL, and it belongs with M4/M8 when stale data becomes visible in the UI.
- **One extra row per vantage per monitor**, and one extra read per evaluation.
  Negligible at this scale, and the alternative (folding all vantages together)
  is simply incorrect.
- **`monitor_state`'s counters are now a projection**, mirrored from the vantage
  that decided the aggregate. They are informative, not authoritative, which is a
  subtlety a future reader could trip over. Documented in the model and in
  `_deciding_vantage`.

## Alternatives considered

- **Fold all samples into one counter, as before.** Rejected: multiplies streaks
  by the number of vantages and opens incidents early.
- **Require unanimous agreement (quorum = number of vantages).** Rejected as the
  only mode: it is the strictest option but it means any single flaky vantage
  suppresses every real incident. Configurable per monitor instead, so an
  operator can choose.
- **Majority vote (quorum = ceil(n/2)).** A good default for large n, but with
  three vantages it equals 2 anyway. Left to the operator as an explicit number.
- **Treat a contested vote as UNKNOWN.** Rejected after a test forced the
  question: showing "unknown" for a service half the vantages cannot reach
  understates a real problem. DEGRADED is the honest answer, and UNKNOWN is
  reserved for having no signal at all.
- **Evaluate only on a timer, decoupled from ingestion.** Architecturally
  attractive, and the natural next step if evaluation ever becomes expensive.
  Rejected for now: it would add a second scheduling concern for no measurable
  benefit at this scale, and the row lock already serialises evaluations.