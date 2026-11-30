"""Prober classification — unit tests with a mocked transport, no network.

The distinction under test is the whole retry design: every expected transport
failure must become a `ProbeOutcome` (data about the target), because only an
exception escaping this module is an execution failure worth retrying.
"""

from __future__ import annotations

import httpx
import pytest

from incident_engine.models import Monitor
from incident_engine.worker.prober import probe_monitor


def make_monitor(**overrides: object) -> Monitor:
    payload: dict[str, object] = {
        "name": "test",
        "url": "https://target.test/health",
        "method": "GET",
        "headers": {},
        "expected_status": 200,
        "interval_seconds": 60,
        "timeout_ms": 2_000,
        "consecutive_failures_to_open": 3,
        "consecutive_successes_to_close": 2,
        "min_dwell_seconds": 60,
        "is_public": True,
        "is_active": True,
    }
    payload.update(overrides)
    return Monitor(**payload)


def client_returning(response: httpx.Response) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response))


def client_raising(exc: Exception) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_expected_status_is_a_success() -> None:
    async with client_returning(httpx.Response(200)) as client:
        outcome = await probe_monitor(client, make_monitor())
    assert outcome.ok is True
    assert outcome.status_code == 200
    assert outcome.error_class is None
    assert outcome.latency_ms >= 0


async def test_unexpected_status_is_a_failure_with_a_reason() -> None:
    async with client_returning(httpx.Response(503)) as client:
        outcome = await probe_monitor(client, make_monitor())
    assert outcome.ok is False
    assert outcome.status_code == 503
    assert outcome.error_class == "UnexpectedStatus(503)"


async def test_expected_status_can_be_non_200() -> None:
    async with client_returning(httpx.Response(204)) as client:
        outcome = await probe_monitor(client, make_monitor(expected_status=204))
    assert outcome.ok is True


async def test_connection_error_is_recorded_not_retried() -> None:
    async with client_raising(httpx.ConnectError("refused")) as client:
        outcome = await probe_monitor(client, make_monitor())
    assert outcome.ok is False
    assert outcome.error_class == "ConnectError"
    assert outcome.status_code is None


async def test_timeout_is_recorded_not_retried() -> None:
    async with client_raising(httpx.ReadTimeout("too slow")) as client:
        outcome = await probe_monitor(client, make_monitor())
    assert outcome.ok is False
    assert outcome.error_class == "Timeout"


async def test_other_transport_errors_are_classified_by_type() -> None:
    async with client_raising(httpx.TooManyRedirects("loop")) as client:
        outcome = await probe_monitor(client, make_monitor())
    # TooManyRedirects subclasses HTTPError, caught and named.
    assert outcome.ok is False
    assert outcome.error_class is not None
    assert outcome.status_code is None


async def test_redirects_are_followed() -> None:
    """A 301 to the real health endpoint is a healthy service."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(301, headers={"location": "https://target.test/health-final"})
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        outcome = await probe_monitor(client, make_monitor())
    assert outcome.ok is True
    assert outcome.status_code == 200


async def test_non_http_exception_propagates() -> None:
    """Only *unexpected* failures become execution failures worth retrying."""
    async with client_raising(RuntimeError("bug in our code")) as client:
        with pytest.raises(RuntimeError):
            await probe_monitor(client, make_monitor())


async def test_request_honours_monitor_method_and_headers() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200)

    monitor = make_monitor(method="HEAD", headers={"Authorization": "Bearer token"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        outcome = await probe_monitor(client, monitor)

    assert outcome.ok is True
    assert seen["method"] == "HEAD"
    assert seen["auth"] == "Bearer token"
