"""M8 hardening: per-caller rate limiting, its fail-open policy, and its headers."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from incident_engine.services.rate_limit import (
    EXEMPT_PATHS,
    InProcessRateLimiter,
    bucket_for,
    client_ip,
    should_limit,
)


def make_request(
    path: str = "/api/v1/monitors",
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    client: tuple[str, int] | None = ("203.0.113.7", 1234),
) -> Request:
    raw_headers = [
        (name.lower().encode(), value.encode()) for name, value in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": raw_headers,
        "query_string": b"",
        "client": client,
    }
    return Request(scope)


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ── the limiter itself ──────────────────────────────────────────────────────


async def test_allows_up_to_the_limit_then_refuses() -> None:
    limiter = InProcessRateLimiter(clock=FakeClock())

    for index in range(5):
        decision = await limiter.hit("key:abc", limit=5, window_seconds=60)
        assert decision.allowed, f"request {index + 1} of 5 must be allowed"
        assert decision.remaining == 4 - index

    refused = await limiter.hit("key:abc", limit=5, window_seconds=60)
    assert refused.allowed is False
    assert refused.remaining == 0


async def test_buckets_are_independent() -> None:
    """One noisy key must not exhaust another's allowance."""
    limiter = InProcessRateLimiter(clock=FakeClock())

    for _ in range(5):
        await limiter.hit("key:noisy", limit=5, window_seconds=60)

    assert (await limiter.hit("key:noisy", limit=5, window_seconds=60)).allowed is False
    assert (await limiter.hit("key:quiet", limit=5, window_seconds=60)).allowed is True


async def test_the_window_resets() -> None:
    clock = FakeClock(start=1_000.0)
    limiter = InProcessRateLimiter(clock=clock)

    for _ in range(3):
        assert (await limiter.hit("key:abc", limit=3, window_seconds=60)).allowed
    assert (await limiter.hit("key:abc", limit=3, window_seconds=60)).allowed is False

    clock.advance(60)
    assert (await limiter.hit("key:abc", limit=3, window_seconds=60)).allowed is True


async def test_reset_after_counts_down_within_the_window() -> None:
    clock = FakeClock(start=1_000.0)  # window 16 runs 960 → 1020
    limiter = InProcessRateLimiter(clock=clock)

    first = await limiter.hit("key:abc", limit=10, window_seconds=60)
    assert first.reset_after == 20

    clock.advance(10)  # still inside window 16
    later = await limiter.hit("key:abc", limit=10, window_seconds=60)
    assert later.reset_after == 10
    assert later.remaining == 8, "the count carries over inside a window"


async def test_crossing_a_window_boundary_starts_a_fresh_allowance() -> None:
    """The documented cost of a fixed window: the reset is a cliff, not a slope."""
    clock = FakeClock(start=1_000.0)
    limiter = InProcessRateLimiter(clock=clock)

    for _ in range(3):
        await limiter.hit("key:abc", limit=3, window_seconds=60)
    assert (await limiter.hit("key:abc", limit=3, window_seconds=60)).allowed is False

    clock.advance(20)  # 1020 is the first instant of window 17
    reset = await limiter.hit("key:abc", limit=3, window_seconds=60)
    assert reset.allowed is True
    assert reset.remaining == 2, "a new window starts with a full allowance"
    assert reset.reset_after == 60


async def test_old_windows_are_evicted_so_memory_is_bounded() -> None:
    clock = FakeClock(start=0.0)
    limiter = InProcessRateLimiter(clock=clock)

    for index in range(10_050):
        await limiter.hit(f"ip:10.0.0.{index}", limit=1, window_seconds=60)

    # 10k+ distinct callers in one window, then a new one: the eviction pass runs
    # and the map cannot grow without bound.
    clock.advance(60)
    await limiter.hit("ip:10.9.9.9", limit=1, window_seconds=60)
    assert len(limiter._counters) < 10_050


# ── identity ────────────────────────────────────────────────────────────────


def test_api_keys_are_bucketed_by_digest_not_by_credential() -> None:
    request = make_request(headers={"X-API-Key": "ie_supersecretvalue"})
    bucket = bucket_for(request, trust_proxy_headers=False)

    assert bucket.startswith("key:")
    assert "ie_supersecretvalue" not in bucket, "the limiter must never store the credential"


def test_different_keys_get_different_buckets() -> None:
    first = bucket_for(make_request(headers={"X-API-Key": "ie_aaaa"}), trust_proxy_headers=False)
    second = bucket_for(make_request(headers={"X-API-Key": "ie_bbbb"}), trust_proxy_headers=False)
    assert first != second


def test_anonymous_callers_are_bucketed_by_address() -> None:
    request = make_request(client=("198.51.100.4", 999))
    assert bucket_for(request, trust_proxy_headers=False) == "ip:198.51.100.4"


def test_forwarded_headers_are_ignored_unless_opted_in() -> None:
    """Otherwise anyone can pick their own bucket and never be limited."""
    request = make_request(headers={"X-Forwarded-For": "1.2.3.4"}, client=("198.51.100.4", 999))
    assert client_ip(request, trust_proxy_headers=False) == "198.51.100.4"
    assert client_ip(request, trust_proxy_headers=True) == "1.2.3.4"


def test_forwarded_headers_use_the_last_hop_when_trusted() -> None:
    """The rightmost entry is the one our proxy appended.

    A caller can prepend to X-Forwarded-For, so the leftmost value is
    attacker-controlled; the last value is written by infrastructure we control.
    """
    request = make_request(headers={"X-Forwarded-For": "1.2.3.4 (spoofed), 10.0.0.1, 203.0.113.9"})
    assert client_ip(request, trust_proxy_headers=True) == "203.0.113.9"


def test_a_spoofed_prefix_cannot_change_the_bucket() -> None:
    honest = make_request(headers={"X-Forwarded-For": "203.0.113.9"})
    spoofed = make_request(headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})

    assert client_ip(honest, trust_proxy_headers=True) == client_ip(
        spoofed, trust_proxy_headers=True
    )


# ── what is counted ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", sorted(EXEMPT_PATHS))
def test_streaming_endpoints_are_not_counted(path: str) -> None:
    assert should_limit(make_request(path)) is False


def test_static_assets_and_pages_are_not_counted() -> None:
    for path in ("/", "/index.html", "/assets/index-abc.js", "/favicon.svg"):
        assert should_limit(make_request(path)) is False


def test_api_paths_are_counted() -> None:
    for path in ("/api/v1/public/status", "/api/v1/monitors", "/api/v1/checks"):
        assert should_limit(make_request(path)) is True


def test_cors_preflight_is_never_refused() -> None:
    """A browser that cannot preflight cannot send the real request either."""
    assert should_limit(make_request("/api/v1/monitors", method="OPTIONS")) is False


def test_decision_headers_include_retry_after_only_when_refused() -> None:
    from incident_engine.services.rate_limit import RateLimitDecision

    allowed = RateLimitDecision(allowed=True, limit=10, remaining=9, reset_after=42)
    refused = RateLimitDecision(allowed=False, limit=10, remaining=0, reset_after=42)

    assert allowed.headers["X-RateLimit-Remaining"] == "9"
    assert "Retry-After" not in allowed.headers
    assert refused.headers["Retry-After"] == "42"


# ── the HTTP surface ────────────────────────────────────────────────────────


@pytest.fixture()
def tight_limits(monkeypatch: pytest.MonkeyPatch):
    """Shrink the limits so the middleware can be exercised in a few requests."""
    from incident_engine.config import get_settings
    from incident_engine.services import rate_limit

    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_backend", "memory")
    monkeypatch.setattr(settings, "rate_limit_requests", 3)
    monkeypatch.setattr(settings, "rate_limit_public_requests", 2)
    monkeypatch.setattr(rate_limit, "_limiter", rate_limit.InProcessRateLimiter())
    yield
    monkeypatch.setattr(rate_limit, "_limiter", None)


@pytest.mark.integration
async def test_the_api_refuses_with_429_and_headers(client, api_key, tight_limits) -> None:
    from tests.conftest import auth

    headers = auth(api_key)
    for _ in range(3):
        response = await client.get("/api/v1/monitors", headers=headers)
        assert response.status_code == 200, response.text

    refused = await client.get("/api/v1/monitors", headers=headers)
    assert refused.status_code == 429
    assert refused.json()["detail"]
    assert int(refused.headers["Retry-After"]) >= 1
    assert refused.headers["X-RateLimit-Limit"] == "3"


@pytest.mark.integration
async def test_successful_responses_advertise_the_remaining_allowance(
    client, api_key, tight_limits
) -> None:
    from tests.conftest import auth

    response = await client.get("/api/v1/monitors", headers=auth(api_key))
    assert response.status_code == 200
    assert response.headers["X-RateLimit-Remaining"] == "2"


@pytest.mark.integration
async def test_public_endpoints_are_limited_by_address(client, tight_limits) -> None:
    for _ in range(2):
        assert (await client.get("/api/v1/public/status")).status_code == 200

    refused = await client.get("/api/v1/public/status")
    assert refused.status_code == 429


@pytest.mark.integration
async def test_health_checks_are_never_rate_limited(client, tight_limits) -> None:
    """A platform health check that gets a 429 will restart a healthy service."""
    for _ in range(10):
        assert (await client.get("/healthz")).status_code == 200


@pytest.mark.integration
async def test_a_broken_limiter_fails_open(
    client, api_key, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redis down must not take the status page down with it."""
    from incident_engine.config import get_settings
    from incident_engine.services import rate_limit
    from tests.conftest import auth

    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)

    class Exploding:
        async def hit(self, *args: object, **kwargs: object) -> object:
            raise ConnectionError("redis is gone")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(rate_limit, "_limiter", Exploding())
    try:
        response = await client.get("/api/v1/monitors", headers=auth(api_key))
        assert response.status_code == 200, "a failing limiter must not refuse traffic"
    finally:
        monkeypatch.setattr(rate_limit, "_limiter", None)


# ── request size cap ────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_an_oversized_request_is_rejected_before_it_is_parsed(
    client, api_key, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of protecting a free tier: drop huge bodies cheaply.

    Rejected on Content-Length, before Pydantic sees the payload, so a 50 MB
    upload costs one header read rather than a full parse.
    """
    from incident_engine.config import get_settings
    from tests.conftest import auth

    monkeypatch.setattr(get_settings(), "max_request_bytes", 5_000)

    oversized = {
        "checks": [
            {
                "monitor_id": "00000000-0000-0000-0000-000000000000",
                "vantage": "v1",
                "checked_at": "2026-12-08T00:00:00Z",
                "ok": True,
                "status_code": 200,
                "latency_ms": 1,
                "error_class": "x" * 40,
            }
            for _ in range(200)
        ]
    }
    response = await client.post("/api/v1/checks", json=oversized, headers=auth(api_key))

    assert response.status_code == 413, response.text
    assert "too large" in response.json()["detail"]


@pytest.mark.integration
async def test_a_reasonable_request_is_not_rejected(client, api_key: str) -> None:
    from tests.conftest import auth, check_payload, create_monitor

    monitor = await create_monitor(client, api_key, name="size-ok")
    response = await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=True)]},
        headers=auth(api_key),
    )
    assert response.status_code == 202, response.text
