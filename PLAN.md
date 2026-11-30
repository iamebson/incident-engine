# Incident Engine — Architecture, Zero-Cost Deployment & Milestone Plan

> Working title: **Incident Engine** (rename freely — `Pulse`, `Sentinel`, `Watchtower`, `Statuscore` all work).
> A self-hosted status page + incident command tool: live health-check ingestion, automated incident
> workflows, and real-time status streaming to subscribers.

**Status:** planning. No code yet. Three decisions at the end unblock Milestone 0.

---

## 1. The one hard truth about "zero cost + AWS"

These two goals conflict, and pretending otherwise is the fastest way to a surprise bill.

AWS has **no perpetual free tier** for a 24/7 stateful workload like this. An Application Load
Balancer alone is ~$16–25/month, a NAT Gateway ~$32/month, and RDS Postgres ~$15/month minimum —
before a single health check runs. For accounts created on or after **15 July 2025**, AWS replaced
the old 12-month free tier with a *Free plan / Paid plan* choice, where both get **$100 in credits
plus up to $100 more** for completing onboarding activities; the Free plan **ends after 6 months or
when credits run out**, whichever comes first. (Accounts created earlier keep the legacy 12-month
tier. 30+ "always free" services still exist — S3 at 5 GB, Lambda at 1M requests, CloudWatch alarms,
DynamoDB at 25 GB — but none of them can host an always-on WebSocket server plus Postgres.)

**So we decouple the two goals:**

| Goal | How it's satisfied |
| --- | --- |
| Recruiter clicks a live URL and it works, 24/7, for $0 forever | Tier 1: genuinely free providers (Neon, Render/Cloudflare, Upstash) |
| CV says "AWS deployment + Terraform IaC" — *truthfully* | Tier 2: real, working Terraform you `apply` and `destroy` on demand, plus LocalStack for unlimited free practice |

This is not a compromise. **"I built the same system on free infra and on AWS, and I wrote the cost
guardrails that keep the AWS version from billing me"** is a substantially stronger interview story
than "I left an EC2 instance running." Cost governance *is* an AWS skill, and almost no junior
portfolio demonstrates it.

---

## 2. Architecture

### 2.1 Design principles

1. **Append-only facts, derived state.** `check_results` is an immutable time series. Incident state
   is a *projection* you can rebuild by replaying checks. This makes the whole system debuggable and
   testable — you can re-run any incident in a unit test.
2. **Edge-triggered, never level-triggered.** Alerts fire on *transitions*, not on *state*. A monitor
   that has been down for 6 hours must not page you 720 times.
3. **At-least-once delivery, idempotent consumers.** Queues always duplicate under failure. Push the
   complexity into idempotency keys and unique constraints, not into "hoping."
4. **Stateless services, stateful datastore.** Every process can be killed at any instant without
   losing work, because work is leased, not held.
5. **One process, many roles.** For free-tier deployment these all run in one container; the code
   boundaries stay clean so they can be split into separate ECS services on AWS.

### 2.2 Component diagram

```mermaid
flowchart TB
  subgraph clients["Clients"]
    PUB["Public status page<br/>(anonymous, read-only)"]
    WAR["War room<br/>(authenticated engineers)"]
    CI["GitHub Actions<br/>deploy webhooks"]
  end

  subgraph edge["Edge / free tier"]
    CDN["Cloudflare Pages / Vercel<br/>static frontend"]
    GHA["GitHub Actions cron<br/>vantage #2 probes"]
    CF["Cloudflare Worker cron<br/>vantage #3 probes"]
  end

  subgraph core["Incident Engine (one container on free tier)"]
    API["api<br/>FastAPI: ingest, CRUD, public read"]
    RT["realtime<br/>SSE hub + WS war room"]
    SCHED["scheduler<br/>leases due monitors"]
    PROBE["prober pool<br/>async HTTP checks"]
    EVAL["evaluator<br/>debounce + state machine"]
    NOTIF["notifier<br/>retry + escalation + dedup"]
    RELAY["outbox relay"]
  end

  subgraph data["Managed free datastores"]
    PG[("Postgres<br/>Neon free")]
    REDIS[("Redis<br/>Upstash free")]
  end

  subgraph out["Alert channels"]
    EMAIL["Email (HTTP API)"]
    SLACK["Slack / Discord"]
    HOOK["Signed webhooks"]
    S3OFF["Post-mortem export"]
  end

  CDN --> PUB
  CDN --> WAR
  PUB -. "SSE" .-> RT
  WAR <-- "WebSocket" --> RT
  CI --> API
  GHA --> API
  CF --> API
  API --> PG
  SCHED --> PG
  PROBE -->|"1 txn: results + state + outbox"| PG
  RELAY --> PG
  RELAY --> REDIS
  REDIS --> EVAL
  REDIS --> RT
  REDIS --> NOTIF
  EVAL --> PG
  NOTIF --> EMAIL
  NOTIF --> SLACK
  NOTIF --> HOOK
  EVAL --> S3OFF
```

### 2.3 The check-to-incident lifecycle

```mermaid
sequenceDiagram
  autonumber
  participant S as Scheduler
  participant P as Prober (vantage A/B/C)
  participant DB as Postgres
  participant R as Outbox relay
  participant E as Evaluator
  participant RT as Realtime hub
  participant N as Notifier

  S->>DB: claim due monitors (FOR UPDATE SKIP LOCKED)
  S->>P: enqueue check job (monitor_id, vantage)
  P->>P: HTTP probe with deadline + per-target limit
  P->>DB: BEGIN
  P->>DB: INSERT check_result (append-only)
  P->>DB: UPDATE monitor_state (counters, next_run_at)
  P->>DB: INSERT outbox (CheckRecorded)
  P->>DB: COMMIT
  R->>DB: SELECT unpublished outbox ORDER BY id
  R->>R: publish to Redis Stream
  R->>DB: mark published_at
  E->>R: consume CheckRecorded
  E->>DB: INSERT processed_events (dedup) — skip if dup
  E->>E: apply state machine (N fails → DOWN)
  E->>DB: INSERT incident ... ON CONFLICT DO NOTHING
  Note over E,DB: partial unique index = only ONE open incident per monitor;<br/>the insert that wins the race is the only one that notifies
  E->>DB: INSERT outbox (IncidentOpened)
  RT->>DB: consume IncidentOpened
  RT-->>RT: fan-out to SSE/WS subscribers
  N->>R: consume IncidentOpened
  N->>N: render + check dedup_key
  N->>N: deliver with exponential backoff
  N->>DB: INSERT alert_deliveries (audit trail)
```

### 2.4 The two details that will carry your interviews

**(a) Transactional outbox.** You cannot atomically write to Postgres *and* publish to Redis — a crash
between the two either loses an event or invents one. So the domain write and an `outbox` row commit
in the *same* transaction; a separate relay publishes and marks it done. This is the single most
convincing "I understand distributed systems" artifact in the repo, and it's ~80 lines of code.

**(b) Idempotent state transitions under concurrency.** Two prober workers can report the third
consecutive failure simultaneously. Both readers think "this crosses the threshold, open an
incident." The fix is a *partial unique index* plus `INSERT ... ON CONFLICT DO NOTHING RETURNING`:
whichever transaction wins the index race gets a row back and notifies; the loser gets zero rows and
stays silent. Correctness is enforced by the database, not by application timing. Combine with a
`dedup_key` unique constraint on alert deliveries for exactly-once *notification* semantics over an
at-least-once *transport*.

### 2.5 Data model (core tables)

```sql
-- ── Append-only time series. Partitioned by month; prune with DETACH PARTITION. ──
CREATE TABLE check_results (
  id           bigserial,
  monitor_id   uuid        NOT NULL,
  vantage      text        NOT NULL,          -- 'render-iad' | 'gha-runner' | 'cf-lhr'
  checked_at   timestamptz NOT NULL,
  ok           boolean     NOT NULL,
  status_code  int,
  latency_ms   int,
  error_class  text,
  PRIMARY KEY (id, checked_at)                -- partition key must be in the PK
) PARTITION BY RANGE (checked_at);

-- ── Current state + the work queue, in one row. Counters live with the state they mutate. ──
CREATE TABLE monitor_state (
  monitor_id            uuid PRIMARY KEY,
  current_status        text NOT NULL DEFAULT 'unknown',   -- unknown|up|degraded|down
  open_incident_id      uuid,
  consecutive_failures  int  NOT NULL DEFAULT 0,
  consecutive_successes int  NOT NULL DEFAULT 0,
  last_check_at         timestamptz,
  next_run_at           timestamptz NOT NULL DEFAULT now(),
  lease_owner           text,
  lease_expires_at      timestamptz,
  updated_at            timestamptz NOT NULL DEFAULT now()
);
-- Two partial indexes covering both claim paths. Note: `now()` is STABLE, not IMMUTABLE,
-- so it can never appear in an index predicate — the expiry check lives in the query.
CREATE INDEX monitor_state_free    ON monitor_state (next_run_at)
  WHERE lease_owner IS NULL;
CREATE INDEX monitor_state_expired ON monitor_state (lease_expires_at)
  WHERE lease_owner IS NOT NULL;

-- ── THE guarantee: at most one open incident per monitor, enforced by the DB. ──
CREATE UNIQUE INDEX one_open_incident_per_monitor
  ON incidents (monitor_id)
  WHERE resolved_at IS NULL AND monitor_id IS NOT NULL;

-- ── Reliable event publication (transactional outbox). ──
CREATE TABLE outbox (
  id             bigserial PRIMARY KEY,
  aggregate_type text NOT NULL,
  aggregate_id   uuid NOT NULL,
  event_type     text NOT NULL,
  payload        jsonb NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  published_at   timestamptz
);
CREATE INDEX outbox_unpublished ON outbox (id) WHERE published_at IS NULL;

-- ── Consumer-side dedup: makes at-least-once behave like exactly-once. ──
CREATE TABLE processed_events (
  consumer text   NOT NULL,
  event_id bigint NOT NULL,
  PRIMARY KEY (consumer, event_id)
);

-- ── SSE replay log. Powers Last-Event-ID resume after a dropped connection. ──
CREATE TABLE stream_events (
  seq        bigserial PRIMARY KEY,
  channel    text NOT NULL,   -- 'status:public' | 'incident:<uuid>'
  type       text NOT NULL,
  data       jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- ── Alert audit + dedup. One row per (incident, escalation step, channel, target). ──
CREATE UNIQUE INDEX alert_deliveries_dedup
  ON alert_deliveries (incident_id, escalation_step, channel, target);
```

The work-queue claim, the canonical Postgres pattern:

```sql
WITH due AS (
  SELECT monitor_id
  FROM monitor_state
  WHERE next_run_at <= now()
    AND (lease_owner IS NULL OR lease_expires_at < now())
  ORDER BY next_run_at
  FOR UPDATE SKIP LOCKED          -- N workers, zero lock contention, no duplicate claims
  LIMIT $1
)
UPDATE monitor_state m
SET lease_owner = $2, lease_expires_at = now() + interval '30 seconds'
FROM due
WHERE m.monitor_id = due.monitor_id
RETURNING m.monitor_id;
```

A crashed worker's lease expires and the monitor is automatically reclaimed — that's the
"automated failover" story, and it needs no Redis, no Celery, and no extra service.

### 2.6 Detection state machine

```
                 first failure
   UNKNOWN ──────────────────────► PENDING ──N consecutive fails──► DOWN ──► [open incident]
      │                               │                              │
      │ first success                 │ success (reset counter)      │ success
      ▼                               ▼                              ▼
     UP ◄────────────────────────────┴──────────────────────── RECOVERING
                        M consecutive successes + min dwell ──► [close incident]
```

| Parameter | Default | Why |
| --- | --- | --- |
| `N` (failures to open) | 3 | Absorbs transient blips; 1 causes alert fatigue |
| `M` (successes to close) | 2 | Prevents premature "all clear" on a flaky recovery |
| `min_dwell` | 60 s | Won't open and close inside a minute |
| `timeout_ms` | 5 000 | Per-probe deadline; slow ≠ down, but it's degraded |
| flap guard | >5 opens / 24 h | Suppress + annotate the incident as "flapping" |
| `degraded` band | p95 latency > 2× baseline | Soft signal before hard failure |

**Multi-vantage quorum.** A single monitor's network partition looks identical to a target outage.
Require **2 of 3 vantages** to agree before opening an incident. This is both correct engineering
*and* the thing that makes free CI-based probing architecturally justified rather than a cost hack.

### 2.7 Real-time delivery: deliberately both SSE and WebSocket

Choosing one is easier; choosing both *on purpose* and writing the ADR is the stronger signal.

| | **SSE** → public status page | **WebSocket** → war room |
| --- | --- | --- |
| Direction | Server → client | Bidirectional |
| Reconnect | Native, with `Last-Event-ID` replay | Hand-rolled, needs resume protocol |
| Proxies/LBs | Plain HTTP/2, no sticky sessions | Usually needs sticky sessions or a backplane |
| Payload | Text only | Text + binary |
| Our use | Anonymous subscriber fan-out | Presence, typing, live incident collaboration |

Implementation notes that matter:

- **`Last-Event-ID` replay.** Assign every event a monotonic `seq`. On reconnect the browser resends
  the last id it saw; the server streams everything after it. Demo: kill the connection mid-incident,
  watch the timeline resume with **zero** missed updates. This is real protocol work.
- **Backplane, and where it breaks.** A naive in-process `dict[channel] -> [connections]` works in one
  process and silently fails with two replicas: a subscriber on replica A never sees an event
  published on replica B. Fix: Redis Pub/Sub for cross-replica fan-out. Document the tradeoff —
  Redis Pub/Sub is *fire-and-forget* (no replay), which is exactly why the durable `stream_events`
  log is also required. Two mechanisms, two distinct jobs.
- **Heartbeats** every 15 s (`: keepalive\n\n` comment frames for SSE) so proxies don't reap idle
  connections. Note the free-tier interaction: on Render, WebSocket messages count as traffic and
  prevent the 15-minute idle spin-down — but that also means your keepalive keeps the service awake
  and consuming your 750 monthly instance hours. That's a real, documentable tension.
- **Slow-consumer policy.** Per-connection bounded buffer. A subscriber that can't keep up gets
  dropped with a `resync` signal, not allowed to OOM the server. Most tutorials leak memory here.

### 2.8 Deploy correlation (the differentiating feature)

GitHub Actions posts deploy events to `/api/v1/deploys` (HMAC-signed). Deploys land on the incident
timeline as markers, so the timeline reads:

```
14:02  Deploy abc123 → production (actor: @you, status: succeeded)
14:06  🔴 Incident opened — api.example.com returning 502
14:07  Alert delivered — Slack #oncall, email on-call engineer
14:11  Degraded release identified — rollback initiated
14:19  🟢 Incident resolved — 17 min total
```

Plus: a deploy webhook reporting `failed` opens an incident automatically. This turns a monitoring
tool into a *story-telling* tool, and it's the feature that makes it feel like a product rather than
a CRUD exercise.

### 2.9 Self-monitoring (the meta feature)

Who watches the watcher? Ship a **dead-man's switch**: an external free pinger (healthchecks.io free
tier, or a GitHub Actions cron) hits `/healthz` on a schedule. If the engine dies *silently* — the
worst failure mode, because your status page cheerfully shows "all systems operational" while
monitoring nothing — the external service alerts you. Also expose `/metrics` (queue depth, p95 ingest
latency, alert dispatch latency, open incidents) and publish a status page for Incident Engine
itself. Recruiters notice this immediately.

---

## 3. Zero-cost deployment

### 3.1 Verified quotas (checked against provider docs, Nov 2026)

| Provider | Free allowance | The catch that matters |
| --- | --- | --- |
| **Neon** (Postgres) | $0, 100 projects, **1 GB storage** + **100 CU-hrs/month per project**, 5 GB object storage, no time limit, no credit card | Scale-to-zero: compute suspends when idle, so an idle project barely consumes CU-hours |
| **Render** (compute) | **750 instance-hours/month per workspace**; free web service; static sites free forever | A month is ~730 h → **exactly one** always-on service fits. Free service **spins down after 15 min** without inbound HTTP *or* WebSocket messages (~60 s cold start). **Free Postgres expires 30 days after creation.** Free Key Value loses data on restart. **SMTP ports 25/465/587 blocked outbound.** No SSH/shell, no persistent disks, no one-off jobs. |
| **Upstash** (Redis) | 1 DB, 250 MB, 10 GB bandwidth/mo, **500K commands/month** | A 1 cmd/sec polling loop = 2.6M commands/month → you blow the cap in ~6 days. No tight polling. |
| **Cloudflare** (edge) | Workers 100k req/day; Cron Triggers and Pages free; Durable Objects with WebSocket hibernation on the free plan | JS/TS runtime only — your Python skills don't transfer here |
| **GitHub Actions** | **Unlimited minutes on public repos**; cron scheduling free | Cron can be delayed under load; not a precise scheduler |
| **AWS** | $100 credits + up to $100 more for activities; Free plan ends at 6 months or when credits run out; 30+ always-free services | No perpetual free tier covers ALB + RDS + always-on compute |

### 3.2 Tier 1 — the always-on public demo ($0/month, forever)

```
┌─────────────────────────────────────────────────────────────────────┐
│  Cloudflare Pages / Vercel        status page + war room (static)   │
│                                   free • always on • global CDN      │
└────────────────────────────┬────────────────────────────────────────┘
                             │ SSE + HTTPS
┌────────────────────────────▼────────────────────────────────────────┐
│  Render free web service — ONE container: api + realtime +          │
│  scheduler + prober + evaluator + notifier + relay                  │
│  750 instance-hours/month ⇒ this is the only always-on service      │
└───────┬──────────────────────────────────────────────┬──────────────┘
        │ SQL                                          │ pub/sub + rate limit
┌───────▼────────────────┐                  ┌──────────▼──────────────┐
│  Neon Postgres (free)  │                  │  Upstash Redis (free)   │
│  durability + history  │                  │  backplane, strict cmd  │
│  scale-to-zero         │                  │  budget                 │
└────────────────────────┘                  └─────────────────────────┘
        ▲
        │ POST /api/v1/checks  (vantage #2 and #3 — free multi-region probing)
┌───────┴─────────────────────────┐   ┌─────────────────────────────────┐
│ GitHub Actions cron (unlimited  │   │ Cloudflare Worker cron          │
│ on public repos)                │   │ (100k req/day free)             │
└─────────────────────────────────┘   └─────────────────────────────────┘
        │
        └── email via HTTP API (Resend / Brevo / SendGrid free tier)
            — NOT SMTP; Render blocks ports 25/465/587
```

**Decisions baked into this design**

- **Probes come from CI, not from the app server.** This is a *correctness* requirement, not just a
  cost trick: probing your own dependencies from the same host as your monitor means a network
  partition looks like a target outage, and you can't distinguish "the target is down" from "I am
  down." Free CI runners give you independent network vantage points for free. Quorum logic (2 of 3)
  then makes the detection trustworthy.
- **Neon, not Render Postgres.** Render's free database is deleted 30 days after creation — fatal for
  a portfolio piece that must stay online.
- **Upstash for backplane only, with a command budget.** Postgres is the queue (leases + `SKIP
  LOCKED`); Redis is only pub/sub and rate limiting. This keeps you far under 500K commands/month and
  removes a hard dependency on Redis availability.
- **One container, clean internal boundaries.** `docker-compose.yml` runs the identical image locally
  with services split out (`api`, `worker`, `relay`) so local dev proves the split that AWS will use.

**Watch items**

- Keeping the Render service awake 24/7 ≈ 730 of 750 hours. You have essentially **no headroom** for a
  second always-on service. If you later add a separate worker, it must be demand-driven (CI-triggered)
  or you'll exhaust the quota and Render suspends all free services until the 1st of the month.
- The engine cannot monitor itself credibly from the same host. The dead-man's switch must be external.

### 3.3 Tier 2 — the AWS lab (real AWS skills, ~$0 with discipline)

**Step 1 — LocalStack (free, unlimited, offline).** Run the *same* Terraform against LocalStack's
AWS-API emulation for S3, SQS, SNS, DynamoDB, Lambda, IAM, CloudWatch, Secrets Manager. Learn the
primitives with zero billing risk and zero fear. Caveat: LocalStack Community has partial ECS/RDS/ALB
support, so the ECS path gets validated on real AWS.

**Step 2 — time-boxed real AWS.** `terraform apply` → run 24–72 h → capture evidence → `terraform
destroy`. With $100–200 in new-account credits, several days of small ECS Fargate + single-AZ RDS +
ALB is comfortably covered. **Capture the evidence, then tear it down** — screenshots of the
CloudWatch dashboard, ALB target-group health, RDS metrics, a post-mortem exported to S3, and the
`terraform apply`/`destroy` transcripts. Those artifacts are the CV proof; the running bill is not.

**Step 3 — the cost-guard module.** This is the piece almost nobody has and it is very impressive:
a Terraform module that **fails `plan`** if a forbidden resource appears. Guard against:

| Trap | Cost | Guard |
| --- | --- | --- |
| NAT Gateway | ~$32/mo, the #1 surprise bill | Forbid in `plan`; Fargate tasks in public subnets with a locked SG, or VPC endpoints |
| ALB | ~$16–25/mo | Required for the ECS demo — the reason the AWS tier must be time-boxed |
| Multi-AZ RDS | 2× | `multi_az = false`, smallest burstable class, `skip_final_snapshot` |
| CloudWatch Logs | Grows forever | Retention explicitly set to 3–7 days, never "never expire" |
| Idle Elastic IPs | Billed since Feb 2024 | Alarm on unassociated EIPs; release in teardown |
| Orphaned EBS/snapshots | Silent creep | Teardown checklist + monthly audit |
| Unbounded budget | Obvious | AWS Budgets at $1/$5/$10 with email alarms **before** first apply |

Add a documented **`make teardown`** and a "$0 verification" checklist (Cost Explorer, Billing
alarms, resource audit). Writing a runbook is part of the deliverable.

### 3.4 Free stack → AWS mapping (the CV translation table)

This table is what converts "I built a free app" into "I understand AWS architecture."

| Concern | Tier 1 (free) | Tier 2 (AWS) |
| --- | --- | --- |
| HTTP API + realtime | Render free web service | ECS Fargate service behind an ALB (or App Runner) |
| Background workers | In-container async tasks | Second ECS Fargate service, or SQS + Lambda |
| Queue / backplane | Postgres leases + Upstash pub/sub | SQS (durable) + SNS fan-out; ElastiCache Serverless for pub/sub |
| Relational data | Neon Postgres | RDS Postgres + RDS Proxy (connection pooling) |
| Object storage | Neon 5 GB / local disk | S3 + presigned URLs for post-mortem exports |
| Static frontend | Cloudflare Pages / Vercel | S3 origin + CloudFront + ACM |
| Scheduling | CI cron / Cloudflare cron | EventBridge Scheduler |
| Secrets | Environment variables | Secrets Manager / SSM Parameter Store → injected into task definitions |
| Logs & metrics | stdout JSON + `/metrics` | CloudWatch Logs, custom metrics, alarms → SNS |
| Networking | Provider-managed | VPC, public/private subnets, IGW, security groups (not NAT GW) |
| Container registry | Provider builds from Git | ECR |
| IaC | `docker-compose.yml` | Terraform (remote state in S3 + DynamoDB lock) |
| Self-healing | Lease expiry + retry | ECS service desired-count, ALB health checks, lease expiry |

### 3.5 AWS learning order (you're new to this — go in this sequence)

1. **Accounts & identity** — root vs IAM user vs **IAM role**; MFA on root; never create root access
   keys. Understand that ECS tasks assume *roles*, they don't hold secrets.
2. **Regions & AZs** — why a lab is single-AZ, and what multi-AZ actually buys.
3. **VPC** — CIDR, public vs private subnets, route tables, internet gateway, **security groups vs
   NACLs**, and why NAT Gateway is the thing to avoid.
4. **S3 + IAM policies** — the workhorse; presigned URLs; least-privilege policy JSON.
5. **CloudWatch** — logs, custom metrics, alarms; log retention as a cost lever.
6. **ECR → ECS Fargate → service → ALB target group** — the core deploy path. Task definition,
   container definitions, health checks, rolling deploys.
7. **Secrets Manager / SSM** — injecting secrets into task definitions rather than baking them into images.
8. **SQS / SNS / EventBridge** — durable queues, fan-out, cron.
9. **RDS Postgres** — SG-to-SG ingress, connection limits, why Fargate needs RDS Proxy at scale.
10. **Terraform** — providers, state, remote backend (S3 + DynamoDB lock), modules, workspaces.
11. **Budgets & Cost Explorer** — before you deploy anything, not after.

We do 1–5 and 10–11 against **LocalStack** first, so nothing costs money while you learn.

---

## 4. Milestones

Each milestone ends in something **demoable**. Part-time estimate ≈ 10–12 weeks.

### M0 — Decisions & skeleton · 2–3 days
Repo structure, `docker-compose.yml`, Makefile, `ruff` + `mypy` + `pytest` + pre-commit, CI running
lint/tests, `.env.example`, `docs/adr/` seeded with the first three ADRs.
**Done when:** `make dev` brings up Postgres + Redis + API locally and `make test` is green on an
empty-but-real test suite.

### M1 — Ingest & storage core · ~1 week
FastAPI app; Alembic migrations for `monitors`, `check_results` (partitioned), `monitor_state`,
`api_keys`; API-key auth; `POST /api/v1/checks` accepting batches with `Idempotency-Key`;
`GET /api/v1/monitors/{id}/series`; OpenAPI docs.
**Done when:** 10k synthetic checks ingest without loss, replayed batches create zero duplicate rows,
and `pytest` covers auth, validation, idempotency, and partition routing (testcontainers).

### M2 — Scheduler & prober pool · ~1 week
Lease-based claim with `SKIP LOCKED`; async prober with per-target concurrency limits and hard
deadlines; exponential backoff + jitter; max attempts → dead-letter table; `next_run_at` drift
correction (so a 60 s monitor doesn't slowly become a 73 s monitor).
**Done when:** you can `kill -9` a worker mid-flight and the monitor is reclaimed within the lease
window with no lost or duplicated checks; a slow target cannot starve the pool.

### M3 — Detection, incidents & the outbox · ~1 week
State machine (N/M/dwell/quorum/flap guard); `incidents` + `incident_updates`; the partial unique
index; transactional outbox + relay; `processed_events` consumer dedup; incident lifecycle API
(acknowledge, update, resolve, post-mortem).
**Done when:** a **state-machine test matrix** (all transitions, concurrent transitions, replayed
events, flapping) is green, and a deliberate property test proves *no duplicate open incidents* under
concurrent evaluators.

### M4 — Real-time layer · ~1 week
SSE endpoint with `Last-Event-ID` replay; WS war room; Redis backplane; heartbeats; slow-consumer
drop + `resync`; connection metrics.
**Done when:** 500 concurrent subscribers receive a status change in <1 s; killing the network
mid-incident and reconnecting replays every missed event exactly once; load test (k6 or Locust)
numbers are recorded in the README.

### M5 — Alerting & escalation · ~1 week
Channel adapters (email via HTTP API, Slack, Discord, HMAC-signed generic webhook); retry with
backoff; `dedup_key` uniqueness; escalation policies as DB due-times; delivery audit log.
**Done when:** a chaos test kills the notifier mid-dispatch and the audit log proves **no duplicates
and no losses**; a 3-step escalation policy fires in order against a fake channel.

### M6 — Frontend · ~1.5 weeks
Public status page (per-component status, 90-day uptime bars, incident timeline, subscribe flow,
RSS/Atom); war room (live feed, post updates, acknowledge, severity); admin (monitor CRUD, escalation
policies, API keys, alert test-fire).
**Done when:** Lighthouse ≥95 on the public page; the status page updates live with no refresh; the
whole flow works on a real phone.

### M7 — Deploy correlation · ~3 days
GitHub Actions webhook receiver; HMAC verification; `deploys` table; deploy markers on the timeline;
auto-incident on failed deploy; a reusable workflow file clients can drop into their repo.
**Done when:** pushing to a demo repo produces a deploy marker, and a forced failure opens an incident.

### M8 — Free public deployment & hardening · ~1 week
Neon + Render + Upstash wiring; CDN frontend; CI/CD to production; secrets management; rate limiting
per API key; request size caps; self-monitoring + external dead-man's switch; backup/restore drill
(prove you can restore from a Neon branch); README with architecture diagrams and load-test numbers.
**Done when:** the public URL has been up 7 days unattended, the dead-man's switch has been tested by
deliberately killing the service, and a restore drill succeeded.

### M9 — AWS + Terraform · ~2 weeks
LocalStack first (S3, SQS, SNS, IAM, CloudWatch, Secrets Manager); then real AWS: VPC, ECR, ECS
Fargate (api + worker), ALB, single-AZ RDS, S3 for post-mortem export, Secrets Manager, CloudWatch
dashboard + alarms; budget alarms **before** first apply; the cost-guard module; ECS autoscaling.
**Done when:** `terraform apply` from scratch brings up a working deployment; the same Terraform runs
green against LocalStack; the cost guard fails a plan containing a NAT Gateway; the runbook
(bring-up, evidence capture, teardown, $0 verification) is written and followed end-to-end.

### M10 — Portfolio packaging · ~3 days
README written for a recruiter (problem → architecture → decisions → demo GIFs → numbers); ADRs
published; a "what breaks at 1000× scale" section; a 3-minute demo video.
**Bonus — dogfood an incident:** deliberately break a component in production, run the incident
*through your own tool*, and publish the post-mortem. Using your own incident tool to manage an
incident in your own incident tool is the most memorable portfolio artifact you can produce.

---

## 5. How I can help

**I'll do (and do well)**
- **Scaffold everything in M0/M1** — repo layout, Docker Compose, Makefile, lint/type/test config, CI.
- **Write the SQL schema and Alembic migrations**, including the partitioning strategy, the partial
  unique indexes, and the `SKIP LOCKED` claim query, with tests.
- **Implement the state machine and its test matrix** — the highest-risk logic, and the part most
  worth adversarial review. I'll also write the concurrency/property tests that try to *break* it.
- **Build the transactional outbox, relay, and idempotent consumers**, then write the failure-injection
  tests that prove no lost or duplicate events.
- **Implement SSE with `Last-Event-ID` replay** and the WS war room with the slow-consumer policy.
- **Write the Terraform** — LocalStack config, ECS/RDS/ALB modules, the cost-guard module, and the
  budget alarms — plus the teardown runbook.
- **Write the AWS explanations** as we go, in the order in §3.5, rehearsed free against LocalStack.
- **Write the docs that get you hired** — ADRs, README narrative, the AWS-mapping table, load-test
  analysis.
- **Act as reviewer/adversary** on anything you write: race conditions, unbounded memory, missing
  idempotency, cost traps.

**I can't**
- Create your AWS/Neon/Render/Upstash accounts or accept terms or card details — that's you, in a browser.
- See your real bill. Budget alarms are your safety net; I'll write them, but you must verify.
- Click through the AWS console, or confirm how a real browser renders the UI. I'll write Playwright
  tests and you confirm visually.
- Guarantee provider quotas stay what they are today. Re-verify against the linked docs before you
  rely on a number; I've cited my sources rather than asking you to trust me.

**Suggested rhythm:** pick the M0 decisions, I scaffold M0 + M1 in one pass, then we go milestone by
milestone with a working demo at the end of each — no long stretches of invisible work.

---

## 6. Decisions needed before M0

1. **Backend language.** Python/FastAPI *(recommended — matches your Python/SQL core, keeps the focus
   on the new concepts: WebSockets, queues, AWS)* or Node/TypeScript?
2. **Tier-1 always-on host.** Render free *(recommended — Python runtime, simplest path, keeps the
   stack unified; cap is one always-on service)* or Cloudflare Workers + Durable Objects *(more
   generous always-on headroom, but JS/TS-only and a bigger rewrite)*?
3. **Tenancy from day one?** Single-tenant personal project, or multi-org with row-level scoping from
   the start? Multi-tenant is more impressive and more contractor-relevant, but it touches every query
   and every index.
4. **War room scope.** HTTP-write + live-read *(recommended — simpler, SSE alone suffices)* or fully
   bidirectional WebSocket collaboration with presence?
5. **Do you want me to scaffold M0 + M1 now?** If yes, I'll create the repo, schema, migrations, and
   the test harness, with the state machine stubbed behind an interface ready for M3.

---

## Sources

- [AWS Free Tier — what's new, July 2025](https://aws.amazon.com/about-aws/whats-new/2025/07/aws-free-tier-credits-month-free-plan/) — credits-based Free plan, 6-month limit, 30+ always-free services
- [The $0 AWS account in 2026: Free plan, credits, guardrails](https://builder.aws.com/content/3Kkt4kNiDSUnO3n6db2weSNubzE/the-dollar0-aws-account-in-2026-free-plan-credits-guardrails) — $100 + up to $100, account closes at 6 months or when credits run out
- [Render — Deploy for Free](https://render.com/docs/free) — 750 instance-hours, 15-minute spin-down, 30-day Postgres expiry, blocked SMTP ports, no SSH
- [Neon pricing](https://neon.com/pricing) — free plan: 100 projects, 1 GB storage, 100 CU-hrs/month, no time limit
- [Upstash Redis pricing](https://upstash.com/pricing/redis) — free: 250 MB, 10 GB bandwidth, 500K commands/month

*Quotas verified November 2026. Providers change terms; re-check before depending on a limit.*
