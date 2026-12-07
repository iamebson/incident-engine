"""Pydantic request/response models — the HTTP contract.

Validation lives here rather than in the routes so that the same rules apply to
the API, the CLI, and the tests. Anything that would be a 500 later is rejected
at the boundary as a 422 now.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Bucket = Literal["raw", "1m", "5m", "1h", "1d"]

# Bucket -> the `date_bin` interval used to group samples. `date_bin` handles
# arbitrary intervals uniformly (unlike date_trunc, which cannot express "5 min"),
# so one code path covers every bucket.
BUCKET_INTERVAL: dict[str, str | None] = {
    "raw": None,
    "1m": "1 minute",
    "5m": "5 minutes",
    "1h": "1 hour",
    "1d": "1 day",
}

# Fixed origin for date_bin, so buckets align to the same boundaries on every
# request (and across time zones).
BUCKET_ORIGIN = "2000-01-01T00:00:00+00:00"

Vantage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


def _require_aware(value: datetime, field: str) -> datetime:
    """Reject naive datetimes.

    A naive timestamp silently means "whatever the server's local zone is",
    which for a time-series product is a data-corruption bug waiting to happen.
    """
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{field} must be timezone-aware (e.g. '2026-11-30T08:00:00Z')")
    return value.astimezone(UTC)


def _validate_http_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("url must use the http or https scheme")
    if not parsed.netloc:
        raise ValueError("url must include a host")
    return value


# ─────────────────────────────── ingest ───────────────────────────────


class CheckIn(BaseModel):
    """A single probe result, as reported by a vantage point."""

    model_config = ConfigDict(extra="forbid")

    monitor_id: uuid.UUID
    vantage: Vantage = "local"
    checked_at: datetime
    ok: bool
    status_code: int | None = Field(default=None, ge=100, le=599)
    latency_ms: int | None = Field(default=None, ge=0, le=3_600_000)
    error_class: str | None = Field(default=None, max_length=120)

    @field_validator("checked_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "checked_at")

    @model_validator(mode="after")
    def _failure_has_a_cause(self) -> CheckIn:
        if not self.ok and self.status_code is None and self.error_class is None:
            raise ValueError(
                "a failed check must report either status_code or error_class, "
                "otherwise the incident timeline has no diagnostic value"
            )
        return self


class CheckBatchIn(BaseModel):
    """A batch of probe results from one vantage point."""

    model_config = ConfigDict(extra="forbid")

    checks: list[CheckIn] = Field(min_length=1, max_length=500)


class RejectedCheck(BaseModel):
    index: int
    reason: str


class IngestResult(BaseModel):
    accepted: int
    duplicates: int
    rejected: list[RejectedCheck] = Field(default_factory=list)
    replayed: bool = False


# ─────────────────────────────── monitors ───────────────────────────────


class MonitorBase(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    url: str
    method: Literal["GET", "HEAD", "POST"] = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    expected_status: int = Field(default=200, ge=100, le=599)
    interval_seconds: int = Field(default=60, ge=10, le=86_400)
    timeout_ms: int = Field(default=5_000, ge=100, le=60_000)
    consecutive_failures_to_open: int = Field(default=3, ge=1, le=50)
    consecutive_successes_to_close: int = Field(default=2, ge=1, le=50)
    min_dwell_seconds: int = Field(default=60, ge=0, le=86_400)
    # Independent vantage points that must agree before this monitor is DOWN.
    # 1 reproduces single-vantage behaviour.
    quorum_required: int = Field(default=1, ge=1, le=10)
    is_public: bool = True
    is_active: bool = True

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        return _validate_http_url(value)


class MonitorCreate(MonitorBase):
    model_config = ConfigDict(extra="forbid")


class MonitorUpdate(BaseModel):
    """PATCH semantics: only the provided fields change."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    url: str | None = None
    method: Literal["GET", "HEAD", "POST"] | None = None
    headers: dict[str, str] | None = None
    expected_status: int | None = Field(default=None, ge=100, le=599)
    interval_seconds: int | None = Field(default=None, ge=10, le=86_400)
    timeout_ms: int | None = Field(default=None, ge=100, le=60_000)
    consecutive_failures_to_open: int | None = Field(default=None, ge=1, le=50)
    consecutive_successes_to_close: int | None = Field(default=None, ge=1, le=50)
    min_dwell_seconds: int | None = Field(default=None, ge=0, le=86_400)
    quorum_required: int | None = Field(default=None, ge=1, le=10)
    is_public: bool | None = None
    is_active: bool | None = None

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str | None) -> str | None:
        return _validate_http_url(value) if value is not None else None


class MonitorStateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    monitor_id: uuid.UUID
    current_status: str
    consecutive_failures: int
    consecutive_successes: int
    last_check_at: datetime | None
    next_run_at: datetime
    updated_at: datetime


class MonitorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    org_id: uuid.UUID | None
    name: str
    url: str
    method: str
    headers: dict[str, Any]
    expected_status: int
    interval_seconds: int
    timeout_ms: int
    consecutive_failures_to_open: int
    consecutive_successes_to_close: int
    min_dwell_seconds: int
    quorum_required: int
    is_public: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


class MonitorWithState(MonitorOut):
    state: MonitorStateOut


# ─────────────────────────────── time series ───────────────────────────────


class SeriesPoint(BaseModel):
    ts: datetime
    total: int
    ok_count: int
    uptime_pct: float
    avg_latency_ms: float | None
    p95_latency_ms: float | None


class SeriesSummary(BaseModel):
    total: int
    ok_count: int
    uptime_pct: float
    avg_latency_ms: float | None
    p95_latency_ms: float | None


class SeriesOut(BaseModel):
    monitor_id: uuid.UUID
    bucket: Bucket
    window_start: datetime
    window_end: datetime
    points: list[SeriesPoint]
    summary: SeriesSummary


# ─────────────────────────────── public status ───────────────────────────────


class PublicMonitorStatus(BaseModel):
    id: uuid.UUID
    name: str
    url: str
    status: str
    uptime_90d_pct: float | None
    last_check_at: datetime | None


class PublicStatusOut(BaseModel):
    generated_at: datetime
    overall_status: str
    monitors: list[PublicMonitorStatus]
    active_incidents: list[PublicIncident] = Field(default_factory=list)


# ─────────────────────────────── API keys ───────────────────────────────


class ApiKeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    is_active: bool
    created_at: datetime


class ApiKeyCreated(ApiKeyOut):
    """Returned exactly once at creation. `api_key` is never retrievable again."""

    api_key: str


class ErrorBody(BaseModel):
    detail: str


# ─────────────────────────────── incidents ───────────────────────────────

IncidentStatus = Literal["investigating", "identified", "monitoring", "resolved"]
IncidentSeverity = Literal["minor", "major", "critical"]


class IncidentUpdateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: uuid.UUID
    status: str
    body: str
    author: str
    is_public: bool
    created_at: datetime


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    org_id: uuid.UUID | None
    monitor_id: uuid.UUID | None
    title: str
    severity: str
    status: str
    impact: str | None
    is_public: bool
    is_flapping: bool
    opened_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    created_by: str
    created_at: datetime
    updated_at: datetime


class IncidentWithUpdates(IncidentOut):
    updates: list[IncidentUpdateOut] = Field(default_factory=list)
    # Deploys correlated with this incident: ones that caused it, and ones that
    # happened while it was open — which is usually the first thing an engineer
    # wants to know.
    deploys: list[DeployOut] = Field(default_factory=list)


class IncidentCreate(BaseModel):
    """A manually declared incident. `monitor_id` may be omitted."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=300)
    severity: IncidentSeverity = "major"
    status: IncidentStatus = "investigating"
    impact: str | None = Field(default=None, max_length=2_000)
    monitor_id: uuid.UUID | None = None
    is_public: bool = True
    body: str = Field(default="Incident declared.", min_length=1, max_length=5_000)


class IncidentUpdateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: IncidentStatus
    body: str = Field(min_length=1, max_length=5_000)
    is_public: bool = True


class PublicIncident(BaseModel):
    """What anonymous visitors see: no internal ids beyond the incident itself."""

    id: uuid.UUID
    title: str
    severity: str
    status: str
    impact: str | None
    opened_at: datetime
    resolved_at: datetime | None
    monitor_name: str | None


class PublicIncidentUpdate(BaseModel):
    """A timeline entry that was posted publicly.

    `author` is deliberately absent: it carries an internal key prefix, and a
    status page has no business publishing which key wrote an update.
    """

    id: int
    status: str
    body: str
    created_at: datetime


class PublicIncidentDetail(PublicIncident):
    updates: list[PublicIncidentUpdate] = Field(default_factory=list)


class PublicUptimeDay(BaseModel):
    """One bar on the status page. `uptime_pct` is null for a day with no data.

    Null is not the same as 100%: a day before a monitor existed, or one where the
    only vantage was offline, has no evidence. Rendering it as full green would be
    the same lie as rendering it as red.
    """

    date: date
    total: int
    ok_count: int
    uptime_pct: float | None


class PublicUptimeOut(BaseModel):
    monitor_id: uuid.UUID
    days: int
    window_start: date
    window_end: date
    uptime_pct: float | None
    series: list[PublicUptimeDay]


# ─────────────────────────────── deploys (M7) ───────────────────────────────

DeployStatus = Literal["started", "succeeded", "failed", "cancelled"]


class DeployIn(BaseModel):
    """A deployment event, as posted by a CI workflow.

    Deliberately close to what GitHub Actions already knows, so the workflow is a
    `curl` with a handful of `${{ }}` substitutions rather than a mapping layer.
    """

    model_config = ConfigDict(extra="forbid")

    repo: str = Field(min_length=1, max_length=200)
    # Defaults to the repo name; a monorepo sets it per service.
    service: str | None = Field(default=None, max_length=200)
    environment: str = Field(default="production", min_length=1, max_length=80)
    sha: str = Field(min_length=7, max_length=64)
    ref: str | None = Field(default=None, max_length=200)
    status: DeployStatus
    actor: str | None = Field(default=None, max_length=120)
    workflow: str | None = Field(default=None, max_length=200)
    run_id: str | None = Field(default=None, max_length=64)
    run_url: str | None = None
    monitor_id: uuid.UUID | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @field_validator("run_url")
    @classmethod
    def _check_run_url(cls, value: str | None) -> str | None:
        return None if value is None else _validate_http_url(value)

    @field_validator("started_at", "finished_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _require_aware(value, "timestamp")

    @model_validator(mode="after")
    def _finished_after_started(self) -> DeployIn:
        if self.started_at and self.finished_at and self.finished_at < self.started_at:
            raise ValueError("finished_at must not be before started_at")
        return self


class DeployOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repo: str
    service: str
    environment: str
    sha: str
    ref: str | None
    status: str
    actor: str | None
    workflow: str | None
    run_id: str
    run_url: str | None
    monitor_id: uuid.UUID | None
    incident_id: uuid.UUID | None
    started_at: datetime | None
    finished_at: datetime | None
    duration_seconds: int | None
    created_at: datetime


class DeployIngestResult(BaseModel):
    """What the caller gets back: useful for a workflow log, not just 204."""

    deploy: DeployOut
    # False when this run_id already existed — the workflow may post "started"
    # and then "succeeded" for the same deploy.
    created: bool
    incident_id: uuid.UUID | None
    # True only when *this* call opened an incident.
    incident_opened: bool


# ─────────────────────────────── alerting ───────────────────────────────

ChannelKind = Literal["slack", "discord", "webhook", "email"]


class AlertChannelCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    kind: ChannelKind
    config: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _config_matches_kind(self) -> AlertChannelCreate:
        required: dict[str, tuple[str, ...]] = {
            "slack": ("webhook_url",),
            "discord": ("webhook_url",),
            "webhook": ("url",),
            "email": ("endpoint", "to"),
        }
        missing = [key for key in required[self.kind] if not self.config.get(key)]
        if missing:
            raise ValueError(f"a {self.kind} channel requires config key(s): {', '.join(missing)}")
        return self


class AlertChannelOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: str
    is_active: bool
    created_at: datetime
    # `config` is deliberately absent from the response: it holds webhook URLs and
    # signing secrets, and echoing secrets back on every list is how they leak.


class EscalationStepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: uuid.UUID
    delay_seconds: int = Field(default=0, ge=0, le=86_400)


class EscalationPolicyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    monitor_id: uuid.UUID | None = None
    steps: list[EscalationStepIn] = Field(min_length=1, max_length=20)


class EscalationStepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    step_index: int
    delay_seconds: int
    channel_id: uuid.UUID


class EscalationPolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    monitor_id: uuid.UUID | None
    is_active: bool
    steps: list[EscalationStepOut] = Field(default_factory=list)


class AlertDeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: uuid.UUID
    channel_id: uuid.UUID
    step_index: int
    status: str
    attempts: int
    due_at: datetime
    sent_at: datetime | None
    last_error: str | None
