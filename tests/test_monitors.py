"""Monitor CRUD, time-series aggregation, and the public status page (integration)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from tests.conftest import auth, check_payload, create_monitor, new_uuid


async def _ingest(client, api_key: str, checks: list[dict]) -> None:
    response = await client.post("/api/v1/checks", json={"checks": checks}, headers=auth(api_key))
    assert response.status_code == 202, response.text


@pytest.mark.integration
async def test_create_returns_the_monitor_with_fresh_state(client, api_key: str) -> None:
    response = await client.post(
        "/api/v1/monitors",
        json={"name": "API", "url": "https://example.com/health"},
        headers=auth(api_key),
    )
    assert response.status_code == 201
    body = response.json()

    assert body["name"] == "API"
    assert body["org_id"] is None, "single-tenant: org_id is reserved but unused"
    assert body["state"]["current_status"] == "unknown"
    assert body["state"]["next_run_at"] is not None
    assert body["deleted_at"] is None


@pytest.mark.integration
@pytest.mark.parametrize(
    "url",
    ["ftp://example.com", "not-a-url", "http://", "example.com/health"],
)
async def test_create_rejects_non_http_urls(client, api_key: str, url: str) -> None:
    response = await client.post(
        "/api/v1/monitors",
        json={"name": "API", "url": url},
        headers=auth(api_key),
    )
    assert response.status_code == 422


@pytest.mark.integration
async def test_create_rejects_an_interval_below_the_floor(client, api_key: str) -> None:
    response = await client.post(
        "/api/v1/monitors",
        json={"name": "API", "url": "https://example.com", "interval_seconds": 5},
        headers=auth(api_key),
    )
    assert response.status_code == 422


@pytest.mark.integration
async def test_get_returns_a_created_monitor(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    response = await client.get(f"/api/v1/monitors/{monitor['id']}", headers=auth(api_key))
    assert response.status_code == 200
    assert response.json()["id"] == monitor["id"]


@pytest.mark.integration
async def test_get_unknown_monitor_is_404(client, api_key: str) -> None:
    response = await client.get(f"/api/v1/monitors/{new_uuid()}", headers=auth(api_key))
    assert response.status_code == 404


@pytest.mark.integration
async def test_list_returns_created_monitors(client, api_key: str) -> None:
    await create_monitor(client, api_key, name="One")
    await create_monitor(client, api_key, name="Two")

    response = await client.get("/api/v1/monitors", headers=auth(api_key))
    assert response.status_code == 200
    names = {monitor["name"] for monitor in response.json()}
    assert names == {"One", "Two"}


@pytest.mark.integration
async def test_patch_updates_only_the_provided_fields(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, name="Original", interval_seconds=60)

    response = await client.patch(
        f"/api/v1/monitors/{monitor['id']}",
        json={"interval_seconds": 120},
        headers=auth(api_key),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["interval_seconds"] == 120
    assert body["name"] == "Original", "PATCH must not clear omitted fields"


@pytest.mark.integration
async def test_patch_rejects_unknown_fields(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    response = await client.patch(
        f"/api/v1/monitors/{monitor['id']}",
        json={"nope": 1},
        headers=auth(api_key),
    )
    assert response.status_code == 422


@pytest.mark.integration
async def test_delete_is_soft_and_hides_the_monitor(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)

    response = await client.delete(f"/api/v1/monitors/{monitor['id']}", headers=auth(api_key))
    assert response.status_code == 204

    assert (
        await client.get(f"/api/v1/monitors/{monitor['id']}", headers=auth(api_key))
    ).status_code == 404

    # The row survives: history must outlive the monitor.
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        count = await session.scalar(
            text("SELECT count(*) FROM monitors WHERE deleted_at IS NOT NULL")
        )
    assert int(count or 0) == 1


@pytest.mark.integration
async def test_deleted_monitor_is_excluded_from_list(client, api_key: str) -> None:
    kept = await create_monitor(client, api_key, name="Kept")
    removed = await create_monitor(client, api_key, name="Removed")
    await client.delete(f"/api/v1/monitors/{removed['id']}", headers=auth(api_key))

    response = await client.get("/api/v1/monitors", headers=auth(api_key))
    ids = {monitor["id"] for monitor in response.json()}
    assert ids == {kept["id"]}


@pytest.mark.integration
async def test_series_returns_raw_points_oldest_first(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    base = datetime.now(UTC) - timedelta(minutes=10)

    await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, checked_at=(base).isoformat(), latency_ms=10),
            check_payload(
                monitor["id"], ok=False, checked_at=(base + timedelta(minutes=1)).isoformat()
            ),
        ],
    )

    response = await client.get(
        f"/api/v1/monitors/{monitor['id']}/series",
        params={"bucket": "raw"},
        headers=auth(api_key),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["points"]) == 2
    timestamps = [point["ts"] for point in body["points"]]
    assert timestamps == sorted(timestamps), "series must be chronological"
    assert body["summary"]["total"] == 2
    assert body["summary"]["ok_count"] == 1
    assert body["summary"]["uptime_pct"] == 50.0


@pytest.mark.integration
async def test_series_buckets_samples_together(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    # Anchor at minute 5 of the previous hour, not `now - 2h`. Two samples 30s
    # apart must share an hour bucket, and a `now`-relative anchor straddles the
    # boundary whenever the test happens to run in the last 30s of an hour —
    # which made this test flaky.
    base = datetime.now(UTC).replace(minute=5, second=0, microsecond=0) - timedelta(hours=1)

    await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, checked_at=(base).isoformat(), latency_ms=100),
            check_payload(
                monitor["id"],
                ok=True,
                checked_at=(base + timedelta(seconds=30)).isoformat(),
                latency_ms=200,
            ),
        ],
    )

    response = await client.get(
        f"/api/v1/monitors/{monitor['id']}/series",
        params={"bucket": "1h"},
        headers=auth(api_key),
    )
    assert response.status_code == 200
    points = response.json()["points"]
    assert len(points) == 1, "both samples fall in the same hour bucket"
    assert points[0]["total"] == 2
    assert points[0]["ok_count"] == 2
    assert points[0]["avg_latency_ms"] == pytest.approx(150.0)


@pytest.mark.integration
async def test_series_rejects_an_inverted_window(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    response = await client.get(
        f"/api/v1/monitors/{monitor['id']}/series",
        params={"from": "2026-12-01T00:00:00Z", "to": "2026-11-01T00:00:00Z"},
        headers=auth(api_key),
    )
    assert response.status_code == 422


@pytest.mark.integration
async def test_series_filters_by_vantage(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    now = datetime.now(UTC)
    await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, vantage="iad", checked_at=now.isoformat()),
            check_payload(monitor["id"], ok=False, vantage="lhr", checked_at=now.isoformat()),
        ],
    )

    response = await client.get(
        f"/api/v1/monitors/{monitor['id']}/series",
        params={"bucket": "raw", "vantage": "iad"},
        headers=auth(api_key),
    )
    assert response.status_code == 200
    assert response.json()["summary"]["total"] == 1
    assert response.json()["summary"]["uptime_pct"] == 100.0


@pytest.mark.integration
async def test_uptime_endpoint(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    now = datetime.now(UTC)
    await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, checked_at=now.isoformat()),
            check_payload(
                monitor["id"], ok=False, checked_at=(now - timedelta(minutes=1)).isoformat()
            ),
        ],
    )

    response = await client.get(
        f"/api/v1/monitors/{monitor['id']}/uptime",
        params={"days": 90},
        headers=auth(api_key),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["uptime_pct"] == 50.0


@pytest.mark.integration
async def test_public_status_needs_no_authentication(client, api_key: str) -> None:
    await create_monitor(client, api_key, name="Public", is_public=True)
    response = await client.get("/api/v1/public/status")
    assert response.status_code == 200
    body = response.json()
    assert [monitor["name"] for monitor in body["monitors"]] == ["Public"]
    assert body["overall_status"] == "unknown"


@pytest.mark.integration
async def test_public_status_hides_private_monitors(client, api_key: str) -> None:
    await create_monitor(client, api_key, name="Private", is_public=False, is_active=True)
    response = await client.get("/api/v1/public/status")
    assert response.json()["monitors"] == []


@pytest.mark.integration
async def test_public_status_reports_the_worst_individual_status(client, api_key: str) -> None:
    healthy = await create_monitor(client, api_key, name="Healthy")
    broken = await create_monitor(client, api_key, name="Broken")

    now = datetime.now(UTC)
    await _ingest(
        client, api_key, [check_payload(healthy["id"], ok=True, checked_at=now.isoformat())]
    )
    for offset in range(3):
        await _ingest(
            client,
            api_key,
            [
                check_payload(
                    broken["id"],
                    ok=False,
                    checked_at=(now - timedelta(minutes=offset + 1)).isoformat(),
                )
            ],
        )

    body = (await client.get("/api/v1/public/status")).json()
    assert body["overall_status"] == "down"

    statuses = {monitor["name"]: monitor["status"] for monitor in body["monitors"]}
    assert statuses == {"Healthy": "up", "Broken": "down"}


@pytest.mark.integration
async def test_public_status_includes_90_day_uptime(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, name="API")
    now = datetime.now(UTC)
    await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, checked_at=now.isoformat()),
            check_payload(
                monitor["id"], ok=False, checked_at=(now - timedelta(minutes=5)).isoformat()
            ),
            check_payload(
                monitor["id"], ok=True, checked_at=(now - timedelta(minutes=10)).isoformat()
            ),
        ],
    )

    body = (await client.get("/api/v1/public/status")).json()
    assert body["monitors"][0]["uptime_90d_pct"] == pytest.approx(66.6667, rel=1e-3)


@pytest.mark.integration
async def test_recent_checks_endpoint_returns_newest_first(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    base = datetime.now(UTC) - timedelta(minutes=5)
    await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, checked_at=base.isoformat(), latency_ms=11),
            check_payload(
                monitor["id"],
                ok=True,
                checked_at=(base + timedelta(minutes=1)).isoformat(),
                latency_ms=22,
            ),
        ],
    )

    response = await client.get(f"/api/v1/monitors/{monitor['id']}/checks", headers=auth(api_key))
    assert response.status_code == 200
    latencies = [row["latency_ms"] for row in response.json()]
    assert latencies == [22, 11]
