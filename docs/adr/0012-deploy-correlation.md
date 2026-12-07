# ADR 0012 — Deploy correlation: deploys are records, failures are incidents

- **Status:** accepted
- **Date:** 2026-12-07
- **Decides:** how a deployment event is identified, authenticated, correlated with incidents, and what a failure does

## Context

Most outages are caused by a change. "Did someone just deploy?" is the first
question in most incidents, and answering it from a CI log is guesswork. M7 wires
deploys into the incident timeline so the answer is already on screen.

Three constraints:

1. **CI must not hold a powerful credential.** A workflow with an `admin` API key
   can read every monitor and declare incidents. A deploy webhook should be able
   to record a deploy, and nothing else.
2. **Workflows report twice.** A pipeline knows when a deploy starts and when it
   ends, and it usually knows both in separate steps. Recording two rows per deploy
   would make the history useless within a week.
3. **Failed pipelines are retried constantly.** Flaky tests, transient registry
   errors, a human pressing "re-run" — all produce repeated failures for the same
   deploy. Each of those must not open its own incident.

## Decision

**Identity is `(repo, sha, environment, run_id)`, and ingest is an upsert.** A
workflow posts `started`, then `succeeded` or `failed`; the second call updates the
first row. `run_id` is stored as an empty string when absent because a unique
constraint does not deduplicate NULLs. Status only moves forward: a retried
`started` step cannot overwrite a terminal outcome.

**Signed webhooks, with a replay window.** Two formats are accepted:

- `X-Incident-Timestamp` + `X-Incident-Signature: sha256=HMAC(secret, "<ts>.<body>")`,
  which this project documents and the example workflow computes with `openssl`.
- `X-Hub-Signature-256: sha256=HMAC(secret, body)`, GitHub's own format, so a
  workflow can pass a GitHub webhook secret through without translation.

The timestamp is inside the signed material and requests older than
`DEPLOY_SIGNATURE_TOLERANCE_SECONDS` (300) are refused: without that, a captured
request is valid forever. An `ingest`-scoped API key is also accepted, for callers
that already have one; a key without `ingest` gets a 403.

**A failed deploy opens an incident — at most one per `(service, environment)`.**
Incidents opened by a deploy have no monitor, so the database's partial unique
index ("one open incident per monitor") does not apply. The serializer is a
transaction-scoped advisory lock keyed on the service and environment: concurrent
failures queue, the first opens the incident, the rest attach a timeline note.
Retrying CI is normal; a duplicate incident is not. The incident is scheduled
through the normal escalation path, so a bad deploy pages on-call like any other
outage.

**Auto-opened incidents start internal.** `DEPLOY_INCIDENT_IS_PUBLIC` defaults to
false. Publishing "our deploy broke production" to customers is a human decision,
not something a CI pipeline should make at 2am.

**Correlation is explicit first, inferred second.** If the payload names a
`monitor_id`, that link is used. Otherwise a deploy is matched to an open incident
whose `created_by` is `deploy:{service}:{environment}` — exactly the incident a
previous failure of the same service opened. A deploy that succeeds while such an
incident is open gets a timeline note, so the recovery is visible next to the
failure.

**Deploy events never reach the public stream.** They carry repository names and
commit SHAs. They are written to the internal channel only (see
[ADR 0013](0013-public-and-internal-stream-channels.md)).

## Consequences

**Good**

- The incident page answers "what shipped?" without leaving the tool, and the
  failed deploy that opened it is a record with a run link, not a log line.
- A workflow needs one secret that can only record deploys, and the signature is
  useless to an attacker who captures it more than five minutes later.
- Re-running a failed pipeline does not fan out into duplicate incidents.
- The same code path pages on-call: deploy failures are not a second-class
  incident type.

**Bad**

- **A failure that is not a deploy's fault still opens an incident.** A pipeline
  that fails at the lint step records `failed` and pages someone. The honest fix is
  a distinct status (`failed_before_deploy`) or an explicit `opens_incident` flag
  in the payload; neither is built, and a real user would hit this immediately.
- **One incident per service, not per deploy.** If two different commits fail in
  quick succession, the second is a note on the first incident. That is the right
  default and the wrong answer when they are genuinely unrelated causes.
- **The advisory lock is per service and environment.** Two services failing at
  once are fine; a single very busy service's failures serialize, which is
  negligible at human timescales but is a real coupling.
- **Correlation is a heuristic.** `created_by` matching works because this code
  writes both sides of it; a manually-declared incident about "the api" is not
  correlated, because there is no service field on incidents to match on.
- **No deploy rollback tracking.** A revert is just another deploy; nothing records
  that it undid a specific failure.

## Alternatives considered

- **A GitHub webhook receiver for `deployment_status` events.** Fewer moving parts
  for GitHub users, but it only works for GitHub, requires the tool to be
  reachable from GitHub, and couples the schema to one provider's payload. The
  normalised endpoint plus a workflow is provider-agnostic and testable locally.
- **Insert-only deploy rows.** Simpler, and produces two rows per deploy plus a
  timeline that cannot answer "how long did the deploy take".
- **Opening an incident per failed deploy.** Correct-looking, and unusable: CI
  retries would bury the timeline in duplicates.
- **Publishing deploy incidents by default.** Tempting for transparency, and wrong:
  an internal deploy failure may have no customer impact, and announcing it is a
  communications decision with legal weight in some organisations.
- **Storing the secret per repository.** Necessary for multi-tenant use, and
  premature for a single-tenant tool with one shared secret.
- **Not linking deploys to incidents at all, just listing them by time.** Simple,
  and leaves the reader to do the correlation — which is the work this milestone
  exists to remove.