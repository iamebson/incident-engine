# ADR 0014 — Free-tier hardening: fail-open limits, honest liveness, and one process doing two jobs

- **Status:** accepted
- **Date:** 2026-12-08
- **Decides:** rate limiting, request caps, worker liveness, the dead-man's switch, and the deployment topology

## Context

M8 turns this repository into a running service on free tiers that never expire.
That constraint decides more than it looks like it does:

1. **The host has one process and no background workers.** Render's free plan runs
   web services and nothing else, so the probe loop has to live somewhere.
2. **Free instances sleep.** A web service with no traffic for 15 minutes spins
   down, and a sleeping status page is both unavailable and not probing anything.
3. **A monitor inside the monitored service cannot report that the service died.**
   The one failure mode this product exists to catch is the one it cannot see
   about itself.
4. **The free tiers are small and shared.** One runaway client can exhaust a
   month's Redis commands, or wake a database that then gets suspended.

## Decision

**Rate limiting is a fixed window, per caller, and fails open.** `INCR` + `EXPIRE`
in Redis (in-process by default), bucketed by the *presented API key hashed* or by
client address. Only `/api/` paths are counted; `/healthz`, the SSE stream, the
WebSocket, and static assets are exempt, because a status page that cannot open its
own live stream is a broken status page.

Fail open is the important half. If Redis is unreachable the limit is not applied
and the request proceeds, logged at warning level. The alternative — refusing
traffic — takes the status page down while it reports that everything is up, which
is a strictly worse failure. The limit exists to stop a runaway client, not to stop
an attacker; that is what authentication is for.

**`X-Forwarded-For` is trusted only when asked, and then the last hop is used.**
Off by default, because a client can prepend anything to that header. When enabled
behind a proxy, the *rightmost* value is taken: a caller controls what it sends but
not what the proxy appends.

**Oversized requests are rejected on `Content-Length`, before parsing** (413). An
oversized upload then costs one header read rather than a Pydantic pass over it.

**Workers heartbeat, and `/api/v1/ops/health` reports the age of the newest one.**
`/healthz` stays a cheap liveness probe for the platform. The deep check returns
**503 when no worker has heartbeated within `WORKER_STALE_AFTER_SECONDS`**, because
an API that answers "ok" while its worker has been dead for an hour is a status
page lying about the thing that decides the status. Any live worker is enough:
with two workers, one crashing is a capacity problem, not an outage.

**The dead-man's switch pings out.** The worker calls an external endpoint
(healthchecks.io) every minute; if the process dies, the pings stop and *that*
service alerts. The timestamp is recorded before the request, so a hanging
upstream cannot turn into a retry storm, and a failed ping is logged and swallowed
— the safety net must never be why the worker stops working.

**One process does both jobs on the free tier** (`EMBEDDED_WORKER=true`). It is a
concession, not a preference: the free plan has no background workers, so the
alternative is not running at all. On any paid plan, set it false and run a
separate worker.

**The uptime monitor is also the keep-alive.** Free instances sleep after 15 idle
minutes, and `/api/v1/ops/health` is the endpoint worth polling: one request every
five minutes keeps the instance awake *and* fails when the worker is dead. Two
problems, one mechanism.

## Consequences

**Good**

- The service degrades predictably: no Redis means no limits (documented), no
  worker means 503 (visible), no traffic means a cold start (mitigated by the
  keep-alive).
- The dead-man's switch covers the failure this product is built to detect and
  cannot self-report.
- Liveness is measured, not assumed: the heartbeat is an upsert per 30 seconds,
  and its absence is provable.
- Everything above is covered by tests that assert the negative — that a private
  incident produces no public event, that a stale heartbeat is not healthy, that a
  forged signature is refused.

**Bad**

- **Fail-open means a Redis outage removes the protection silently.** There is a
  warning log and nothing else; nothing alerts on it, so the limit's absence is
  discovered by the next runaway client.
- **A fixed window allows a 2× burst across a boundary.** Documented and tested
  rather than hidden, but it is a real imprecision.
- **`TRUST_PROXY_HEADERS` is a sharp edge in both positions.** Off behind a proxy,
  all visitors share one bucket. On without a proxy, callers can choose their
  bucket. Getting it wrong is a deployment mistake with no runtime warning.
- **The embedded worker shares an event loop with the API.** A slow probe body
  competes with request handling; `worker_concurrency` is the only brake.
- **Worker liveness is a database row.** If the database is down, health is
  degraded for two reasons at once and the endpoint cannot distinguish them.
- **The keep-alive and the dead-man's switch are two different providers on
  purpose**, which means two free accounts, two dashboards, and two things that can
  be misconfigured.

## Alternatives considered

- **Token bucket or sliding window.** More accurate, needs a sorted set per caller
  or a Lua script, and more state on the smallest free Redis. The boundary burst
  was judged cheaper than the complexity.
- **Fail closed.** Correct for a paid API, wrong for a status page: the failure
  mode is "the status page is down while claiming everything is fine".
- **Limit by IP only.** Misses the case the limit is most needed — one API key in
  a loop — and punishes everyone behind a NAT.
- **A `/healthz` that includes worker state.** A platform health check would then
  restart a healthy API because a worker is restarting. Two endpoints with two
  meanings is the honest split.
- **Inbound dead-man's switch** (something pings us and alerts on silence). That is
  exactly the external monitor in ADR 0004's topology; this ADR adds the outbound
  half, because an external monitor cannot tell whether our *worker* is alive.
- **Requiring a paid worker service.** Correct architecture, and it breaks the
  premise of the milestone. The embedded worker is a documented concession with a
  clear upgrade path.
- **Running the worker on a GitHub Actions schedule instead.** Free for public
  repositories, minimum 5-minute granularity, and scheduled workflows are
  routinely delayed under load — which for a prober means irregular sampling and
  misleading hysteresis.