"""M7: deploy ingestion, correlation, and the incident a bad deploy opens."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from tests.conftest import auth, check_payload, create_monitor


def deploy_payload(**overrides: object) -> dict:
    payload: dict = {
        "repo": "acme/web",
        "environment": "production",
        "sha": "abc1234def5678",
        "status": "succeeded",
        "actor": "octocat",
        "workflow": "deploy.yml",
        "run_id": "123456789",
        "run_url": "https://github.com/acme/web/actions/runs/123456789",
        "started_at": (datetime.now(UTC) - timedelta(minutes=3)).isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
    }
    payload.update(overrides)
    return payload


async def post_deploy(client, api_key: str, **overrides: object):
    return await client.post(
        "/api/v1/deploys", json=deploy_payload(**overrides), headers=auth(api_key)
    )


async def open_incidents(client, api_key: str) -> list[dict]:
    response = await client.get("/api/v1/incidents?active_only=true", headers=auth(api_key))
    assert response.status_code == 200, response.text
    return response.json()


async def make_default_policy(client, api_key: str) -> None:
    channel = await client.post(
        "/api/v1/alert-channels",
        json={"name": "#oncall", "kind": "webhook", "config": {"url": "https://alerts.test/hook"}},
        headers=auth(api_key),
    )
    assert channel.status_code == 201, channel.text
    policy = await client.post(
        "/api/v1/escalation-policies",
        json={
            "name": "default",
            "steps": [{"channel_id": channel.json()["id"], "delay_seconds": 0}],
        },
        headers=auth(api_key),
    )
    assert policy.status_code == 201, policy.text


async def deliveries() -> int:
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        return int(await session.scalar(text("SELECT count(*) FROM alert_deliveries")))


# ── recording ───────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_a_deploy_is_recorded_and_listed(client, api_key: str) -> None:
    response = await post_deploy(client, api_key)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True
    assert body["incident_opened"] is False

    listed = await client.get("/api/v1/deploys", headers=auth(api_key))
    assert listed.status_code == 200
    rows = listed.json()
    assert len(rows) == 1
    assert rows[0]["sha"] == "abc1234def5678"
    assert rows[0]["duration_seconds"] == pytest.approx(180, abs=2)


@pytest.mark.integration
async def test_started_then_succeeded_is_one_deploy(client, api_key: str) -> None:
    """A workflow posts twice for one run; that must not produce two deploys."""
    first = await post_deploy(client, api_key, status="started", finished_at=None)
    assert first.status_code == 201, first.text
    assert first.json()["created"] is True

    second = await post_deploy(client, api_key, status="succeeded")
    assert second.status_code == 200, "an existing run is an update, not a new deploy"
    assert second.json()["created"] is False

    rows = (await client.get("/api/v1/deploys", headers=auth(api_key))).json()
    assert len(rows) == 1
    assert rows[0]["status"] == "succeeded"


@pytest.mark.integration
async def test_a_late_started_does_not_erase_a_failure(client, api_key: str) -> None:
    """A retried workflow step must not rewrite history."""
    await post_deploy(client, api_key, status="failed")
    again = await post_deploy(client, api_key, status="started", finished_at=None)
    assert again.status_code == 200
    assert again.json()["deploy"]["status"] == "failed"


@pytest.mark.integration
async def test_a_different_environment_is_a_different_deploy(client, api_key: str) -> None:
    await post_deploy(client, api_key, environment="staging")
    await post_deploy(client, api_key, environment="production")
    rows = (await client.get("/api/v1/deploys", headers=auth(api_key))).json()
    assert len(rows) == 2


# ── the incident a bad deploy opens ─────────────────────────────────────────


@pytest.mark.integration
async def test_a_failed_deploy_opens_an_incident(client, api_key: str) -> None:
    response = await post_deploy(client, api_key, status="failed")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["incident_opened"] is True

    incidents = await open_incidents(client, api_key)
    assert len(incidents) == 1
    assert incidents[0]["title"] == "Deploy abc1234 to production failed"
    assert incidents[0]["severity"] == "major"
    assert "abc1234" in (incidents[0]["impact"] or "")

    detail = await client.get(f"/api/v1/incidents/{incidents[0]['id']}", headers=auth(api_key))
    assert len(detail.json()["deploys"]) == 1
    assert detail.json()["deploys"][0]["sha"] == "abc1234def5678"


@pytest.mark.integration
async def test_a_failed_deploy_pages_the_on_call(client, api_key: str) -> None:
    """Correlation that does not page anyone is a dashboard, not incident tooling."""
    await make_default_policy(client, api_key)
    await post_deploy(client, api_key, status="failed")
    assert await deliveries() == 1


@pytest.mark.integration
async def test_a_second_failure_does_not_open_a_twin_incident(client, api_key: str) -> None:
    """Retrying CI is normal; a duplicate incident is not."""
    await post_deploy(client, api_key, status="failed")
    second = await post_deploy(
        client, api_key, status="failed", sha="9999999aaaa", run_id="987654321"
    )

    assert second.status_code == 201
    assert second.json()["incident_opened"] is False
    assert len(await open_incidents(client, api_key)) == 1

    incidents = await open_incidents(client, api_key)
    detail = await client.get(f"/api/v1/incidents/{incidents[0]['id']}", headers=auth(api_key))
    bodies = [update["body"] for update in detail.json()["updates"]]
    assert any("Another deploy failed" in body for body in bodies), bodies


@pytest.mark.integration
async def test_an_auto_opened_incident_is_internal_by_default(client, api_key: str) -> None:
    """Publishing an outage to customers is a human decision, not CI's."""
    await post_deploy(client, api_key, status="failed")

    incidents = await open_incidents(client, api_key)
    assert incidents[0]["is_public"] is False

    public = (await client.get("/api/v1/public/status")).json()
    assert public["active_incidents"] == []


@pytest.mark.integration
async def test_a_successful_deploy_is_marked_on_the_open_incident(client, api_key: str) -> None:
    await post_deploy(client, api_key, status="failed")
    incident_id = (await open_incidents(client, api_key))[0]["id"]

    await post_deploy(client, api_key, status="succeeded", sha="beef1234567", run_id="555")

    detail = (await client.get(f"/api/v1/incidents/{incident_id}", headers=auth(api_key))).json()
    assert len(detail["deploys"]) == 2
    bodies = [update["body"] for update in detail["updates"]]
    assert any("succeeded" in body for body in bodies), bodies
    # The marker is an operator note, not a customer update.
    assert all(
        update["is_public"] is False
        for update in detail["updates"]
        if "succeeded" in update["body"]
    )


@pytest.mark.integration
async def test_a_deploy_links_to_a_monitor_and_its_open_incident(client, api_key: str) -> None:
    monitor = await create_monitor(
        client, api_key, min_dwell_seconds=0, consecutive_failures_to_open=1
    )
    await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=False, vantage="v1")]},
        headers=auth(api_key),
    )
    incident_id = (await open_incidents(client, api_key))[0]["id"]

    response = await post_deploy(client, api_key, monitor_id=monitor["id"], service="api")
    assert response.status_code == 201, response.text
    assert response.json()["incident_id"] == incident_id

    detail = (await client.get(f"/api/v1/incidents/{incident_id}", headers=auth(api_key))).json()
    assert detail["deploys"][0]["monitor_id"] == monitor["id"]


# ── visibility ──────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_deploy_events_never_reach_the_public_stream(client, api_key: str) -> None:
    """Deploy events carry repo names and SHAs; they are internal-only."""
    from incident_engine.db import get_session_factory
    from incident_engine.services.outbox import relay_once

    await post_deploy(client, api_key, status="succeeded")

    async with get_session_factory()() as session:
        await relay_once(session, limit=100)
        await session.commit()
        rows = (
            await session.execute(
                text("SELECT channel, type FROM stream_events WHERE type = 'DeployRecorded'")
            )
        ).all()

    assert rows, "the war room should still see deploys"
    assert {row.channel for row in rows} == {"internal"}


# ── authentication ──────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_a_deploy_without_credentials_is_rejected(client) -> None:
    response = await client.post("/api/v1/deploys", json=deploy_payload())
    assert response.status_code == 401


@pytest.mark.integration
async def test_an_api_key_without_ingest_scope_is_rejected(client, make_api_key) -> None:
    read_only = await make_api_key(scopes=["read"])
    response = await client.post("/api/v1/deploys", json=deploy_payload(), headers=auth(read_only))
    assert response.status_code == 403


@pytest.mark.integration
async def test_a_signed_deploy_is_accepted_without_an_api_key(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from incident_engine.config import get_settings

    secret = "deploy-secret"
    monkeypatch.setattr(get_settings(), "deploy_webhook_secret", secret)

    payload = deploy_payload(status="succeeded")
    body = json.dumps(payload).encode()
    stamp = int(time.time())
    signature = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()

    response = await client.post(
        "/api/v1/deploys",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Incident-Timestamp": str(stamp),
            "X-Incident-Signature": f"sha256={signature}",
        },
    )
    assert response.status_code == 201, response.text


@pytest.mark.integration
async def test_a_github_style_signature_is_accepted(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workflow can pass a GitHub webhook secret straight through."""
    from incident_engine.config import get_settings

    secret = "github-secret"
    monkeypatch.setattr(get_settings(), "deploy_webhook_secret", secret)

    body = json.dumps(deploy_payload()).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    response = await client.post(
        "/api/v1/deploys",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": f"sha256={digest}",
        },
    )
    assert response.status_code == 201, response.text


@pytest.mark.integration
async def test_a_forged_signature_is_rejected(client, monkeypatch: pytest.MonkeyPatch) -> None:
    from incident_engine.config import get_settings

    monkeypatch.setattr(get_settings(), "deploy_webhook_secret", "real-secret")
    body = json.dumps(deploy_payload()).encode()
    stamp = int(time.time())
    forged = hmac.new(b"wrong-secret", f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()

    response = await client.post(
        "/api/v1/deploys",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Incident-Timestamp": str(stamp),
            "X-Incident-Signature": f"sha256={forged}",
        },
    )
    assert response.status_code == 401
    assert (await client.get("/api/v1/deploys", headers={})).status_code == 401


@pytest.mark.integration
async def test_a_stale_signature_is_rejected(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replay protection: a captured request must not be usable later."""
    from incident_engine.config import get_settings

    secret = "deploy-secret"
    monkeypatch.setattr(get_settings(), "deploy_webhook_secret", secret)

    body = json.dumps(deploy_payload()).encode()
    stale = int((datetime.now(UTC) - timedelta(hours=2)).timestamp())
    signature = hmac.new(secret.encode(), f"{stale}.".encode() + body, hashlib.sha256).hexdigest()

    response = await client.post(
        "/api/v1/deploys",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Incident-Timestamp": str(stale),
            "X-Incident-Signature": f"sha256={signature}",
        },
    )
    assert response.status_code == 401
    assert "out of date" in response.json()["detail"]


def test_verify_signature_rejects_a_missing_timestamp() -> None:
    from incident_engine.api.v1.deploys import verify_signature
    from incident_engine.config import Settings

    settings = Settings(deploy_webhook_secret="s3cret")
    with pytest.raises(Exception) as caught:
        verify_signature(settings, b"{}", timestamp=None, signature="sha256=x", hub_signature=None)
    assert "missing" in str(caught.value).lower()


# ── validation ──────────────────────────────────────────────────────────────


@pytest.mark.integration
@pytest.mark.parametrize(
    "overrides",
    [
        {"sha": "abc"},  # too short to identify a commit
        {"repo": ""},
        {"status": "finished"},  # not a deploy state
        {"run_url": "ftp://example.com/run"},
        {
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        },
    ],
)
async def test_invalid_deploys_are_rejected(client, api_key: str, overrides: dict) -> None:
    response = await post_deploy(client, api_key, **overrides)
    assert response.status_code == 422, response.text
    assert (await client.get("/api/v1/deploys", headers=auth(api_key))).json() == []
