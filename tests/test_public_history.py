"""The public read surface a status page needs: per-day uptime and incident history.

These endpoints are anonymous, so the tests double as a check that nothing
non-public leaks through them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import auth, check_payload, create_monitor, new_uuid


async def ingest(client, api_key: str, checks: list[dict]) -> None:
    response = await client.post("/api/v1/checks", json={"checks": checks}, headers=auth(api_key))
    assert response.status_code == 202, response.text


def day(offset: int, hour: int = 12) -> datetime:
    """A UTC instant `offset` days from today, at a fixed hour."""
    base = datetime.now(UTC).replace(hour=hour, minute=0, second=0, microsecond=0)
    return base + timedelta(days=offset)


# ── uptime series ───────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_uptime_has_one_entry_per_day_with_gaps_as_null(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, name="API", is_public=True)

    await ingest(
        client,
        api_key,
        [
            # Distinct instants: two samples with the same vantage and timestamp
            # are the same observation, and ingestion deduplicates them.
            check_payload(monitor["id"], ok=True, checked_at=day(0, hour=11).isoformat()),
            check_payload(monitor["id"], ok=False, checked_at=day(0, hour=12).isoformat()),
        ],
    )

    response = await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime?days=7")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["days"] == 7
    assert len(body["series"]) == 7, "a bar per day, including days with no samples"
    assert [entry["date"] for entry in body["series"]] == sorted(
        entry["date"] for entry in body["series"]
    )

    today = body["series"][-1]
    assert today["total"] == 2
    assert today["ok_count"] == 1
    assert today["uptime_pct"] == 50.0

    # A day with no samples is null, not 100 and not 0: there is no evidence.
    assert all(entry["uptime_pct"] is None for entry in body["series"][:-1])
    assert body["uptime_pct"] == 50.0


@pytest.mark.integration
async def test_uptime_ignores_samples_outside_the_window(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, name="API", is_public=True)
    await ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=False, checked_at=day(-30).isoformat()),
            check_payload(monitor["id"], ok=True, checked_at=day(0).isoformat()),
        ],
    )

    response = await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime?days=7")
    body = response.json()
    assert body["uptime_pct"] == 100.0, "the failure 30 days ago is outside a 7-day window"
    assert sum(entry["total"] for entry in body["series"]) == 1


@pytest.mark.integration
async def test_uptime_of_a_monitor_with_no_samples_is_all_null(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, name="Fresh", is_public=True)

    response = await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime?days=3")
    body = response.json()
    assert body["uptime_pct"] is None
    assert all(entry["uptime_pct"] is None for entry in body["series"])


@pytest.mark.integration
async def test_uptime_hides_private_monitors(client, api_key: str) -> None:
    """404, not 403: a 403 would confirm the monitor exists."""
    monitor = await create_monitor(client, api_key, name="Private", is_public=False)

    response = await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime")
    assert response.status_code == 404


@pytest.mark.integration
async def test_uptime_of_an_unknown_monitor_is_404(client, api_key: str) -> None:
    response = await client.get(f"/api/v1/public/monitors/{new_uuid()}/uptime")
    assert response.status_code == 404


@pytest.mark.integration
async def test_uptime_hides_soft_deleted_monitors(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, name="Gone", is_public=True)
    await client.delete(f"/api/v1/monitors/{monitor['id']}", headers=auth(api_key))

    response = await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime")
    assert response.status_code == 404


@pytest.mark.integration
async def test_uptime_window_is_bounded(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, name="API", is_public=True)

    too_long = await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime?days=91")
    assert too_long.status_code == 422, "90 days is the contract; do not accept more"

    zero = await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime?days=0")
    assert zero.status_code == 422


# ── incident history ────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_incident_history_returns_public_updates_only(client, api_key: str) -> None:
    created = await client.post(
        "/api/v1/incidents",
        json={"title": "API latency", "severity": "minor", "is_public": True},
        headers=auth(api_key),
    )
    assert created.status_code == 201, created.text
    incident_id = created.json()["id"]

    await client.post(
        f"/api/v1/incidents/{incident_id}/updates",
        json={"status": "investigating", "body": "Public note", "is_public": True},
        headers=auth(api_key),
    )
    await client.post(
        f"/api/v1/incidents/{incident_id}/updates",
        json={"status": "identified", "body": "Internal only", "is_public": False},
        headers=auth(api_key),
    )

    response = await client.get("/api/v1/public/incidents")
    assert response.status_code == 200, response.text
    incidents = response.json()

    entry = next(item for item in incidents if item["id"] == incident_id)
    bodies = [update["body"] for update in entry["updates"]]
    assert "Public note" in bodies
    assert "Internal only" not in bodies, "a private note must never reach the public feed"
    assert all("author" not in update for update in entry["updates"])


@pytest.mark.integration
async def test_incident_history_hides_private_incidents(client, api_key: str) -> None:
    await client.post(
        "/api/v1/incidents",
        json={"title": "Secret outage", "is_public": False},
        headers=auth(api_key),
    )

    response = await client.get("/api/v1/public/incidents")
    assert response.status_code == 200
    assert all(item["title"] != "Secret outage" for item in response.json())


@pytest.mark.integration
async def test_incident_history_includes_resolved_incidents(client, api_key: str) -> None:
    created = await client.post(
        "/api/v1/incidents",
        json={"title": "Old outage", "is_public": True},
        headers=auth(api_key),
    )
    incident_id = created.json()["id"]
    await client.post(f"/api/v1/incidents/{incident_id}/resolve", headers=auth(api_key))

    response = await client.get("/api/v1/public/incidents")
    entry = next(item for item in response.json() if item["id"] == incident_id)
    assert entry["resolved_at"] is not None
    assert entry["status"] == "resolved"


@pytest.mark.integration
async def test_incident_history_is_newest_first(client, api_key: str) -> None:
    for title in ("Older", "Newer"):
        await client.post(
            "/api/v1/incidents",
            json={"title": title, "is_public": True},
            headers=auth(api_key),
        )

    response = await client.get("/api/v1/public/incidents")
    opened = [item["opened_at"] for item in response.json()]
    assert opened == sorted(opened, reverse=True)


@pytest.mark.integration
async def test_incident_history_window_excludes_old_incidents(client, api_key: str) -> None:
    """`days` must actually filter, or the status page shows ancient history."""
    created = await client.post(
        "/api/v1/incidents",
        json={"title": "Ancient", "is_public": True},
        headers=auth(api_key),
    )
    incident_id = created.json()["id"]

    import uuid as _uuid

    from incident_engine.db import get_session_factory
    from incident_engine.models import Incident

    async with get_session_factory()() as session:
        incident = await session.get(Incident, _uuid.UUID(incident_id))
        assert incident is not None
        incident.opened_at = datetime.now(UTC) - timedelta(days=200)
        await session.commit()

    response = await client.get("/api/v1/public/incidents?days=90")
    assert all(item["id"] != incident_id for item in response.json())

    wide = await client.get("/api/v1/public/incidents?days=365")
    assert any(item["id"] == incident_id for item in wide.json())


@pytest.mark.integration
async def test_public_history_requires_no_authentication(client) -> None:
    response = await client.get("/api/v1/public/incidents")
    assert response.status_code == 200
    assert isinstance(response.json(), list)


@pytest.mark.integration
async def test_uptime_series_matches_the_public_status_number(client, api_key: str) -> None:
    """The bar chart and the percentage on the page must agree.

    They are computed by different queries; a disagreement here would show up as
    a page that contradicts its own chart.
    """
    monitor = await create_monitor(client, api_key, name="API", is_public=True)
    await ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, checked_at=day(0).isoformat()),
            check_payload(monitor["id"], ok=True, checked_at=day(0).isoformat()),
            check_payload(monitor["id"], ok=False, checked_at=day(0).isoformat()),
            check_payload(monitor["id"], ok=False, checked_at=day(-1).isoformat()),
        ],
    )

    status_body = (await client.get("/api/v1/public/status")).json()
    listed = next(item for item in status_body["monitors"] if item["id"] == monitor["id"])
    uptime_body = (
        await client.get(f"/api/v1/public/monitors/{monitor['id']}/uptime?days=90")
    ).json()

    assert uptime_body["uptime_pct"] == listed["uptime_90d_pct"]
