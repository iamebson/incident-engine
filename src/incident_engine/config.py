"""Application configuration.

Twelve-factor: everything is injected by environment. `.env` is read for local
development only; in a container (and later in ECS) the variables come from the
task definition and Secrets Manager.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_DEV_PEPPER = "dev-only-pepper-change-me-in-production"

Environment = Literal["local", "test", "staging", "production"]


class Settings(BaseSettings):
    """Runtime settings, sourced from environment variables (case-insensitive)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Secrets should never be echoed back in a validation error message.
        hide_input_in_errors=True,
    )

    environment: Environment = "local"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://incident:incident@127.0.0.1:5432/incident_engine"
    redis_url: str = "redis://127.0.0.1:6379/0"

    # Pepper for API-key HMACs. Rotating it invalidates every existing key.
    api_key_pepper: str = DEFAULT_DEV_PEPPER

    # Connection pool. The free-tier database (Neon) has a hard connection cap,
    # so keep these modest — see PLAN.md section 3.5 step 9 (RDS Proxy on AWS).
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_recycle_seconds: int = 1800
    db_echo: bool = False

    # Ingest guardrails.
    max_checks_per_batch: int = 500
    # Rejected with 413 before the body is parsed, so an oversized upload costs
    # one read rather than a Pydantic pass over it.
    max_request_bytes: int = 1_000_000
    idempotency_ttl_hours: int = 24

    # ── Rate limiting (M8) ───────────────────────────────────────────────────
    rate_limit_enabled: bool = True
    # "memory" is correct for one replica; "redis" shares the window across them.
    # The free-tier deployment sets this to redis alongside the backplane.
    rate_limit_backend: Literal["memory", "redis"] = "memory"
    rate_limit_requests: int = 600
    # Anonymous callers are bucketed by address and allowed less, because a
    # single address can be a whole NAT.
    rate_limit_public_requests: int = 300
    rate_limit_window_seconds: int = 60
    # Off by default: X-Forwarded-For is client-supplied unless a proxy overwrites
    # it, so trusting it lets anyone choose their own bucket. Turn on only behind
    # a proxy that sets it (Render, Cloudflare).
    trust_proxy_headers: bool = False

    # ── Worker / scheduler (M2) ──────────────────────────────────────────────
    # Identity used to hold leases. Defaults to host:pid at runtime so two
    # workers on one host are still distinguishable in the database.
    worker_owner: str | None = None
    # The vantage name stamped on samples this worker produces. Distinct from
    # the CI/edge vantages so the multi-vantage quorum in M3 can weigh them
    # independently.
    worker_vantage: str = "server"
    # How many probes may be in flight at once (across all monitors).
    worker_concurrency: int = 8
    # How many due monitors one claim round may take. Bounds the transaction.
    claim_batch_size: int = 20
    # Added to a monitor's timeout to derive its lease. A lease must always
    # outlive the work it protects, or another worker reclaims a monitor that is
    # still being probed and records the result twice.
    lease_grace_seconds: int = 10
    # Execution-failure retries (NOT probe failures — see ADR 0005).
    probe_max_attempts: int = 3
    backoff_base_seconds: float = 2.0
    backoff_cap_seconds: float = 300.0
    # How long a monitor is parked after exhausting its retries, so a persistent
    # misconfiguration does not produce a dead letter every interval.
    dead_letter_park_seconds: int = 3600
    # Idle sleep when nothing is due.
    worker_idle_sleep_seconds: float = 2.0
    # How often a worker records that it is alive. Cheap: one upsert per interval.
    worker_heartbeat_seconds: float = 30.0
    # How old the newest heartbeat may be before `/api/v1/ops/health` reports the
    # service degraded. Generous by default: a worker restarting after a deploy
    # must not page anyone.
    worker_stale_after_seconds: int = 120

    # ── Dead-man's switch (M8) ───────────────────────────────────────────────
    # An external endpoint (healthchecks.io or similar) that expects a ping. If
    # this service dies, the pings stop and *that* service alerts — which is the
    # only way a monitor inside the monitored thing can ever be trusted.
    deadman_ping_url: str | None = None
    deadman_ping_seconds: float = 60.0

    # ── Deployment topology (M8) ─────────────────────────────────────────────
    # Run the worker loop inside the API process. Needed because the free tier has
    # no background workers: one always-on web service must do both jobs, or
    # nothing is ever probed. On any paid plan, run them as separate services and
    # leave this off — a probe that blocks the API's event loop is a bad trade
    # when you can afford not to make it.
    embedded_worker: bool = False

    # ── Incidents (M3) ───────────────────────────────────────────────────────
    # A monitor opening this many incidents within the window is marked flapping
    # on the new one, so the timeline can say so instead of looking like bad luck.
    flap_window_hours: int = 24
    flap_threshold: int = 5
    # How many outbox rows one relay pass publishes.
    outbox_batch_size: int = 100

    # ── Real-time (M4) ───────────────────────────────────────────────────────
    # "memory" works for a single replica. "redis" is required for more than one,
    # because an in-process hub cannot fan out to a subscriber connected to a
    # different process.
    realtime_backplane: Literal["memory", "redis"] = "memory"
    # Comment frames keep proxies and load balancers from reaping idle streams.
    sse_heartbeat_seconds: float = 15.0
    # How many past events to replay on reconnect (bounded for obvious reasons).
    sse_replay_limit: int = 500
    # Per-subscriber buffer. A subscriber slower than this is dropped and told to
    # resynchronise; it rejoins with Last-Event-ID and replay fills the gap.
    sse_subscriber_queue_size: int = 256

    # ── Alerting (M5) ────────────────────────────────────────────────────────
    alert_timeout_seconds: float = 10.0
    # Attempts includes the first try, so 4 means "initial + 3 retries".
    alert_max_attempts: int = 4
    alert_dispatch_batch_size: int = 20
    # A delivery is reserved for this long while it is being sent. If the
    # dispatcher dies mid-send, the row becomes claimable again after this.
    alert_claim_seconds: int = 60
    # Delays between alert retries, in seconds, indexed by attempt.
    alert_backoff_seconds: float = 5.0
    alert_backoff_cap_seconds: float = 300.0

    # ── Deploy correlation (M7) ──────────────────────────────────────────────
    # Shared secret for deploy webhooks. Set it and a deploy POST must be signed —
    # either the timestamped form this project documents, or GitHub's
    # `X-Hub-Signature-256`. Left unset, an `ingest`-scoped API key is the only way
    # in, which is fine for a workflow that already has the key.
    deploy_webhook_secret: str | None = None
    # How much clock skew a signed request may have before it is refused. This is
    # replay protection: without it, a captured request is valid forever.
    deploy_signature_tolerance_seconds: int = 300
    # A failed deploy opens an incident. On by default — correlation that does not
    # page anyone is a dashboard, not an incident tool.
    deploy_failure_opens_incident: bool = True
    # Auto-opened incidents start internal. Publishing an outage to customers is a
    # decision for a human, not for a CI pipeline.
    deploy_incident_is_public: bool = False
    deploy_failure_severity: Literal["minor", "major", "critical"] = "major"

    # CORS: only needed when the frontend is developed on its own origin
    # (`npm run dev`, port 5173). In production FastAPI serves the built bundle
    # itself, so the browser sees one origin and no preflight is involved.
    # `NoDecode` stops pydantic-settings from JSON-decoding the raw environment
    # value before our validator sees it, which is what allows the friendlier
    # `CORS_ORIGINS=https://a.com,https://b.com` form.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )

    # Built frontend to serve at `/`. Left unset, the app looks for `web/dist`
    # next to the checkout and serves nothing when it is absent — so a bare
    # container without a frontend build still starts and serves the API.
    frontend_dir: str | None = None

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        """Accept a JSON list, a comma-separated string, or a real list."""
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value

    @field_validator("log_level")
    @classmethod
    def _upper_log_level(cls, value: str) -> str:
        return value.upper()

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def validate_for_runtime(self) -> None:
        """Cross-field checks that must fail closed in a real deployment."""
        if self.is_production and self.api_key_pepper == DEFAULT_DEV_PEPPER:
            raise RuntimeError(
                "API_KEY_PEPPER is still the development default. Generate one with "
                '`python -c "import secrets; print(secrets.token_urlsafe(48))"` '
                "and set it in the environment before running in production."
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor. Call `get_settings.cache_clear()` in tests."""
    return Settings()
