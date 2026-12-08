# Deploying Incident Engine for $0

This is the runbook for the zero-cost deployment. Everything here uses free tiers
that do not expire, and the total is genuinely $0/month at this size.

> **What I could not do for you.** The account steps below — Neon, Upstash,
> healthchecks.io, Render — need your credentials, so they are written as steps
> rather than done. Everything *inside* this repository has been built and
> verified locally: the container builds the frontend, the rate limiter and
> request cap are tested, the worker heartbeat and dead-man's switch are tested,
> and the backup/restore drill runs and passes. The last section says exactly what
> remains unverified until you deploy.

---

## The topology

```
        ┌─────────────────────────────┐
        │  Browser                    │
        │  status page · war room     │
        └──────────────┬──────────────┘
                       │ HTTPS
        ┌──────────────▼──────────────┐        ┌──────────────────────┐
        │  Render free web service    │───────▶│  Upstash Redis       │
        │  · FastAPI (API + SPA)      │        │  rate limiting       │
        │  · probe + alert loop       │        └──────────────────────┘
        │    (EMBEDDED_WORKER=true)   │
        └──────────────┬──────────────┘
                       │ TLS (pooled)
        ┌──────────────▼──────────────┐        ┌──────────────────────┐
        │  Neon PostgreSQL            │        │  healthchecks.io     │
        │  partitioned time series    │        │  dead-man's switch   │
        └─────────────────────────────┘        └──────────────────────┘
                       ▲
                       │ pings /api/v1/ops/health every 5 min
                       │ (also the keep-alive — see step 4)
        ┌──────────────┴──────────────┐
        │  Uptime monitor (cron-job)  │
        └─────────────────────────────┘
```

**One process does everything**, because Render's free plan has no background
workers. `EMBEDDED_WORKER=true` runs the probe/dispatch loop inside the API
process. On a paid plan, split them (see the commented block in `render.yaml`).

---

## Step 1 — Neon (PostgreSQL)

1. Create a project at <https://neon.tech> (free tier: 0.5 GB storage, 190
   compute-hours/month, which is far more than this needs).
2. Copy the **pooled** connection string. It contains `-pooler` in the host.
3. Convert the scheme to the async driver:

   ```
   postgresql://user:pass@ep-xxx-pooler.region.aws.neon.tech/neondb?sslmode=require
   → postgresql+asyncpg://user:pass@ep-xxx-pooler.region.aws.neon.tech/neondb?ssl=require
   ```

   Neon's pooler is PgBouncer in transaction mode. That is why `DB_POOL_SIZE`
   defaults to 5: many app connections multiplex onto few server connections.
   Server-side prepared statements are disabled by asyncpg's default `statement_cache_size`
   when it detects PgBouncer; if you see `prepared statement "__asyncpg_stmt" does
   not exist`, that is the thread to pull.

4. Migrations. The image's entrypoint applies them at boot when
   `RUN_MIGRATIONS=1`, which `render.yaml` sets, and that is safe **because there
   is exactly one instance** — the flag exists precisely so that scaling to N
   replicas does not mean N concurrent `alembic upgrade head` runs racing each
   other.

   If you would rather migrate from your machine (useful for the very first
   deploy, so a bad migration fails in front of you rather than in a build log):

   ```bash
   export DATABASE_URL="postgresql+asyncpg://…-pooler…"
   python -m alembic upgrade head
   python -m incident_engine.cli ensure-partitions
   python -m incident_engine.cli whoami   # prints the resolved config
   ```

**Neon is the one component with no free redundancy.** Its free tier gives you
point-in-time restore for a short window and branching, which is what step 7
uses for the restore drill.

## Step 2 — Upstash (Redis)

1. Create a database at <https://upstash.com> (free: 500K commands/month).
2. Copy the **TLS** URL — it starts with `rediss://`. Use that, not `redis://`;
   the connection crosses the public internet.
3. Pick a region near your Render region to keep latency down.

Redis is used for rate limiting. The real-time backplane stays `memory` because
there is only one replica; if you ever scale to two, set `REALTIME_BACKPLANE=redis`
or subscribers will silently miss events published by the other process.

## Step 3 — healthchecks.io (the dead-man's switch)

1. Create a free check at <https://healthchecks.io>.
2. Set **Period** to 5 minutes and **Grace** to 5 minutes.
3. Enable email (and any other) notifications.
4. Copy the ping URL — it looks like `https://hc-ping.com/your-uuid`.

The worker pings it on `DEADMAN_PING_SECONDS` (default 60s). If the service dies,
the pings stop and healthchecks.io tells you. This is the only alert that can
survive the thing it is monitoring, which is why it is not optional for anything
anyone relies on.

## Step 4 — an uptime monitor that is also the keep-alive

**Render's free web service spins down after 15 minutes with no traffic.** For a
status page that is a real problem: a sleeping service cannot be probed, cannot
probe, and takes ~50 seconds to wake. The fix is to keep it awake with the same
external monitor you would want anyway.

Create a free monitor (cron-job.org, UptimeRobot, or a GitHub Actions schedule)
that requests:

```
GET https://your-service.onrender.com/api/v1/ops/health     every 5 minutes
```

That endpoint returns **200 only when the database is reachable and a worker has
heartbeated within `WORKER_STALE_AFTER_SECONDS`**. So it is simultaneously:

- the keep-alive that stops the free instance sleeping,
- an uptime check that fails when the worker is dead (not just when the API is up),
- and the thing that notices a cold start.

Set the monitor to alert after 2 consecutive failures; the first request after a
cold start can legitimately take a minute.

> Honest caveat: the service stays awake *because* something polls it. If that
> poller dies, the service sleeps and everything stops — including the alerts.
> That is why the dead-man's switch in step 3 points at a different provider.

## Step 5 — Render

1. Push this repository to GitHub if you have not already.
2. In Render: **New → Blueprint**, pick the repository. It reads `render.yaml`.
3. Render prompts for the secrets marked `sync: false`. Paste:

   | Variable | Value |
   | --- | --- |
   | `DATABASE_URL` | from step 1 |
   | `REDIS_URL` | from step 2 |
   | `API_KEY_PEPPER` | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
   | `DEPLOY_WEBHOOK_SECRET` | any long random string |
   | `DEADMAN_PING_URL` | from step 3 |

4. Deploy. The first build installs Node, builds the SPA, installs Python, and
   builds the image. Expect a few minutes; subsequent deploys reuse the layers.
5. `HEALTHCHECK` and `healthCheckPath` both point at `/healthz`, which is
   deliberately cheap and does **not** depend on the worker — a platform health
   check that restarts a healthy API because a worker is restarting is worse than
   no health check.

## Step 6 — first key, first incident

The deployed service has no API key, so nothing can be configured yet. Mint one
against the same database from your machine (there is deliberately no HTTP
endpoint for key creation — a key that can be minted over the API is a key an
attacker can mint):

```bash
export DATABASE_URL="postgresql+asyncpg://…-pooler…"
python -m incident_engine.cli create-key --name production
```

Then, in the browser:

1. Open `https://your-service.onrender.com/` — the status page. It will say
   "Status unknown" with no components, which is correct.
2. Open `#/admin`, paste the key, and create a monitor pointing at
   `https://your-service.onrender.com/healthz` every 60 seconds. That is
   self-monitoring: the status page reports on the service that serves it.
3. Wait a minute. The worker probes it, and the status page shows a component
   with a fresh uptime bar.

## Step 7 — CI/CD

`.github/workflows/deploy.yml` builds and pushes the image to GHCR, then calls a
Render deploy hook. Set two repository secrets:

| Secret | Where to find it |
| --- | --- |
| `RENDER_DEPLOY_HOOK_URL` | Render service → Settings → Deploy Hook |
| `RENDER_WORKER_DEPLOY_HOOK_URL` | only if you run a separate worker service |

The workflow runs the full test suite before it calls the hook, so a red build
never reaches production. `autoDeploy` is `false` in `render.yaml` precisely so
that Render does not deploy behind the workflow's back.

To wire deploy correlation, add `INCIDENT_ENGINE_URL` and
`INCIDENT_ENGINE_DEPLOY_SECRET` to the repositories you deploy *from*, and drop in
[`examples/github-actions/deploy-notify.yml`](examples/github-actions/deploy-notify.yml).

## Step 8 — prove the alerts work

An alerting system nobody has tested is a hypothesis.

1. **Kill the service.** In Render, suspend the service (or delete the
   `DEADMAN_PING_URL` env var and watch the check go late). Within the grace
   period, healthchecks.io should email you. Unsuspend.
2. **Force a deploy failure.** Run the deploy workflow with the deploy step
   forced to fail. Within seconds, an incident should appear in the war room with
   the commit SHA and a link to the run.
3. **Trip the rate limiter.**
   ```bash
   for i in $(seq 1 700); do curl -s -o /dev/null -w "%{http_code}\n" \
     -H "X-API-Key: $KEY" https://your-service.onrender.com/api/v1/monitors; done | sort | uniq -c
   ```
   You should see 200s, then 429s with `Retry-After`. The anonymous limit is lower
   (300/min per address) and the API limit is 600/min per key.

## Step 9 — the restore drill

Run this against the real database, or against a Neon branch, before you need it.

```bash
# A Neon branch is a copy-on-write clone, so this is fast and free.
# In the Neon console: Branches → New branch → from a point in time.
export DATABASE_URL="postgresql+asyncpg://…main…"
export BRANCH_URL="postgresql+asyncpg://…branch…"

python scripts/backup_restore_drill.py \
  --source-url "$DATABASE_URL" --target-url "$BRANCH_URL"
```

It compares per-table row counts **and** an md5 checksum of every row in the
tables that matter (incidents, deploys, monitors, the check series), so it catches
content drift that counts alone would miss. Exit code 0 means the restore verified.

Locally, with no accounts at all:

```bash
make drill      # starts PostgreSQL, seeds it, dumps, restores, verifies
```

Verified output from that local run:

```
  ok   check_results              3556 rows
  ok   incidents                     4 rows
  ok   deploys                       2 rows
  ...
  content checksums (md5 over every row, order-independent):
  ok   check_results          90e5a09038fe30d6b6eb4da4fe63e6b7
RESTORE DRILL PASSED — the dump restored and the content matches
```

## Step 10 — the first seven days

The milestone's acceptance criterion is "up for 7 days unattended". What to watch,
and what each signal means:

| Signal | Where | What it means |
| --- | --- | --- |
| `/api/v1/ops/health` returns 200 | your uptime monitor | database reachable **and** worker alive |
| healthchecks.io shows green | step 3 | the worker is pinging on schedule |
| Neon compute-hours climbing | Neon dashboard | normal; it is the free allowance being used |
| Upstash command count | Upstash dashboard | rate-limit INCR/EXPIRE pairs per request |
| A component on the status page turns red | the status page itself | the probe saw a real failure |

Cost traps to avoid, in order of how easily they are tripped:

- **Render free instances spin down.** Without the step-4 keep-alive you get cold
  starts, and the worker stops probing while asleep.
- **Neon compute auto-suspends** after 5 minutes idle and resumes in ~500ms. Fine
  for this workload; the keep-alive polling every 5 minutes keeps it mostly warm
  anyway.
- **Upstash charges per command.** Rate limiting costs ~2 commands per request.
  If you approach 500K/month, raise `RATE_LIMIT_WINDOW_SECONDS` rather than
  removing the limit.
- **Do not add a second Render service on the free plan.** Background workers are
  a paid feature; the second service would sit at "unavailable" while still
  counting against your account.

---

## What is verified, and what is not

**Verified locally (and by the test suite):**

- **The image builds and runs.** `docker build` produces a 300 MB image that runs
  as uid 1001 and contains `/app/web/dist` — the exact assertion CI runs in the
  `image` job. Confirmed in a container: `/` serves the SPA (`text/html`,
  `Cache-Control: no-cache`), `/assets/index-*.js` serves with
  `public, max-age=31536000, immutable`, and an unknown `/api/...` path is a JSON
  404 rather than the app.
- **Migrations run at boot** through the entrypoint with `RUN_MIGRATIONS=1`:
  0003 → 0004 → 0005 → 0006, partitions created, then uvicorn starts.
- **The SSE stream is not compressed** even when the client asks for gzip
  (`text/event-stream`, chunked, no `content-encoding`) — the bug that would break
  replay silently.
- **Rate limiting** in a container with a tight limit: `200 200 200 200 429 429`,
  then `retry-after` and `x-ratelimit-limit/remaining/reset` headers with the JSON
  detail body. Exempt health/stream paths are not counted, and the limiter fails
  open when Redis is unreachable.
- **The request size cap**: 413 before parsing.
- **Worker liveness**: `/api/v1/ops/health` returned **503** with a fresh database
  and no worker (`"worker":{"healthy":false,"count":0}`), then **200** with
  `"count":1` once the worker loop ran. `python -m incident_engine.cli health`
  exited 1 with no heartbeat and 0 with one — which is what the worker container's
  healthcheck now runs.
- **The embedded free-tier topology**, end to end in one container with
  `EMBEDDED_WORKER=true`: the worker started inside the API process, a monitor
  created through the API was probed and showed **up**, a failing monitor opened a
  real incident, and the liveness endpoint stayed 200.
- **The four-service compose stack** (`postgres`, `redis`, `api`, `worker`) comes up
  with all four healthy, including the worker on its new heartbeat-based
  healthcheck.
- **The dead-man's switch**: throttled, never raises, no retry storm when upstream
  hangs.
- **The backup/restore drill**, end to end, with content checksums.

**Not verified, because it needs your accounts:**

- That Neon's pooled connection string works with asyncpg through PgBouncer.
- That Upstash accepts the pipeline the limiter uses, and its latency from Render.
- That Render's blueprint parses and the free instance builds in its time limit.
- That the keep-alive actually prevents spin-down on the free plan.
- Anything about a seven-day unattended run: that is measured, not asserted.

## Two things that bit me, so they can bite you too

**A stale image looks exactly like a broken migration.** `docker compose up -d`
reuses the image it built last time; after pulling a change that adds a migration,
the container fails with `Can't locate revision identified by '0006'` while the
database is *ahead* of the code. Always `docker compose up -d --build` after
pulling.

**A monitor URL is resolved from wherever the probe runs.** A monitor pointing at
`http://127.0.0.1:8000/healthz` is perfect for the API process probing itself and
meaningless from a separate worker container, where `127.0.0.1` is the worker. The
probe correctly recorded a connection failure rather than a false success — but the
fix is the monitor's URL (use the service name inside a compose network, the public
hostname in production), not the probe.
