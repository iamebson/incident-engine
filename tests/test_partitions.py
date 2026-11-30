"""Month arithmetic for partition management — pure unit tests, no database.

This is the logic that would otherwise only be exercised once a month in
production, so it gets exhaustive boundary coverage.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime

import pytest

from incident_engine.partitions import month_range, month_sequence


def test_month_range_starts_and_ends_on_boundaries() -> None:
    rng = month_range(2026, 11)
    assert rng.name == "check_results_y2026m11"
    assert rng.start == datetime(2026, 11, 1, tzinfo=UTC)
    assert rng.end == datetime(2026, 12, 1, tzinfo=UTC)


def test_month_range_handles_december_rollover() -> None:
    rng = month_range(2026, 12)
    assert rng.end == datetime(2027, 1, 1, tzinfo=UTC)


def test_month_range_handles_leap_february() -> None:
    # 2028 is a leap year; the end bound must still be 1 March.
    rng = month_range(2028, 2)
    assert rng.start == datetime(2028, 2, 1, tzinfo=UTC)
    assert rng.end == datetime(2028, 3, 1, tzinfo=UTC)
    assert (rng.end - rng.start).days == 29


def test_month_range_handles_common_year_february() -> None:
    rng = month_range(2026, 2)
    assert (rng.end - rng.start).days == 28


@pytest.mark.parametrize("month", [0, 13, -1])
def test_month_range_rejects_invalid_month(month: int) -> None:
    with pytest.raises(ValueError, match="month must be"):
        month_range(2026, month)


def test_month_range_sql_literals_are_quoted_timestamptz() -> None:
    rng = month_range(2026, 11)
    assert rng.start_sql == "'2026-11-01T00:00:00+00:00'::timestamptz"
    assert rng.end_sql == "'2026-12-01T00:00:00+00:00'::timestamptz"


def test_month_sequence_spans_the_requested_window() -> None:
    anchor = datetime(2026, 11, 30, 12, tzinfo=UTC)
    window = month_sequence(anchor, months_back=1, months_ahead=2)
    assert [rng.name for rng in window] == [
        "check_results_y2026m10",
        "check_results_y2026m11",
        "check_results_y2026m12",
        "check_results_y2027m01",
    ]


def test_month_sequence_rolls_back_across_a_year_boundary() -> None:
    window = month_sequence(datetime(2026, 1, 15, tzinfo=UTC), months_back=2, months_ahead=0)
    assert [rng.name for rng in window] == [
        "check_results_y2025m11",
        "check_results_y2025m12",
        "check_results_y2026m01",
    ]


def test_month_sequence_is_contiguous() -> None:
    window = month_sequence(datetime(2026, 6, 1, tzinfo=UTC), months_back=4, months_ahead=4)
    for previous, following in itertools.pairwise(window):
        # No gaps and no overlaps: each month ends exactly where the next begins.
        assert previous.end == following.start


def test_month_sequence_rejects_negative_offsets() -> None:
    with pytest.raises(ValueError):
        month_sequence(datetime(2026, 6, 1, tzinfo=UTC), months_back=-1)


def test_month_sequence_returns_a_single_month_when_window_is_zero() -> None:
    window = month_sequence(datetime(2026, 6, 1, tzinfo=UTC), months_back=0, months_ahead=0)
    assert len(window) == 1
    assert window[0].name == "check_results_y2026m06"
