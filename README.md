# Incident Engine

A self-hosted status page and incident command tool: it ingests live health-check
results from multiple network vantage points, evaluates them through a
hysteresis-based state machine, and streams status changes to subscribers in real
time.

Think *lightweight Statuspage + PagerDuty*, built to exercise the parts of backend
engineering that CRUD apps never touch: event-driven ingestion, idempotency,
concurrency control, background workers, real-time fan-out, and cloud deployment
with infrastructure as code.

> **Status: Milestones 0–8 of 11 complete.** Ingestion, storage, monitor CRUD, the
> public status endpoint, the scheduler/prober pool, incidents with a timeline,
> multi-vantage quorum, the transactional outbox, real-time streaming (SSE with
> resume, WebSocket), alerting with multi-step escalation, the frontend, deploy
> correlation, and the zero-cost deployment hardening (rate limiting, worker
> liveness, dead-man's switch, restore drill) are built and tested. The AWS/Terraform
> deployment is planned — see [PLAN.md](PLAN.md) for the full architecture and
> milestone breakdown, and [DEPLOY.md](DEPLOY.md) for the free-tier runbook.

---

## Why this exists

Most portfolio projects are form-driven CRUD. This one is deliberately built
around the hard parts:

| Problem | What this repo does about it |
| --- | --- |
| Webhooks and probes deliver the same result twice | Idempotency keys plus a natural-key unique index, with `ON CONFLICT DO NOTHING` |
| Two workers see "third consecutive failure" simultaneously | Database-enforced partial unique index decides the winner; only it notifies |
| A monitor that flaps wakes you up every 30 seconds | Hysteresis (N failures to open, M successes to close) in a pure, exhaustively tested state machine |
| Probing from the same host as the monitor can't tell "they're down" from "I'm down" | Multi-vantage ingestion with per-vantage time series, ready for quorum evaluation |
| Time-series tables become unqueryable and unprunable | Declarative monthly partitioning; pruning is `DETACH PARTITION`, not `DELETE` |
| Naive timestamps silently corrupt a time series | Timezone-aware datetimes are enforced at the schema boundary |

---

## Architecture

```mermaid
flowchart LR
  subgraph vantage["Vantage points (free, independent networks)"]
    GHA["GitHub Actions cron"]
    CF["Cloudflare Worker cron"]
    SRV["Server-side scheduler (M2)"]
  end

  subgraph api["API (FastAPI, async)"]
    ING["POST /api/v1/checks<br/>batched + idempotent"]
    MON["Monitors CRUD<br/>+ time series"]
    PUB["GET /api/v1/public/status"]
  end

  subgraph detect["Detection (M3)"]
    ST["State machine<br/>hysteresis"]
    INC["Incidents + timeline"]
    OUT["Transactional outbox"]
  end

  RT["Real-time fan-out<br/>SSE + WebSocket (M4)"]
  NOTIF["Alerting + escalation (M5)"]

  PG[("PostgreSQL<br/>partitioned time series")]
  REDIS[("Redis<br/>backplane (M4)")]

  GHA --> ING
  CF --> ING
  SRV --> ING
  ING --> PG
  MON --> PG
  PUB --> PG
  PG --> ST
  ST --> INC
  INC --> OUT
  OUT --> REDIS
  REDIS --> RT
  REDIS --> NOTIF
```

The full design — including the zero-cost deployment topology, the free-tier
quotas that shaped it, and the AWS mapping — is in [PLAN.md](PLAN.md).

### Design decisions

Arguments for and against the choices that matter are recorded as ADRs in
[`docs/adr/`](docs/adr/):

- [ADR 0001](docs/adr/0001-record-architecture-decisions.md) — record architecture decisions
- [ADR 0002](docs/adr/0002-postgres-as-queue-and-idempotency.md) — PostgreSQL as the queue and the source of idempotency
- [ADR 0003](docs/adr/0003-partitioned-check-results.md) — partition `check_results` monthly, with a DEFAULT safety net
- [ADR 0004](docs/adr/0004-free-tier-first-aws-lab-second.md) — free-tier hosting first, AWS as a time-boxed lab
- [ADR 0005](docs/adr/0005-scheduler-state-on-monitor-state.md) — the scheduler queue lives on `monitor_state`; no separate job table
- [ADR 0006](docs/adr/0006-probe-failures-are-data.md) — a failed probe is data; only *execution* failures are retried
- [ADR 0007](docs/adr/0007-multi-vantage-quorum.md) — per-vantage evaluation, aggregated by quorum
- [ADR 0008](docs/adr/0008-transactional-outbox.md) — the transactional outbox for incident events
- [ADR 0009](docs/adr/0009-sse-websocket-and-backplane.md) — SSE for the public page, WebSocket for the war room, and the fan-out backplane
- [ADR 0010](docs/adr/0010-escalation-as-data.md) — escalation is data, not timers; claim before you send
- [ADR 0011](docs/adr/0011-frontend-vite-and-serving.md) — Vite + React, hash routing, and serving the bundle from FastAPI
- [ADR 0012](docs/adr/0012-deploy-correlation.md) — deploy correlation: deploys are records, failures are incidents
- [ADR 0013](docs/adr/0013-public-and-internal-stream-channels.md) — two stream channels, because one channel was a privacy leak
- [ADR 0014](docs/adr/0014-free-tier-hardening.md) — fail-open rate limits, honest liveness, and one process doing two jobs

---

## Quick start

### Option A — Docker Compose (recommended)

```bash
cp .env.example .env
make install          # creates .venv and installs the package + dev extras
make up               # postgres + redis
make migrate          # apply migrations
make partitions       # create the rolling monthly partition window
make key name=local   # prints an API key once — save it
make dev              # http://127.0.0.1:8000/docs
```

### Option B — no Docker

The test suite and the CLI work without Docker by using `embedded-postgres`,
which ships real PostgreSQL binaries as a wheel.

```powershell
# Windows / PowerShell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev,pg]"
.\.venv\Scripts\python -m alembic upgrade head
.\.venv\Scripts\python -m incident_engine.cli ensure-partitions
.\.venv\Scripts\python -m incident_engine.cli create-key --name local
.\.venv\Scripts\python -m uvicorn incident_engine.main:app --reload
```

The `pg` extra is what makes this work without Docker: it ships real PostgreSQL
binaries. CI installs only `.[dev]` and gets PostgreSQL from a service container
instead, so a missing wheel can never break the lint job.

> **Windows note.** `.\scripts\dev.ps1` is the equivalent of the Makefile on
> machines without `make`. If it fails with *"running scripts is disabled on this
> system"*, the execution policy is `Restricted`. Either bypass it for one command:
> `powershell -ExecutionPolicy Bypass -File .\scripts\dev.ps1 help`, or allow
> locally-authored scripts once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

Requires a reachable PostgreSQL for the running app; `DATABASE_URL` in `.env`
points at it. (For a throwaway server, see `tests/conftest.py`, which starts one
programmatically.)

### Option C — a populated demo, in one command

An empty status page demonstrates nothing, so there is a seeded demo: embedded
PostgreSQL, 90 days of uptime history (including a real outage, two bad days, and
a deliberate monitoring gap), a live incident with a timeline, resolved history,
and one private monitor that must stay off the public page.

```bash
python scripts/demo_server.py     # or: make demo
```

It prints the URLs and a demo API key, then serves the API and the built page on
`http://127.0.0.1:8000`. Needs the `pg` extra and `web/dist` (`make web-build`).
Nothing is written outside a temp directory.

---

## Using the API

Mint a key and export it:

```bash
export IE_KEY="ie_..."    # from `make key`
```

**Create a monitor**

```bash
curl -sX POST http://127.0.0.1:8000/api/v1/monitors \
  -H "X-API-Key: $IE_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"Public API","url":"https://example.com/health","interval_seconds":60}'
```

**Submit a batch of probe results** (this is what a vantage point does)

```bash
curl -sX POST http://127.0.0.1:8000/api/v1/checks \
  -H "X-API-Key: $IE_KEY" -H 'Content-Type: application/json' \
  -H "Idempotency-Key: gha-run-4812-attempt-1" \
  -d '{"checks":[{
        "monitor_id":"<uuid>",
        "vantage":"gha-runner",
        "checked_at":"2026-11-30T09:00:00Z",
        "ok":true,
        "status_code":200,
        "latency_ms":142
      }]}'
```

```json
{"accepted": 1, "duplicates": 0, "rejected": [], "replayed": false}
```

Every submitted check is accounted for exactly once:
`accepted + duplicates + rejected == checks submitted`.

**Read the contract** — interactive OpenAPI docs at `/docs`, raw spec at
`/openapi.json`.

### Endpoints

| Method | Path | Scope | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/v1/checks` | `ingest` | Batched, idempotent probe ingestion |
| `GET` | `/api/v1/checks/count` | `read` | Diagnostics |
| `POST` | `/api/v1/monitors` | `admin` | Create a monitor |
| `GET` | `/api/v1/monitors` | `read` | List monitors with state |
| `GET/PATCH/DELETE` | `/api/v1/monitors/{id}` | `read`/`admin` | Read, update, soft-delete |
| `GET` | `/api/v1/monitors/{id}/state` | `read` | Current evaluation state |
| `GET` | `/api/v1/monitors/{id}/series` | `read` | Bucketed uptime/latency series |
| `GET` | `/api/v1/monitors/{id}/uptime` | `read` | Rolling uptime percentage |
| `GET` | `/api/v1/monitors/{id}/checks` | `read` | Recent raw samples |
| `GET` | `/api/v1/incidents` | `read` | List incidents (`active_only`) |
| `POST` | `/api/v1/incidents` | `admin` | Declare an incident manually |
| `GET` | `/api/v1/incidents/{id}` | `read` | Incident with its full timeline |
| `POST` | `/api/v1/incidents/{id}/updates` | `admin` | Post a timeline update |
| `POST` | `/api/v1/incidents/{id}/acknowledge` | `admin` | Acknowledge |
| `POST` | `/api/v1/incidents/{id}/resolve` | `admin` | Resolve |
| `GET` | `/api/v1/public/status` | — | Public status page payload |
| `GET` | `/api/v1/public/incidents` | — | Public incident history with public updates |
| `GET` | `/api/v1/public/monitors/{id}/uptime` | — | Per-day uptime series (up to 90 days) |
| `GET` | `/api/v1/public/stream` | — | Live SSE stream, resumes via `Last-Event-ID` |
| `WS` | `/api/v1/ws` | API key | War-room live feed |
| `GET` | `/api/v1/stream/stats` | — | Fan-out diagnostics |
| `POST` | `/api/v1/deploys` | `ingest` or HMAC | Record a deployment event |
| `GET` | `/api/v1/deploys` | `read` | Deploy history (`service`, `environment`, `incident_id`) |
| `GET` | `/api/v1/deploys/{id}` | `read` | One deploy |
| `POST` | `/api/v1/alert-channels` | `admin` | Create a Slack/Discord/webhook/email channel |
| `GET` | `/api/v1/alert-channels` | `read` | List channels (config is never echoed back) |
| `DELETE` | `/api/v1/alert-channels/{id}` | `admin` | Delete a channel |
| `POST` | `/api/v1/escalation-policies` | `admin` | Policy with ordered steps |
| `GET` | `/api/v1/escalation-policies` | `read` | List policies with their steps |
| `GET` | `/api/v1/alert-deliveries` | `read` | Delivery ledger (`incident_id`, `limit`) |
| `GET` | `/api/v1/ops/health` | — | Deep health: database, worker liveness, queue depth |
| `GET` | `/healthz` | — | Liveness + database readiness |

---

## Running the worker

The worker claims due monitors, probes them, and records the results. It is the
same image with a different command, so it runs as a second process under Compose
(and as its own ECS service on AWS) without any in-process coupling.

```bash
docker compose up -d          # api, worker, postgres, redis
docker compose logs -f worker

# or run it directly
python -m incident_engine.worker

# drive exactly one batch and exit — useful for demos and for cron
python -m incident_engine.cli probe-once --limit 5

# inspect anything that exhausted its retries
python -m incident_engine.cli dead-letters

# send any alert deliveries that are due around now, then exit
python -m incident_engine.cli dispatch-once
```

One worker loop does all three jobs — claim/probe monitors, relay the outbox to
the backplane, and dispatch due alerts — so there is a single process to run,
supervise, and scale.

**How claiming works.** Due rows are selected and leased in a single statement
using `FOR UPDATE SKIP LOCKED`, so N workers contend without blocking and without
double-claiming. A lease is derived from the monitor's own timeout plus a grace
period — a fixed lease shorter than a timeout would let a second worker steal a
monitor that is still being probed and record the sample twice. A `kill -9`'d
worker strands nothing: the lease expires and the monitor is reclaimed.

**Retries mean something specific here.** A probe that *completes* — a 503, a
refusal, a timeout — is recorded as a check result and never retried; retrying it
would double-count failures and open incidents early. Only an exception escaping
our own code is retried, with jittered exponential backoff, and dead-lettered
after `PROBE_MAX_ATTEMPTS`. See [ADR 0006](docs/adr/0006-probe-failures-are-data.md).

**Scheduling does not drift.** The next run is computed from the *scheduled* time
rather than completion time, so a 60-second monitor stays 60 seconds forever. If
the worker was down, it snaps forward instead of firing the whole backlog at a
target that may be down precisely because it is overloaded.

---

## Incidents and quorum

When a monitor's aggregate status enters DOWN, an incident opens with a timeline
entry; when it leaves DOWN, the incident resolves. Removing the cause is enough —
nobody has to close the loop by hand.

```bash
curl -s "http://127.0.0.1:8000/api/v1/incidents?active_only=true" -H "X-API-Key: $IE_KEY"
curl -s "$BASE/api/v1/public/status"     # active incidents are public too
python -m incident_engine.cli relay-once  # publish pending outbox events
```

**One open incident per monitor** is a partial unique index in the database, not a
convention in application code. Two workers that both decide to open an incident
cannot both succeed.

**Each vantage keeps its own opinion.** With `quorum_required = 2`, a monitor goes
DOWN only when two independent vantages agree, so one vantage's network problem
cannot page anyone. With the default of 1, behaviour is exactly single-vantage.
Critically, when fewer vantages have reported than the quorum demands, the status
is **left unchanged** — absence of evidence is not evidence of health, and
clearing an incident because a reporter went quiet is the worst failure mode
available. See [ADR 0007](docs/adr/0007-multi-vantage-quorum.md).

**Events leave the database through an outbox.** The incident and its event commit
in one transaction, so an event can neither be lost nor invented; a relay then
publishes it and consumers deduplicate. See
[ADR 0008](docs/adr/0008-transactional-outbox.md).

---

## Real-time

The public page updates without a refresh, and a phone that slept through an
incident still gets the whole timeline on wake-up.

```bash
# live, resuming after the last event the client processed
curl -N -H "Last-Event-ID: 42" http://127.0.0.1:8000/api/v1/public/stream
```

```
id: 43
event: IncidentOpened
data: {"incident_id":"...","title":"API is down","severity":"critical",...}
```

```
retry: 3000
: keepalive
```

**Why SSE here and WebSocket there.** The public stream is one-way, anonymous,
and wants native browser reconnect with `Last-Event-ID` — that is SSE, over plain
HTTP, with no sticky sessions. The war room is bidirectional and authenticated, so
it gets a WebSocket. See [ADR 0009](docs/adr/0009-sse-websocket-and-backplane.md).

**No gaps on reconnect.** The stream subscribes to the backplane *before* querying
the replay log. The other order leaves a window where an event is in neither the
replay nor the live feed and is silently lost — a bug that only appears under
load. The cost is a few duplicates, discarded by sequence number.

**A slow client is dropped, not buffered.** Per-subscriber queues are bounded; an
overflow sends `resync` and closes the stream. That is safe only because replay
exists: the client reconnects and receives what it missed.

**`REALTIME_BACKPLANE=redis` for more than one replica.** The default in-process
hub cannot reach a subscriber connected to a different process, and fails
*silently* when you scale. The abstraction exists from the start so scaling out is
configuration, not a refactor.

**Two channels, because one was a privacy leak.** Public and internal events share
one log but not one channel: `status` carries only events marked public and feeds
anonymous SSE; `internal` carries everything and backs the war room. Until M7 the
single channel meant private incidents and internal notes were replayed to anyone
who opened the public stream — no test caught it, because every test asserted that
public things appear and none asserted that private things do not. The decision is
made once, at write time, and defaults to internal. See
[ADR 0013](docs/adr/0013-public-and-internal-stream-channels.md).

---

## Frontend

Three surfaces, one small bundle (81 kB gzipped JS, 3.7 kB gzipped CSS), no UI
framework.

![The public status page](docs/screenshots/status-desktop.png)

| Route | Who it is for | What it does |
| --- | --- | --- |
| `#/` | Anyone | Public status page: headline status, per-component uptime bars, active and past incidents with their public timelines |
| `#/war-room` | On-call engineers | Live incident list, per-incident timeline, post updates, acknowledge, resolve, declare an incident |
| `#/admin` | Operators | Monitor CRUD, alert channels, escalation policies, the delivery ledger |

Measured with Lighthouse against the seeded demo (`make demo`):

| | Mobile (default throttling) | Desktop |
| --- | --- | --- |
| Performance | **99** | **100** |
| Accessibility | 100 | 100 |
| Best practices | 100 | 100 |
| SEO | 100 | 100 |
| LCP | 1.4 s | 0.6 s |
| CLS | 0 | 0 |
| Total bytes | 89 KiB | 89 KiB |

Getting there was four fixes, not one: gzip the bundle (305 KiB → 89 KiB), exclude
the SSE stream from that gzip (compressing it breaks incremental delivery), give
the loading state a full viewport of height (the footer was the page's entire CLS),
and lighten a text token that failed contrast at ~3.4:1.

```bash
make web-install     # once
make web-dev         # http://127.0.0.1:5173, proxying /api to :8000

# or build it and let the API serve it
make web-build       # -> web/dist
make dev             # http://127.0.0.1:8000 — API and page, one origin
```

**The API serves the bundle.** `web/dist` is mounted at `/` when it exists and
skipped when it does not, so the API still runs on its own — a worker image, a
curl-only environment, or CI. In production there is one process to deploy and no
CORS to configure. See [ADR 0011](docs/adr/0011-frontend-vite-and-serving.md).

**Only `/` and real files are served — every other path is a 404.** Because the
router is hash-based, there is nothing to rewrite on the server, and a blanket
`index.html` fallback would answer every typo with a `200`. That is not
hypothetical: with an early catch-all, this project's own monitor pointing at a
deliberately broken URL started reporting *up*, because the SPA cheerfully served
it a page. The smoke test caught it.

**Live updates refetch, they do not patch.** An SSE event (public page) or a
WebSocket frame (war room) is a signal that something changed, not the new state;
the page re-queries the API and renders what it says. Two events racing then cannot
leave the page disagreeing with the server. Refreshes are debounced, so a burst
costs one request.

**`EventSource` is the resume protocol.** The browser reconnects by itself and
replays `Last-Event-ID`, which is exactly what the server implements. The war-room
socket adds backoff, a keepalive ping, and — importantly — stops retrying when the
key is rejected (1008) instead of hammering the API with a bad credential.

**A day with no samples is hatched, not green.** Uptime bars distinguish "no data"
from "no outage"; the page does not claim uptime it cannot evidence.

**The API key lives in `sessionStorage`.** It dies with the tab. That is not a
security boundary — any script on the origin can read it — and the honest fix is a
short-lived ticket, recorded as the weakest point in
[ADR 0009](docs/adr/0009-sse-websocket-and-backplane.md).

---

## Deploy correlation

Most outages are caused by a change, so the deploy timeline is part of the incident.

```bash
# what a CI workflow posts (signed; see examples/github-actions/deploy-notify.yml)
curl -sX POST "$BASE/api/v1/deploys" \
  -H 'Content-Type: application/json' \
  -H "X-Incident-Timestamp: $TS" \
  -H "X-Incident-Signature: sha256=$SIG" \
  -d '{"repo":"acme/web","service":"web","environment":"production",
       "sha":"abc1234def","status":"failed","run_id":"42",
       "run_url":"https://github.com/acme/web/actions/runs/42"}'
```

```json
{"deploy": { "...": "..." }, "created": true, "incident_id": "…", "incident_opened": true}
```

**A deploy is one record, not two.** Identity is
`(repo, sha, environment, run_id)` and ingest is an upsert, so a workflow can post
"started" and then "succeeded" for the same run. Status only moves forward: a
retried `started` step cannot overwrite a failure.

**A failed deploy opens an incident and pages on-call** — at most one per
`(service, environment)`. Deploy-opened incidents have no monitor, so the
database's partial unique index does not apply; a transaction-scoped advisory lock
serialises them instead. CI gets retried constantly, and a duplicate incident per
retry would be worse than no correlation at all.

**Auto-opened incidents start internal.** `DEPLOY_INCIDENT_IS_PUBLIC=false` by
default: telling customers your deploy broke production is a human decision, not
one a CI pipeline should make at 2am.

**Signed, with a replay window.** Two formats are accepted: this project's
`X-Incident-Timestamp` + `X-Incident-Signature` over `<timestamp>.<body>`, and
GitHub's `X-Hub-Signature-256` over the body — so a workflow can pass a GitHub
webhook secret straight through. Requests older than five minutes are refused;
without that, a captured request is valid forever. See
[ADR 0012](docs/adr/0012-deploy-correlation.md).

**Ready-to-use workflow.** [examples/github-actions/deploy-notify.yml](examples/github-actions/deploy-notify.yml)
is a complete workflow: notify start, deploy, notify outcome (with `if: always()`,
so failures are recorded).

---

## Deploying it for $0

The full runbook is [DEPLOY.md](DEPLOY.md); the blueprint is
[render.yaml](render.yaml). The shape:

| Piece | Free tier | Why |
| --- | --- | --- |
| API + status page + probe loop | Render web service (Docker) | One always-on service; the free plan has no background workers, so `EMBEDDED_WORKER=true` |
| Database | Neon PostgreSQL | Partitioned time series, 0.5 GB free |
| Rate limiting | Upstash Redis | Shared counters, 500K commands/month free |
| Dead-man's switch | healthchecks.io | The only alert that survives this service dying |
| Keep-alive + uptime | any free pinger | Also the check that fails when the *worker* is dead |

```bash
make drill       # backup/restore drill: dump, restore, verify checksums
make load-test   # the numbers below, against a seeded local instance
```

### Measured load

Against the seeded demo: single-process uvicorn, embedded PostgreSQL on the same
host, loopback HTTP, no TLS, 12 shared CPUs. Read it as a floor, not a capacity
plan.

| Scenario | Result | p50 | p95 | p99 |
| --- | --- | --- | --- | --- |
| `GET /public/status`, 50 concurrent | 500/500, 158 req/s | 291 ms | 612 ms | 826 ms |
| `POST /checks` (batches of 50), 20 concurrent | 5,000 checks, 2,101 checks/s | 421 ms | 631 ms | 717 ms |
| SSE subscribers, 100 concurrent, 20 s hold | 100/100 connected, all received data | 534 ms TTFB | 673 ms | 703 ms |

Zero errors in all three, and every SSE connection received its initial frame
(which is what makes `Last-Event-ID` resumption possible). The ingest figure is
2,101 checks/s with zero duplicates, so the idempotency path is not being
short-circuited to flatter the number.

### Hardening

**Rate limiting is per caller and fails open.** Fixed window, `INCR` + `EXPIRE`,
600 requests/min per API key and 300/min per address for anonymous callers, with
`Retry-After` and `X-RateLimit-*` headers. Health checks, streams, and static
assets are exempt. If Redis is unreachable the limit is skipped and logged — taking
the status page down because a limiter failed would be worse than the traffic it
protects against.

**Liveness is measured, not assumed.** Workers heartbeat every 30 seconds;
`/api/v1/ops/health` returns **503 when no worker is alive**, because an API that
says "ok" while its worker has been dead for an hour is a status page lying about
the thing that decides the status. `/healthz` stays cheap and worker-independent,
so a platform restart is not triggered by a worker restarting.

**Silence is a signal.** The worker pings an external service every minute. If this
process dies, the pings stop and that service alerts — the one failure mode a
monitor inside the monitored system cannot report about itself.

---

## Alerting and escalation

When an incident opens, the matching escalation policy is materialised into
scheduled deliveries. A worker claims whatever is due and sends it.

```bash
# a channel: Slack, Discord, generic webhook (HMAC-signed), or email
curl -sX POST http://127.0.0.1:8000/api/v1/alert-channels \
  -H "X-API-Key: $IE_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"#oncall","kind":"slack","config":{"webhook_url":"https://hooks.slack.com/..."}}'

# page on-call immediately, escalate to the lead after 5 minutes
curl -sX POST http://127.0.0.1:8000/api/v1/escalation-policies \
  -H "X-API-Key: $IE_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"default","steps":[
        {"channel_id":"<uuid>","delay_seconds":0},
        {"channel_id":"<uuid>","delay_seconds":300}
      ]}'

# send everything that is due, once
python -m incident_engine.cli dispatch-once
```

**Escalation is rows, not timers.** A step becomes an `alert_deliveries` row with
a `due_at`; the worker claims due rows the same way it claims monitors. An
in-memory timer would page nobody after a restart, and a restart is exactly what
happens during the incident you want to be paged about. See
[ADR 0010](docs/adr/0010-escalation-as-data.md).

**Duplicate pages are a database constraint.** `dedup_key` — incident, step,
channel — is unique, and scheduling is `ON CONFLICT DO NOTHING`. Evaluation runs
on every sample; without this, five samples would mean five pages.

**Claim, commit, then send.** The dispatcher marks a delivery `sending` and
extends its `due_at` in a short transaction, commits, and only then makes the
network call. Sending inside the transaction would hold locks for the channel's
full timeout; a crash mid-send leaves a claim that expires and retries instead of
a row stuck forever.

**A 4xx is not retried.** It means we sent something the provider rejected —
retrying burns the delivery's attempts on a permanent error. Only timeouts, 5xx,
408, and 429 are retried, with jittered backoff, then dead-lettered.

**Resolution cancels the rest — however it happened.** Otherwise a two-minute
incident still pages the secondary ten minutes later, which is the difference
between an escalation policy and a nuisance. Both paths cancel: a monitor
recovering on its own, and an engineer resolving from the war room (via
`/resolve` or a `resolved` timeline update), which does not change the monitor's
status and so would otherwise never cancel anything.

**Email goes over an HTTP API, not SMTP.** Render's free tier blocks outbound
ports 25/465/587; an SMTP implementation would work locally and fail silently in
the deployment it targets.

---

## Testing

```bash
make test          # or: python -m pytest
make check         # ruff + mypy + pytest
make check-web     # frontend typecheck + tests + production build
make drill         # backup/restore drill against a disposable database
make load-test     # load numbers against a seeded instance
```

Two tiers, by design:

- **Unit** — partition month arithmetic, the detection state machine, key hashing,
  configuration guardrails. No database, sub-second, always runs.
- **Integration** — real PostgreSQL: migrations, partition routing, `ON CONFLICT`
  semantics, auth, scopes, aggregation. Uses `TEST_DATABASE_URL` if set, otherwise
  starts an embedded PostgreSQL server (needs the `pg` extra). Under CI a missing
  database is a hard failure, never a silent skip.

SQLite would happily accept most of these queries while testing nothing that
ships — partitioning, `date_bin`, `percentile_cont`, and `ON CONFLICT` inference
on a partitioned table are all PostgreSQL-specific, so the tests use PostgreSQL.

```bash
make lint          # ruff
make typecheck     # mypy --strict
make check         # all three
```

---

## Project layout

```
src/incident_engine/
  main.py          FastAPI app factory, middleware, /healthz
  frontend.py      Serves web/dist at /, with SPA fallback
  config.py        Settings (12-factor, fails closed in production)
  db.py            Async engine/session wiring
  models.py        SQLAlchemy models, incl. the partitioned time series
  schemas.py       Pydantic HTTP contract
  detection.py     Pure state machine — no I/O
  backoff.py       Jittered exponential backoff, shared by worker and alerting
  partitions.py    Monthly partition math and maintenance
  security.py      API-key minting and keyed hashing
  deps.py          Auth dependency + scope enforcement
  cli.py           create-key, ensure-partitions, probe-once, relay-once,
                   dispatch-once, dead-letters, whoami
  api/v1/          checks, monitors, incidents, deploys, alerts, public, stream
  services/        ingest, evaluation, outbox, alerting, deploys (DB-facing logic)
  worker/          prober, scheduling, runner
  realtime/        backplane abstraction (in-process and Redis), stream channels
  alerts/          per-provider adapters (Slack, Discord, webhook, email)
web/
  src/pages/       PublicStatusPage, WarRoomPage, AdminPage
  src/api/         Typed client; types mirror schemas.py by hand
  src/realtime/    usePublicStream (SSE), useWarRoom (WebSocket)
  src/components/  Design-system primitives, incl. the uptime bar chart
  src/lib/         Router, formatters, useAsync, status vocabulary
migrations/        Alembic (async)
examples/          drop-in CI integration (GitHub Actions deploy notify)
tests/             unit + integration tiers
docs/adr/          architecture decision records
```

---

## Roadmap

| Milestone | Scope | State |
| --- | --- | --- |
| M0 | Repo scaffold, tooling, CI, ADRs | ✅ |
| M1 | Ingest, storage, monitors, public status | ✅ |
| M2 | Scheduler + prober pool (leases, retries, DLQ) | ✅ |
| M3 | Incidents, multi-vantage quorum, transactional outbox | ✅ |
| M4 | Real-time: SSE with `Last-Event-ID` replay, WebSocket war room | ✅ |
| M5 | Alerting + escalation (Slack/Discord/webhook/email, dedup, retries) | ✅ |
| M6 | Frontend: status page + war room | ✅ |
| M7 | GitHub Actions deploy correlation | ✅ |
| M8 | Zero-cost public deployment + hardening | ✅ (7-day watch pending) |
| M9 | AWS deployment with Terraform, LocalStack, cost guardrails | next |
| M10 | Portfolio packaging | planned |

See [PLAN.md](PLAN.md) for acceptance criteria per milestone.

## License

MIT