"""Ingest behaviour (integration): idempotency, counter folding, partitioning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from tests.conftest import auth, check_payload, create_monitor, new_uuid


async def _state(client, monitor_id: str, api_key: str) -> dict:
    response = await client.get(f"/api/v1/monitors/{monitor_id}/state", headers=auth(api_key))
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _ingest(client, api_key: str, checks: list[dict], **headers: str):
    return await client.post(
        "/api/v1/checks",
        json={"checks": checks},
        headers={**auth(api_key), **headers},
    )


async def _count_rows() -> int:
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        return int(await session.scalar(text("SELECT count(*) FROM check_results")) or 0)


@pytest.mark.integration
async def test_single_ok_check_is_accepted(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    response = await _ingest(client, api_key, [check_payload(monitor["id"], ok=True)])

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["accepted"] == 1
    assert body["duplicates"] == 0
    assert body["rejected"] == []
    assert body["replayed"] is False


@pytest.mark.integration
async def test_success_moves_state_to_up(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    await _ingest(client, api_key, [check_payload(monitor["id"], ok=True)])

    state = await _state(client, monitor["id"], api_key)
    assert state["current_status"] == "up"
    assert state["consecutive_successes"] == 1
    assert state["consecutive_failures"] == 0
    assert state["last_check_at"] is not None


@pytest.mark.integration
async def test_three_consecutive_failures_mark_monitor_down(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)

    await _ingest(client, api_key, [check_payload(monitor["id"], ok=False)])
    state = await _state(client, monitor["id"], api_key)
    assert state["current_status"] == "degraded", "one failure must not be an outage"

    await _ingest(client, api_key, [check_payload(monitor["id"], ok=False)])
    assert (await _state(client, monitor["id"], api_key))["current_status"] == "degraded"

    await _ingest(client, api_key, [check_payload(monitor["id"], ok=False)])
    state = await _state(client, monitor["id"], api_key)
    assert state["current_status"] == "down"
    assert state["consecutive_failures"] == 3


@pytest.mark.integration
async def test_recovery_needs_two_successes(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    for _ in range(3):
        await _ingest(client, api_key, [check_payload(monitor["id"], ok=False)])
    assert (await _state(client, monitor["id"], api_key))["current_status"] == "down"

    await _ingest(client, api_key, [check_payload(monitor["id"], ok=True)])
    assert (await _state(client, monitor["id"], api_key))["current_status"] == "down"

    await _ingest(client, api_key, [check_payload(monitor["id"], ok=True)])
    assert (await _state(client, monitor["id"], api_key))["current_status"] == "up"


@pytest.mark.integration
async def test_idempotency_key_replays_the_original_response(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    check = check_payload(monitor["id"], ok=True)

    first = await _ingest(client, api_key, [check], **{"Idempotency-Key": "batch-1"})
    assert first.status_code == 202
    assert first.json()["accepted"] == 1

    second = await _ingest(client, api_key, [check], **{"Idempotency-Key": "batch-1"})
    assert second.status_code == 200, "a replay is not a new resource creation"
    assert second.json()["replayed"] is True
    assert second.json()["accepted"] == 1, "the original verdict must be replayed verbatim"

    assert await _count_rows() == 1, "replaying a batch must not duplicate rows"


@pytest.mark.integration
async def test_same_idempotency_key_with_a_different_body_conflicts(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)

    first = await _ingest(
        client, api_key, [check_payload(monitor["id"], ok=True)], **{"Idempotency-Key": "k"}
    )
    assert first.status_code == 202

    second = await _ingest(
        client, api_key, [check_payload(monitor["id"], ok=False)], **{"Idempotency-Key": "k"}
    )
    assert second.status_code == 409
    assert "different request body" in second.json()["detail"]


@pytest.mark.integration
async def test_duplicate_natural_key_is_not_folded_twice(client, api_key: str) -> None:
    """The important invariant: re-sending a sample must not inflate counters."""
    monitor = await create_monitor(client, api_key)
    timestamp = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    check = check_payload(monitor["id"], ok=False, checked_at=timestamp)

    first = await _ingest(client, api_key, [check])
    assert first.json() == {**first.json(), "accepted": 1, "duplicates": 0}

    second = await _ingest(client, api_key, [check])
    assert second.json()["accepted"] == 0
    assert second.json()["duplicates"] == 1

    state = await _state(client, monitor["id"], api_key)
    assert state["consecutive_failures"] == 1, "a duplicate must not advance the counter"
    assert await _count_rows() == 1


@pytest.mark.integration
async def test_intra_batch_duplicates_are_collapsed(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    timestamp = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    duplicate = check_payload(monitor["id"], ok=False, checked_at=timestamp)

    response = await _ingest(client, api_key, [duplicate, duplicate])
    body = response.json()
    assert body["accepted"] == 1
    assert body["duplicates"] == 1, "a caller sending two identical samples should be told"
    assert await _count_rows() == 1


@pytest.mark.integration
async def test_every_submitted_check_is_accounted_for(client, api_key: str) -> None:
    """accepted + duplicates + rejected == submitted, always."""
    monitor = await create_monitor(client, api_key)
    timestamp = datetime.now(UTC).isoformat()

    response = await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, checked_at=timestamp, vantage="a"),
            check_payload(monitor["id"], ok=True, checked_at=timestamp, vantage="b"),
            check_payload(monitor["id"], ok=True, checked_at=timestamp, vantage="a"),  # dup
            check_payload(new_uuid(), ok=True),  # unknown monitor
        ],
    )

    body = response.json()
    assert body["accepted"] == 2
    assert body["duplicates"] == 1
    assert len(body["rejected"]) == 1
    assert body["accepted"] + body["duplicates"] + len(body["rejected"]) == 4


@pytest.mark.integration
async def test_unknown_monitor_is_rejected_without_failing_the_batch(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    response = await _ingest(
        client,
        api_key,
        [check_payload(monitor["id"], ok=True), check_payload(new_uuid(), ok=True)],
    )

    assert response.status_code == 202
    body = response.json()
    assert body["accepted"] == 1
    assert len(body["rejected"]) == 1
    assert body["rejected"][0]["index"] == 1
    assert "unknown or deleted monitor" in body["rejected"][0]["reason"]


@pytest.mark.integration
async def test_naive_timestamp_is_rejected(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    naive = check_payload(monitor["id"], ok=True, checked_at="2026-11-30T08:00:00")
    response = await _ingest(client, api_key, [naive])
    assert response.status_code == 422


@pytest.mark.integration
async def test_failed_check_must_report_a_cause(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    cause_less = {
        "monitor_id": monitor["id"],
        "vantage": "test",
        "checked_at": datetime.now(UTC).isoformat(),
        "ok": False,
    }
    response = await _ingest(client, api_key, [cause_less])
    assert response.status_code == 422


@pytest.mark.integration
async def test_unknown_fields_are_rejected(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    payload = check_payload(monitor["id"], ok=True) | {"surprise": "field"}
    response = await _ingest(client, api_key, [payload])
    assert response.status_code == 422


@pytest.mark.integration
async def test_batch_larger_than_the_cap_is_rejected(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    checks = [check_payload(monitor["id"], ok=True) for _ in range(501)]
    response = await _ingest(client, api_key, checks)
    assert response.status_code == 422


@pytest.mark.integration
async def test_checks_are_routed_to_the_current_month_partition(client, api_key: str) -> None:
    """Proves the rolling window is real, not just that ingestion succeeds."""
    from incident_engine.db import get_session_factory

    monitor = await create_monitor(client, api_key)
    await _ingest(client, api_key, [check_payload(monitor["id"], ok=True)])

    async with get_session_factory()() as session:
        partition = await session.scalar(
            text(
                """
                SELECT tableoid::regclass::text
                FROM check_results
                WHERE monitor_id = :monitor_id
                """
            ),
            {"monitor_id": monitor["id"]},
        )

    now = datetime.now(UTC)
    assert partition == f"check_results_y{now.year:04d}m{now.month:02d}"


@pytest.mark.integration
async def test_far_future_check_falls_back_to_the_default_partition(client, api_key: str) -> None:
    """The DEFAULT partition is the safety net: ingestion must never fail."""
    from incident_engine.db import get_session_factory

    monitor = await create_monitor(client, api_key)
    far_future = (datetime.now(UTC) + timedelta(days=365 * 9)).isoformat()
    response = await _ingest(
        client, api_key, [check_payload(monitor["id"], ok=True, checked_at=far_future)]
    )
    assert response.status_code == 202
    assert response.json()["accepted"] == 1

    async with get_session_factory()() as session:
        partition = await session.scalar(
            text(
                """
                SELECT tableoid::regclass::text
                FROM check_results
                WHERE monitor_id = :monitor_id
                """
            ),
            {"monitor_id": monitor["id"]},
        )
    assert partition == "check_results_default"


@pytest.mark.integration
async def test_checks_can_span_multiple_vantages(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    timestamp = datetime.now(UTC).isoformat()
    response = await _ingest(
        client,
        api_key,
        [
            check_payload(monitor["id"], ok=True, vantage="iad", checked_at=timestamp),
            check_payload(monitor["id"], ok=False, vantage="lhr", checked_at=timestamp),
        ],
    )
    assert response.json()["accepted"] == 2, "same instant, different vantage = different samples"
