"""Per-caller rate limiting: protects the free tier, and fails open.

Three decisions worth defending.

**A fixed window, not a sliding log.** Two commands (`INCR`, `EXPIRE`) and bounded
memory per bucket. A sliding window or token bucket is more precise and needs
either a sorted set per caller or a Lua script — more state on the smallest Redis
tier we plan to use. The cost is honest and documented: a caller can burst up to
twice the limit across a window boundary.

**Identity is the presented credential, hashed, or the client address.** Hashing
means the limiter never stores a credential, and it works *before* authentication
without a database round trip — so an attacker cannot make us do an indexed key
lookup per request either way.

**Fail open.** If Redis is unreachable the limit is not applied and the request
proceeds. Refusing traffic would take the status page down while it reports that
everything is up, which is a worse failure than an unthrottled client. The limit
exists to stop a runaway loop from exhausting a free tier, not to stop a
determined attacker; that is what the API key is for.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from fastapi import Request, status
from fastapi.responses import JSONResponse

from incident_engine.config import get_settings
from incident_engine.security import hash_api_key

log = structlog.get_logger("incident_engine.rate_limit")

# Paths never counted. Only `/api/` is limited, so this is just the API subset
# that must not be refused: a status page that cannot open its live stream is a
# broken status page, and a websocket costs one increment per connection anyway.
EXEMPT_PATHS = frozenset({"/api/v1/public/stream", "/api/v1/ws"})


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    reset_after: int

    @property
    def headers(self) -> dict[str, str]:
        headers = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(self.remaining),
            "X-RateLimit-Reset": str(self.reset_after),
        }
        if not self.allowed:
            headers["Retry-After"] = str(max(1, self.reset_after))
        return headers


class RateLimiter(Protocol):
    async def hit(self, bucket: str, *, limit: int, window_seconds: int) -> RateLimitDecision: ...

    async def close(self) -> None: ...


class InProcessRateLimiter:
    """Fixed window in this process. Correct for one replica, useless for two."""

    def __init__(self, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._counters: dict[str, tuple[int, int]] = {}

    async def hit(self, bucket: str, *, limit: int, window_seconds: int) -> RateLimitDecision:
        now = self._clock()
        window = int(now // window_seconds)
        stored = self._counters.get(bucket)
        count = 0 if stored is None or stored[0] != window else stored[1]
        count += 1
        self._counters[bucket] = (window, count)

        if len(self._counters) > 10_000:
            # Opportunistic cleanup so a long-running process with many distinct
            # callers cannot grow this dict without bound.
            self._counters = {
                key: value for key, value in self._counters.items() if value[0] == window
            }

        return RateLimitDecision(
            allowed=count <= limit,
            limit=limit,
            remaining=max(0, limit - count),
            reset_after=window_seconds - int(now % window_seconds),
        )

    async def close(self) -> None:
        self._counters.clear()


class RedisRateLimiter:
    """Fixed window in Redis, shared by every replica."""

    def __init__(self, url: str, clock: Any = time.time) -> None:
        self._url = url
        self._clock = clock
        self._client: Any = None

    async def _client_or_connect(self) -> Any:
        if self._client is None:
            import redis.asyncio as aioredis

            self._client = aioredis.from_url(self._url, decode_responses=True)
        return self._client

    async def hit(self, bucket: str, *, limit: int, window_seconds: int) -> RateLimitDecision:
        now = self._clock()
        window = int(now // window_seconds)
        # The window index is part of the key, so the TTL is a formality that keeps
        # Redis tidy rather than something correctness depends on.
        key = f"ratelimit:{bucket}:{window}"

        client = await self._client_or_connect()
        pipeline = client.pipeline()
        pipeline.incr(key)
        pipeline.expire(key, window_seconds)
        results = await pipeline.execute()
        count = int(results[0])

        return RateLimitDecision(
            allowed=count <= limit,
            limit=limit,
            remaining=max(0, limit - count),
            reset_after=window_seconds - int(now % window_seconds),
        )

    async def close(self) -> None:
        if self._client is not None:
            import contextlib

            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None


_limiter: RateLimiter | None = None


def build_limiter(backend: str, url: str) -> RateLimiter:
    return RedisRateLimiter(url) if backend == "redis" else InProcessRateLimiter()


def get_rate_limiter() -> RateLimiter:
    global _limiter
    if _limiter is None:
        settings = get_settings()
        _limiter = build_limiter(settings.rate_limit_backend, settings.redis_url)
    return _limiter


async def shutdown_rate_limiter() -> None:
    global _limiter
    if _limiter is not None:
        await _limiter.close()
        _limiter = None


def client_ip(request: Request, *, trust_proxy_headers: bool) -> str:
    """The caller's address, or the last forwarded hop when trusted.

    `trust_proxy_headers` is off by default: X-Forwarded-For is client-supplied
    unless a proxy overwrites it, so trusting it in general lets anyone pick their
    own bucket.

    When it *is* enabled, the **last** entry is used, not the first. A client can
    prepend anything it likes to that header, but it cannot control what the proxy
    appends — so the rightmost value is the one our own infrastructure wrote. The
    leftmost value is only correct if the proxy is known to overwrite the header
    entirely, which is a stronger assumption than it looks.
    """
    if trust_proxy_headers:
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
            if hops:
                return hops[-1]
    return request.client.host if request.client else "unknown"


def bucket_for(request: Request, *, trust_proxy_headers: bool) -> str:
    """`key:<hash>` for a presented API key, else `ip:<address>`."""
    presented = request.headers.get("X-API-Key")
    if presented:
        # Keyed by digest, never by the credential itself. The pepper makes this
        # consistent with how keys are stored, so a leaked limiter key tells an
        # attacker nothing they can replay.
        digest = hash_api_key(presented.strip(), get_settings().api_key_pepper)
        return f"key:{digest[:32]}"
    return f"ip:{client_ip(request, trust_proxy_headers=trust_proxy_headers)}"


def should_limit(request: Request) -> bool:
    if request.method == "OPTIONS":
        return False  # CORS preflight is not a caller abusing anything
    path = request.url.path
    if path in EXEMPT_PATHS:
        return False
    # Only the API is limited: the bundle and the HTML are served by the same
    # process, and throttling a page's assets by API quota would be confusing.
    return path.startswith("/api/")


async def rate_limit_middleware(request: Request, call_next: Any) -> Any:
    settings = get_settings()
    if not settings.rate_limit_enabled or not should_limit(request):
        return await call_next(request)

    authenticated = request.headers.get("X-API-Key") is not None
    limit = settings.rate_limit_requests if authenticated else settings.rate_limit_public_requests
    bucket = bucket_for(request, trust_proxy_headers=settings.trust_proxy_headers)

    try:
        decision = await get_rate_limiter().hit(
            bucket, limit=limit, window_seconds=settings.rate_limit_window_seconds
        )
    except Exception as exc:
        # Fail open, but loudly: a silent fail-open is indistinguishable from a
        # broken limiter, and this log line is how you find out.
        log.warning("rate_limit.unavailable", error=str(exc), bucket=bucket)
        return await call_next(request)

    if not decision.allowed:
        log.info("rate_limit.rejected", bucket=bucket, limit=decision.limit)
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": "rate limit exceeded; retry later"},
            headers=decision.headers,
        )

    response = await call_next(request)
    for name, value in decision.headers.items():
        response.headers[name] = value
    return response


__all__ = [
    "EXEMPT_PATHS",
    "InProcessRateLimiter",
    "RateLimitDecision",
    "RateLimiter",
    "RedisRateLimiter",
    "bucket_for",
    "build_limiter",
    "client_ip",
    "get_rate_limiter",
    "rate_limit_middleware",
    "should_limit",
    "shutdown_rate_limiter",
]
