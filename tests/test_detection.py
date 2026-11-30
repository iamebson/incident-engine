"""The monitor state machine — pure unit tests.

The transitions here decide whether humans get woken up, so the interesting
cases are the ones a naive implementation gets wrong: single blips, premature
recovery, and counters not resetting.
"""

from __future__ import annotations

import pytest

from incident_engine.detection import (
    CounterState,
    aggregate_status,
    fold_check,
    fold_sequence,
    transition_kind,
)

# Policy used by most tests: 3 failures to declare DOWN, 2 successes to recover.
N, M = 3, 2


def fold(state: CounterState, ok: bool, *, n: int = N, m: int = M) -> CounterState:
    return fold_check(state, ok=ok, failures_to_open=n, successes_to_close=m)


def test_first_success_moves_unknown_to_up() -> None:
    state = fold(CounterState(), ok=True)
    assert state.current_status == "up"
    assert state.consecutive_successes == 1


def test_first_failure_moves_unknown_to_degraded() -> None:
    state = fold(CounterState(), ok=False)
    assert state.current_status == "degraded"
    assert state.consecutive_failures == 1


def test_requires_n_consecutive_failures_before_down() -> None:
    state = fold(CounterState(), ok=True)
    state = fold(state, ok=False)
    assert state.current_status == "degraded"
    state = fold(state, ok=False)
    assert state.current_status == "degraded", "two failures must not be enough at N=3"
    state = fold(state, ok=False)
    assert state.current_status == "down"


def test_failure_count_resets_after_a_success() -> None:
    state = fold(CounterState(), ok=False)
    state = fold(state, ok=False)
    state = fold(state, ok=True)  # the blip ends
    assert state.consecutive_failures == 0
    assert state.current_status == "up"

    # The streak must start over: two more failures are not the third of a run.
    state = fold(state, ok=False)
    state = fold(state, ok=False)
    assert state.current_status == "degraded", "counter did not reset across the success"


def test_degraded_clears_on_a_single_success() -> None:
    state = fold(CounterState(), ok=False)
    assert state.current_status == "degraded"
    state = fold(state, ok=True)
    assert state.current_status == "up"


def test_down_requires_m_successes_to_recover() -> None:
    state = CounterState(current_status="down", consecutive_failures=N)
    state = fold(state, ok=True)
    assert state.current_status == "down", "one good check must not close an incident"
    assert state.consecutive_successes == 1
    state = fold(state, ok=True)
    assert state.current_status == "up"


def test_still_failing_while_down_stays_down() -> None:
    state = CounterState(current_status="down", consecutive_failures=N)
    state = fold(state, ok=False)
    assert state.current_status == "down"
    assert state.consecutive_failures == N + 1


def test_successes_reset_when_a_recovery_attempt_fails() -> None:
    state = CounterState(current_status="down", consecutive_failures=N)
    state = fold(state, ok=True)  # 1 of 2 needed
    assert state.consecutive_successes == 1
    state = fold(state, ok=False)  # recovery aborted
    assert state.consecutive_successes == 0
    assert state.current_status == "down"

    # Needs the full M again, not just one more.
    state = fold(state, ok=True)
    assert state.current_status == "down"
    state = fold(state, ok=True)
    assert state.current_status == "up"


def test_policy_parameters_are_respected() -> None:
    # A twitchy policy: open on the first failure, close on the first success.
    state = fold(CounterState(), ok=False, n=1, m=1)
    assert state.current_status == "down"
    state = fold(state, ok=True, n=1, m=1)
    assert state.current_status == "up"


def test_fold_is_pure_and_returns_a_new_object() -> None:
    original = CounterState()
    result = fold(original, ok=True)
    assert original.current_status == "unknown", "fold_check must not mutate its input"
    assert result is not original


def test_fold_sequence_orders_matter() -> None:
    # Three failures then a success is not the same as a success then three
    # failures: the first ends DOWN, the second ends DOWN too but for a
    # different reason (3-in-a-row after reset). Both must be DOWN here.
    assert (
        fold_sequence(
            CounterState(), [False, False, False, True], failures_to_open=N, successes_to_close=M
        ).current_status
        == "down"
    )
    assert (
        fold_sequence(
            CounterState(), [False, False, False], failures_to_open=N, successes_to_close=M
        ).current_status
        == "down"
    )
    # Interleaved failures never reach a 3-run, so the monitor stays degraded.
    assert (
        fold_sequence(
            CounterState(),
            [False, False, True, False, False],
            failures_to_open=N,
            successes_to_close=M,
        ).current_status
        == "degraded"
    )


def test_rejects_invalid_policy() -> None:
    with pytest.raises(ValueError):
        fold_check(CounterState(), ok=True, failures_to_open=0, successes_to_close=1)
    with pytest.raises(ValueError):
        fold_check(CounterState(), ok=True, failures_to_open=1, successes_to_close=0)


def test_rejects_invalid_state() -> None:
    with pytest.raises(ValueError, match="invalid monitor status"):
        CounterState(current_status="exploded")
    with pytest.raises(ValueError, match="cannot be negative"):
        CounterState(consecutive_failures=-1)


# ── aggregation: how vantage opinions become one monitor status ─────────────


@pytest.mark.parametrize("status", ["unknown", "up", "degraded", "down"])
def test_single_vantage_with_quorum_one_mirrors_its_status(status: str) -> None:
    """The default configuration must behave exactly like the pre-quorum code."""
    assert aggregate_status([status], 1) == status


def test_quorum_requires_enough_down_votes() -> None:
    assert aggregate_status(["down", "down", "up"], 2) == "down"
    assert aggregate_status(["down", "up", "up"], 2) == "up"


def test_unanimous_failure_is_down() -> None:
    assert aggregate_status(["down", "down", "down"], 3) == "down"


def test_insufficient_reporting_is_not_health() -> None:
    """One vantage reporting when two are required is absence of evidence.

    Returning "up" here would clear an incident on a single flaky reporter.
    """
    assert aggregate_status(["down"], 2) is None
    assert aggregate_status([], 1) is None
    assert aggregate_status(["up"], 3) is None


def test_split_vote_with_a_degraded_vantage_is_degraded() -> None:
    assert aggregate_status(["down", "up", "degraded"], 2) == "degraded"


def test_contested_vote_is_degraded_not_unknown() -> None:
    """Half the vantages cannot reach it: that is a problem, not an absence of data."""
    assert aggregate_status(["down", "up"], 2) == "degraded"
    assert aggregate_status(["down", "unknown"], 2) == "degraded"


def test_no_evidence_at_all_is_unknown() -> None:
    assert aggregate_status(["unknown", "unknown"], 2) == "unknown"


def test_all_unknown_stays_unknown() -> None:
    assert aggregate_status(["unknown", "unknown"], 2) == "unknown"


def test_aggregate_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="quorum_required"):
        aggregate_status(["down"], 0)
    with pytest.raises(ValueError, match="invalid vantage status"):
        aggregate_status(["nonsense"], 1)


# ── transitions: what an aggregate change means for incidents ──────────────


@pytest.mark.parametrize("previous", ["up", "degraded", "unknown"])
def test_entering_down_opens(previous: str) -> None:
    assert transition_kind(previous, "down") == "open"


def test_already_down_is_not_a_new_incident() -> None:
    assert transition_kind("down", "down") == "none"


@pytest.mark.parametrize("current", ["up", "degraded", "unknown"])
def test_leaving_down_closes(current: str) -> None:
    assert transition_kind("down", current) == "close"


@pytest.mark.parametrize(
    ("previous", "current"), [("up", "degraded"), ("degraded", "up"), ("unknown", "up")]
)
def test_soft_changes_are_not_incidents(previous: str, current: str) -> None:
    """DEGRADED exists so a single slow check does not page anyone."""
    assert transition_kind(previous, current) == "none"
