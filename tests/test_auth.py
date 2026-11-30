"""API-key authentication and scope enforcement (integration)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from tests.conftest import auth

VALID_MONITOR = {
    "name": "API",
    "url": "https://example.com/health",
    "interval_seconds": 60,
}


@pytest.mark.integration
async def test_missing_key_is_rejected(client) -> None:
    response = await client.get("/api/v1/monitors")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "ApiKey"
    assert "detail" in response.json()


@pytest.mark.integration
async def test_unknown_key_is_rejected(client) -> None:
    response = await client.get("/api/v1/monitors", headers={"X-API-Key": "ie_not-a-real-key"})
    assert response.status_code == 401


@pytest.mark.integration
async def test_valid_key_is_accepted(client, api_key: str) -> None:
    response = await client.get("/api/v1/monitors", headers=auth(api_key))
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.integration
async def test_revoked_key_is_rejected(client, make_api_key) -> None:
    key = await make_api_key(revoked=True)
    response = await client.get("/api/v1/monitors", headers=auth(key))
    assert response.status_code == 401


@pytest.mark.integration
async def test_inactive_key_is_rejected(client, make_api_key) -> None:
    key = await make_api_key(is_active=False)
    response = await client.get("/api/v1/monitors", headers=auth(key))
    assert response.status_code == 401


@pytest.mark.integration
async def test_revoked_and_unknown_keys_produce_identical_messages(client, make_api_key) -> None:
    """Don't help an attacker tell "no such key" from "revoked key"."""
    revoked = await make_api_key(revoked=True)
    first = await client.get("/api/v1/monitors", headers=auth(revoked))
    second = await client.get("/api/v1/monitors", headers={"X-API-Key": "ie_unknown"})
    assert first.json()["detail"] == second.json()["detail"]


@pytest.mark.integration
async def test_write_scope_is_required_for_monitor_creation(client, make_api_key) -> None:
    read_only = await make_api_key(scopes=["read", "ingest"])
    response = await client.post("/api/v1/monitors", json=VALID_MONITOR, headers=auth(read_only))
    assert response.status_code == 403
    assert "admin" in response.json()["detail"]


@pytest.mark.integration
async def test_ingest_scope_is_required_for_ingestion(client, make_api_key, api_key: str) -> None:
    from tests.conftest import check_payload, create_monitor

    monitor = await create_monitor(client, api_key)
    read_only = await make_api_key(scopes=["read"])

    response = await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=True)]},
        headers=auth(read_only),
    )
    assert response.status_code == 403
    assert "ingest" in response.json()["detail"]


@pytest.mark.integration
async def test_plaintext_key_is_never_persisted(client, make_api_key) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.models import ApiKey

    plaintext = await make_api_key()

    async with get_session_factory()() as session:
        stored = (await session.scalars(select(ApiKey))).all()

    assert len(stored) == 1
    key = stored[0]
    assert key.key_hash != plaintext
    assert plaintext not in key.key_hash
    assert key.prefix == plaintext[:11]


@pytest.mark.integration
async def test_last_used_at_is_recorded(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.models import ApiKey

    assert (await client.get("/api/v1/monitors", headers=auth(api_key))).status_code == 200

    async with get_session_factory()() as session:
        key = (await session.scalars(select(ApiKey))).one()
        assert key.last_used_at is not None


@pytest.mark.integration
async def test_healthz_needs_no_authentication(client) -> None:
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["database"] == "ok"


@pytest.mark.integration
async def test_request_id_is_echoed(client) -> None:
    response = await client.get("/healthz")
    assert response.headers["x-request-id"]

    response = await client.get("/healthz", headers={"X-Request-ID": "abc123"})
    assert response.headers["x-request-id"] == "abc123"
