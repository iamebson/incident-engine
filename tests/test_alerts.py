"""M5: escalation scheduling, dedup, retries, cancellation, and adapters."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text, update

from tests.conftest import auth, check_payload, create_monitor


async def make_channel(
    client, api_key: str, *, kind: str = "webhook", config: dict | None = None, name: str = "hook"
) -> dict:
    payload = {
        "name": name,
        "kind": kind,
        "config": config or {"url": "https://alerts.test/hook", "secret": "s3cret"},
    }
    response = await client.post("/api/v1/alert-channels", json=payload, headers=auth(api_key))
    assert response.status_code == 201, response.text
    return response.json()


async def make_policy(
    client, api_key: str, channel_id: str, *, delays: list[int], monitor_id: str | None = None
) -> dict:
    payload = {
        "name": "on-call",
        "monitor_id": monitor_id,
        "steps": [{"channel_id": channel_id, "delay_seconds": d} for d in delays],
    }
    response = await client.post("/api/v1/escalation-policies", json=payload, headers=auth(api_key))
    assert response.status_code == 201, response.text
    return response.json()


async def trigger_incident(client, api_key: str, **overrides) -> dict:
    monitor = await create_monitor(
        client,
        api_key,
        min_dwell_seconds=0,
        consecutive_failures_to_open=1,
        # One success must recover, so a single "ok" check resolves the incident.
        # The real default is 2, which would leave these tests stuck in DOWN.
        consecutive_successes_to_close=1,
        **overrides,
    )
    response = await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=False, vantage="v1")]},
        headers=auth(api_key),
    )
    assert response.status_code == 202, response.text
    return monitor


async def deliveries() -> list[dict]:
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, incident_id, channel_id, step_index, status, attempts,
                           due_at, sent_at, last_error
                    FROM alert_deliveries ORDER BY step_index
                    """
                )
            )
        ).all()
    return [dict(row._mapping) for row in rows]


def mock_client(status_code: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@contextlib.asynccontextmanager
async def recording_server() -> AsyncIterator[tuple[str, list[dict]]]:
    """A tiny real HTTP server that records one request. Proves the wire format."""
    received: list[dict] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await reader.readline()
            headers: dict[str, str] = {}
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            body = b""
            if "content-length" in headers:
                body = await reader.readexactly(int(headers["content-length"]))
            received.append(
                {"line": request_line.decode("latin-1"), "headers": headers, "body": body}
            )
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/hook", received
    finally:
        server.close()
        await server.wait_closed()


# ── scheduling ──────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_incident_schedules_the_escalation_ladder(client, api_key: str) -> None:
    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0, 60])
    await trigger_incident(client, api_key)

    rows = await deliveries()
    assert len(rows) == 2
    assert [row["step_index"] for row in rows] == [0, 1]
    assert rows[0]["status"] == "pending"
    # Step 1 waits for its delay; it is not due yet.
    assert (rows[1]["due_at"] - rows[0]["due_at"]).total_seconds() == pytest.approx(60, abs=2)


@pytest.mark.integration
async def test_scheduling_is_idempotent(client, api_key: str) -> None:
    """Re-evaluating a monitor must not page twice for one incident."""
    from incident_engine.db import get_session_factory
    from incident_engine.models import Monitor
    from incident_engine.services.evaluation import evaluate_monitor

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0])
    monitor = await trigger_incident(client, api_key)
    assert len(await deliveries()) == 1

    async with get_session_factory()() as session:
        row = await session.get(Monitor, uuid.UUID(monitor["id"]))
        await evaluate_monitor(session, monitor=row)
        await evaluate_monitor(session, monitor=row)
        await session.commit()

    assert len(await deliveries()) == 1, "dedup_key must collapse repeat scheduling"


@pytest.mark.integration
async def test_no_policy_means_no_deliveries(client, api_key: str) -> None:
    await trigger_incident(client, api_key)
    assert await deliveries() == []


@pytest.mark.integration
async def test_monitor_policy_overrides_the_default(client, api_key: str) -> None:
    default_channel = await make_channel(client, api_key, name="default")
    await make_policy(client, api_key, default_channel["id"], delays=[0])

    monitor = await trigger_incident(client, api_key)  # incident 1 -> default policy

    monitor_channel = await make_channel(client, api_key, name="specific")
    await make_policy(client, api_key, monitor_channel["id"], delays=[0], monitor_id=monitor["id"])

    # Resolve, then fail again: the second incident must use the monitor policy.
    await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=True, vantage="v1")]},
        headers=auth(api_key),
    )
    await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=False, vantage="v1")]},
        headers=auth(api_key),
    )

    used = {str(row["channel_id"]) for row in await deliveries()}
    assert str(default_channel["id"]) in used, "the first incident used the default policy"
    assert str(monitor_channel["id"]) in used, "the second used the monitor's own policy"


# ── dispatch ────────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_dispatch_sends_due_deliveries_only(client, api_key: str) -> None:
    from incident_engine.services.alerting import dispatch_once

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0, 600])
    await trigger_incident(client, api_key)

    async with mock_client(200) as http:
        outcome = await dispatch_once(http)

    assert outcome.sent == 1
    rows = await deliveries()
    assert rows[0]["status"] == "sent"
    assert rows[0]["sent_at"] is not None
    assert rows[1]["status"] == "pending", "step 2 is not due for ten minutes"


@pytest.mark.integration
async def test_failed_delivery_retries_with_backoff(client, api_key: str) -> None:
    from incident_engine.services.alerting import dispatch_once

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0])
    await trigger_incident(client, api_key)

    async with mock_client(503) as http:
        outcome = await dispatch_once(http)

    assert outcome.retrying == 1
    rows = await deliveries()
    assert rows[0]["status"] == "pending"
    assert rows[0]["attempts"] == 1
    assert rows[0]["last_error"]
    ahead = (rows[0]["due_at"] - datetime.now(UTC)).total_seconds()
    assert 0 < ahead <= 60, "due_at must be pushed into the future, not retried instantly"


@pytest.mark.integration
async def test_permanent_channel_error_goes_straight_to_dead(client, api_key: str) -> None:
    """A 404 from a revoked webhook will never succeed; retrying it is waste."""
    from incident_engine.services.alerting import dispatch_once

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0])
    await trigger_incident(client, api_key)

    async with mock_client(404) as http:
        outcome = await dispatch_once(http)

    assert outcome.dead == 1
    rows = await deliveries()
    assert rows[0]["status"] == "dead"
    assert rows[0]["attempts"] == 1


@pytest.mark.integration
async def test_delivery_is_dead_after_max_attempts(client, api_key: str) -> None:
    from incident_engine.config import get_settings
    from incident_engine.db import get_session_factory
    from incident_engine.models import AlertDelivery
    from incident_engine.services.alerting import dispatch_once

    settings = get_settings()
    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0])
    await trigger_incident(client, api_key)

    # Pretend the next attempt is the last allowed one.
    async with get_session_factory()() as session:
        await session.execute(
            update(AlertDelivery).values(
                attempts=settings.alert_max_attempts - 1,
                due_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        await session.commit()

    async with mock_client(503) as http:
        outcome = await dispatch_once(http)

    assert outcome.dead == 1
    assert (await deliveries())[0]["status"] == "dead"


@pytest.mark.integration
async def test_nothing_due_is_a_noop(client, api_key: str) -> None:
    from incident_engine.services.alerting import dispatch_once

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[600])
    await trigger_incident(client, api_key)

    async with mock_client(200) as http:
        outcome = await dispatch_once(http)

    assert outcome.claimed == 0
    assert (await deliveries())[0]["status"] == "pending"


@pytest.mark.integration
async def test_inactive_channel_is_skipped(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.models import AlertChannel
    from incident_engine.services.alerting import dispatch_once

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0])
    await trigger_incident(client, api_key)

    async with get_session_factory()() as session:
        row = await session.get(AlertChannel, uuid.UUID(channel["id"]))
        row.is_active = False
        await session.commit()

    async with mock_client(200) as http:
        outcome = await dispatch_once(http)

    assert outcome.skipped == 1
    assert (await deliveries())[0]["status"] == "cancelled"


# ── crash safety and ordering ───────────────────────────────────────────────


@pytest.mark.integration
async def test_three_step_ladder_fires_in_order(client, api_key: str) -> None:
    """PLAN M5 acceptance: a 3-step escalation policy fires in order.

    Time is simulated by making exactly the next rung due, rather than sleeping
    for the policy's real delays. That also proves the schedule is driven by
    `due_at` and not by wall-clock arithmetic hidden in the dispatcher.
    """
    from incident_engine.db import get_session_factory
    from incident_engine.models import AlertDelivery
    from incident_engine.services.alerting import dispatch_once

    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["step_index"])
        return httpx.Response(200)

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0, 60, 300])
    await trigger_incident(client, api_key)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        for step in range(3):
            if step:
                async with get_session_factory()() as session:
                    await session.execute(
                        update(AlertDelivery)
                        .where(AlertDelivery.step_index == step)
                        .values(due_at=datetime.now(UTC) - timedelta(seconds=1))
                    )
                    await session.commit()
            outcome = await dispatch_once(http)
            assert outcome.sent == 1, f"step {step} did not fire"

    assert sent == [0, 1, 2]
    assert [row["status"] for row in await deliveries()] == ["sent", "sent", "sent"]


@pytest.mark.integration
async def test_crashed_dispatch_is_reclaimed_not_stuck(client, api_key: str) -> None:
    """A dispatcher killed mid-send must not strand the delivery in 'sending'.

    The claim is a lease: while it is live another dispatcher leaves the row
    alone, and once it expires the row is claimable again. Sending inside a
    transaction would instead leave a permanent lock, or a row stuck at
    'sending' with nobody to advance it.
    """
    from incident_engine.db import get_session_factory
    from incident_engine.models import AlertDelivery
    from incident_engine.services.alerting import dispatch_once

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0])
    await trigger_incident(client, api_key)

    # State left behind by a dispatcher that died after claiming, before sending.
    async with get_session_factory()() as session:
        await session.execute(
            update(AlertDelivery).values(
                status="sending",
                attempts=1,
                due_at=datetime.now(UTC) + timedelta(seconds=60),
            )
        )
        await session.commit()

    async with mock_client(200) as http:
        assert (await dispatch_once(http)).claimed == 0, "a live claim must be honoured"

    # The claim window passes.
    async with get_session_factory()() as session:
        await session.execute(
            update(AlertDelivery).values(due_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()

    async with mock_client(200) as http:
        outcome = await dispatch_once(http)

    assert outcome.sent == 1
    assert (await deliveries())[0]["status"] == "sent"


@pytest.mark.integration
async def test_concurrent_dispatchers_send_each_delivery_once(client, api_key: str) -> None:
    """PLAN M5 acceptance: no duplicates. The claim is the dedup, not luck.

    Two dispatchers racing must divide the work, not both send it. `SKIP LOCKED`
    plus pushing `due_at` forward in the same statement is what makes the second
    one see nothing.
    """
    from incident_engine.services.alerting import dispatch_once

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["step_index"])
        return httpx.Response(200)

    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0, 0, 0])
    await trigger_incident(client, api_key)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        first, second = await asyncio.gather(dispatch_once(http), dispatch_once(http))

    assert first.sent + second.sent == 3
    assert len(calls) == 3, "each delivery was sent exactly once"
    assert [row["status"] for row in await deliveries()] == ["sent", "sent", "sent"]


# ── cancellation on recovery ────────────────────────────────────────────────


@pytest.mark.integration
async def test_recovery_cancels_pending_escalations(client, api_key: str) -> None:
    """Otherwise a two-minute incident still pages secondary on-call later."""
    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0, 60, 300])
    monitor = await trigger_incident(client, api_key)

    assert len([row for row in await deliveries() if row["status"] == "pending"]) == 3

    await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=True, vantage="v1")]},
        headers=auth(api_key),
    )

    statuses = [row["status"] for row in await deliveries()]
    assert statuses == ["cancelled", "cancelled", "cancelled"]


@pytest.mark.integration
async def test_manual_resolve_cancels_pending_escalations(client, api_key: str) -> None:
    """An engineer resolving from the war room must stop the ladder too.

    A monitor-driven recovery cancels (above), but a hand resolve does not change
    the monitor's status, so nothing else would ever cancel the remaining rungs.
    """
    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0, 60, 300])
    await trigger_incident(client, api_key)

    incident_id = (await deliveries())[0]["incident_id"]
    response = await client.post(f"/api/v1/incidents/{incident_id}/resolve", headers=auth(api_key))
    assert response.status_code == 200, response.text

    statuses = [row["status"] for row in await deliveries()]
    assert statuses == ["cancelled", "cancelled", "cancelled"]


@pytest.mark.integration
async def test_resolving_via_a_timeline_update_also_cancels(client, api_key: str) -> None:
    """The other manual path to `resolved` must not behave differently."""
    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0, 60, 300])
    await trigger_incident(client, api_key)

    incident_id = (await deliveries())[0]["incident_id"]
    response = await client.post(
        f"/api/v1/incidents/{incident_id}/updates",
        json={"status": "resolved", "body": "fixed by hand", "is_public": True},
        headers=auth(api_key),
    )
    assert response.status_code == 201, response.text

    statuses = [row["status"] for row in await deliveries()]
    assert statuses == ["cancelled", "cancelled", "cancelled"]


# ── adapters ────────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_webhook_delivery_signs_the_body_over_real_http(client, api_key: str) -> None:
    """The strongest adapter test: a real socket, a real HMAC, verified."""
    from incident_engine.alerts import sign_payload
    from incident_engine.services.alerting import dispatch_once

    async with recording_server() as (url, received):
        channel = await make_channel(client, api_key, config={"url": url, "secret": "top-secret"})
        await make_policy(client, api_key, channel["id"], delays=[0])
        await trigger_incident(client, api_key)

        async with httpx.AsyncClient(timeout=10) as http:
            outcome = await dispatch_once(http)

    assert outcome.sent == 1
    assert len(received) == 1

    request = received[0]
    assert request["line"].startswith("POST /hook")
    headers = request["headers"]
    timestamp = int(headers["x-incident-timestamp"])
    expected = f"sha256={sign_payload('top-secret', timestamp, request['body'])}"
    assert headers["x-incident-signature"] == expected
    assert b'"severity"' in request["body"]


def test_signature_is_time_bound() -> None:
    """The timestamp is inside the signed material, so a capture cannot be replayed."""
    from incident_engine.alerts import sign_payload

    body = b'{"a":1}'
    assert sign_payload("k", 1_000, body) != sign_payload("k", 1_001, body)
    assert sign_payload("k", 1_000, body) == sign_payload("k", 1_000, body)
    assert sign_payload("k1", 1_000, body) != sign_payload("k2", 1_000, body)


@pytest.mark.integration
async def test_slack_adapter_posts_text(client, api_key: str) -> None:
    from incident_engine.alerts import AlertMessage, deliver

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = request.read().decode()
        return httpx.Response(200)

    message = AlertMessage(
        incident_id=str(uuid.uuid4()),
        title="API is down",
        severity="critical",
        status="investigating",
        monitor_name="API",
        body="3 of 3 vantages report it unreachable.",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await deliver(
            http,
            kind="slack",
            config={"webhook_url": "https://hooks.slack.test/x"},
            message=message,
        )

    assert captured["url"] == "https://hooks.slack.test/x"
    assert "API is down" in captured["json"]


@pytest.mark.integration
async def test_channel_config_validation(client, api_key: str) -> None:
    response = await client.post(
        "/api/v1/alert-channels",
        json={"name": "bad", "kind": "slack", "config": {}},
        headers=auth(api_key),
    )
    assert response.status_code == 422
    assert "webhook_url" in response.text


@pytest.mark.integration
async def test_channel_list_never_echoes_secrets(client, api_key: str) -> None:
    await make_channel(client, api_key, config={"url": "https://x.test/h", "secret": "hidden"})
    response = await client.get("/api/v1/alert-channels", headers=auth(api_key))
    assert response.status_code == 200
    body = response.text
    assert "hidden" not in body
    assert "config" not in response.json()[0]


@pytest.mark.integration
async def test_policy_rejects_unknown_channel(client, api_key: str) -> None:
    response = await client.post(
        "/api/v1/escalation-policies",
        json={"name": "p", "steps": [{"channel_id": str(uuid.uuid4()), "delay_seconds": 0}]},
        headers=auth(api_key),
    )
    assert response.status_code == 422


@pytest.mark.integration
async def test_delivery_ledger_is_queryable(client, api_key: str) -> None:
    channel = await make_channel(client, api_key)
    await make_policy(client, api_key, channel["id"], delays=[0])
    await trigger_incident(client, api_key)

    response = await client.get("/api/v1/alert-deliveries", headers=auth(api_key))
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"


@pytest.mark.integration
async def test_alert_config_requires_admin(client, make_api_key) -> None:
    read_only = await make_api_key(scopes=["read"])
    response = await client.post(
        "/api/v1/alert-channels",
        json={"name": "x", "kind": "webhook", "config": {"url": "https://x.test"}},
        headers=auth(read_only),
    )
    assert response.status_code == 403
