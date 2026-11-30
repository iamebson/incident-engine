"""Scheduling policy — pure unit tests, no database.

Retry backoff and drift correction are the two places where a subtle error
becomes a production incident, so they get boundary coverage rather than a smoke
test.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from incident_engine.worker.scheduling import backoff_delay, next_run_after

BASE = 2.0
CAP = 300.0


def test_backoff_nominal_delays_double() -> None:
    for seed in range(25):
        rng = random.Random(seed)
        # attempt 1 -> nominal 2s, attempt 2 -> 4s, attempt 3 -> 8s
        for attempt, nominal in ((1, 2.0), (2, 4.0), (3, 8.0)):
            delay = backoff_delay(attempt, base_seconds=BASE, cap_seconds=CAP, rng=rng)
            assert nominal / 2 <= delay <= nominal, (attempt, delay)


def test_backoff_is_capped() -> None:
    for seed in range(25):
        delay = backoff_delay(50, base_seconds=BASE, cap_seconds=CAP, rng=random.Random(seed))
        assert CAP / 2 <= delay <= CAP


def test_backoff_never_returns_zero() -> None:
    """A near-zero sleep would make retries a busy loop."""
    for attempt in range(1, 10):
        for seed in range(10):
            delay = backoff_delay(
                attempt, base_seconds=0.001, cap_seconds=1.0, rng=random.Random(seed)
            )
            assert delay > 0


def test_backoff_is_deterministic_for_a_given_seed() -> None:
    first = backoff_delay(3, base_seconds=BASE, cap_seconds=CAP, rng=random.Random(7))
    second = backoff_delay(3, base_seconds=BASE, cap_seconds=CAP, rng=random.Random(7))
    assert first == second


def test_backoff_jitter_actually_spreads() -> None:
    """Same attempt number, different seeds: the point of jitter is variance."""
    rng = random.Random(0)
    delays = {
        backoff_delay(4, base_seconds=BASE, cap_seconds=CAP, rng=random.Random(seed))
        for seed in range(20)
    }
    assert len(delays) > 1
    # ...and all still inside the nominal window.
    assert all(8.0 <= delay <= 16.0 for delay in delays)
    assert rng is not None


@pytest.mark.parametrize("attempts", [0, -1])
def test_backoff_rejects_non_positive_attempts(attempts: int) -> None:
    with pytest.raises(ValueError, match="attempts"):
        backoff_delay(attempts, base_seconds=BASE, cap_seconds=CAP)


def test_backoff_rejects_bad_configuration() -> None:
    with pytest.raises(ValueError, match="base_seconds"):
        backoff_delay(1, base_seconds=0, cap_seconds=CAP)
    with pytest.raises(ValueError, match="cap_seconds"):
        backoff_delay(1, base_seconds=10.0, cap_seconds=5.0)


# ── drift correction ────────────────────────────────────────────────────────


def test_on_time_run_advances_from_the_scheduled_time_not_completion() -> None:
    """A slow probe must not permanently stretch a monitor's interval."""
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    scheduled_due = now - timedelta(seconds=1)
    assert next_run_after(scheduled_due, 60, now) == scheduled_due + timedelta(seconds=60)


def test_phase_is_preserved_across_iterations() -> None:
    """Ten on-time runs of a 60s monitor stay exactly 60s apart, with no creep."""
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    due = now - timedelta(seconds=1)
    expected_gap = 60

    for _ in range(10):
        following = next_run_after(due, expected_gap, now)
        assert (following - due).total_seconds() == expected_gap
        # Simulate the probe taking 250ms: `now` drifts forward, schedule must not.
        now = due + timedelta(seconds=1, milliseconds=250)
        due = following


def test_late_run_snaps_forward_instead_of_firing_a_backlog() -> None:
    """One missed hour must not enqueue 60 immediate probes."""
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    scheduled_due = now - timedelta(hours=1)

    following = next_run_after(scheduled_due, 60, now)
    assert following == now + timedelta(seconds=60), "must snap to now + interval"
    assert following > now


def test_boundary_case_where_candidate_equals_now_snaps() -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    scheduled_due = now - timedelta(seconds=60)

    # due + 60 == now exactly: not in the future, so treat as late.
    assert next_run_after(scheduled_due, 60, now) == now + timedelta(seconds=60)


def test_future_candidate_is_kept() -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    scheduled_due = now + timedelta(seconds=30)
    assert next_run_after(scheduled_due, 60, now) == scheduled_due + timedelta(seconds=60)


def test_rejects_non_positive_interval() -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match="interval_seconds"):
        next_run_after(now, 0, now)
