"""HTTP probing.

A probe that *completes* — including one that times out or cannot connect — is
data about the target. Only an exception escaping this module is an execution
failure worth retrying. That distinction is the whole design of the retry logic
(see ADR 0005), so it is enforced here by catching every expected transport error
and converting it into a `ProbeOutcome`.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter

import httpx

from incident_engine.models import Monitor

# Error classes are stored in a VARCHAR(120) column.
_MAX_ERROR_LEN = 120


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """The result of one HTTP attempt against a monitor's target."""

    ok: bool
    status_code: int | None
    latency_ms: int
    error_class: str | None


def _classify(responses_ok: bool, status_code: int | None, latency_ms: int) -> ProbeOutcome:
    return ProbeOutcome(
        ok=responses_ok,
        status_code=status_code,
        latency_ms=latency_ms,
        error_class=None if responses_ok else f"UnexpectedStatus({status_code})",
    )


async def probe_monitor(client: httpx.AsyncClient, monitor: Monitor) -> ProbeOutcome:
    """Perform one request and classify the result.

    Complexity that matters:
      * `follow_redirects=True` — a 301 to the real health endpoint is a healthy
        service, not a failure.
      * The timeout is a hard deadline covering connect + read, so a slowly
        trickling body cannot hold a worker slot open.
      * `httpx.TimeoutException` and `httpx.ConnectError` are caught and turned
        into outcomes. Only unexpected exceptions propagate, and those become
        execution failures.
    """
    timeout_seconds = max(monitor.timeout_ms, 1) / 1000.0
    started = perf_counter()

    try:
        response = await client.request(
            monitor.method,
            monitor.url,
            headers=dict(monitor.headers or {}),
            timeout=timeout_seconds,
            follow_redirects=True,
        )
    except httpx.TimeoutException:
        return ProbeOutcome(
            ok=False,
            status_code=None,
            latency_ms=int((perf_counter() - started) * 1000),
            error_class="Timeout",
        )
    except httpx.ConnectError:
        return ProbeOutcome(
            ok=False,
            status_code=None,
            latency_ms=int((perf_counter() - started) * 1000),
            error_class="ConnectError",
        )
    except httpx.HTTPError as exc:
        # Any other transport-level failure (too many redirects, protocol error,
        # invalid URL). Still a completed attempt, still data about the target.
        return ProbeOutcome(
            ok=False,
            status_code=None,
            latency_ms=int((perf_counter() - started) * 1000),
            error_class=type(exc).__name__[:_MAX_ERROR_LEN],
        )

    latency_ms = int((perf_counter() - started) * 1000)
    return _classify(
        responses_ok=response.status_code == monitor.expected_status,
        status_code=response.status_code,
        latency_ms=latency_ms,
    )
