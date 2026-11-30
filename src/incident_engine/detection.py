"""Pure detection logic — no database, no I/O.

Everything here is a total function over plain values, which is deliberate: the
incident state machine is the highest-risk logic in the product, so it must be
testable exhaustively and fast. The database only stores the result.

M1 implements the status projection (unknown → up/degraded/down). M3 layers
incident opening/closing and multi-vantage quorum on top by comparing the status
*before* and *after* a fold — that is why this returns a new immutable state
rather than mutating one.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

MONITOR_STATUSES = ("unknown", "up", "degraded", "down")


@dataclass(frozen=True, slots=True)
class CounterState:
    """The mutable-by-replacement evaluation state for one monitor."""

    current_status: str = "unknown"
    consecutive_failures: int = 0
    consecutive_successes: int = 0

    def __post_init__(self) -> None:
        if self.current_status not in MONITOR_STATUSES:
            raise ValueError(f"invalid monitor status: {self.current_status!r}")
        if self.consecutive_failures < 0 or self.consecutive_successes < 0:
            raise ValueError("consecutive counters cannot be negative")


def fold_check(
    state: CounterState,
    *,
    ok: bool,
    failures_to_open: int,
    successes_to_close: int,
) -> CounterState:
    """Apply one probe result to the evaluation state.

    Hysteresis, asymmetric on purpose:

    * **Escalating** needs `failures_to_open` consecutive failures before the
      monitor is declared DOWN, so a single dropped packet is not an incident.
    * **Recovering** from DOWN needs `successes_to_close` consecutive successes,
      so a briefly-green blip does not close an incident prematurely.
    * **Degraded** is a soft signal and clears on the very first good check — the
      hysteresis that matters is on the incident boundary, not the soft state.
    """
    if failures_to_open < 1 or successes_to_close < 1:
        raise ValueError("failures_to_open and successes_to_close must be >= 1")

    if ok:
        successes = state.consecutive_successes + 1
        if state.current_status == "down":
            status = "up" if successes >= successes_to_close else "down"
        else:
            # Covers 'up', 'unknown' (first ever check) and 'degraded'.
            status = "up"
        return replace(
            state,
            current_status=status,
            consecutive_successes=successes,
            consecutive_failures=0,
        )

    failures = state.consecutive_failures + 1
    if failures >= failures_to_open:
        status = "down"
    elif state.current_status == "down":
        # Already down: a still-failing check must not "improve" the state.
        status = "down"
    else:
        status = "degraded"
    return replace(
        state,
        current_status=status,
        consecutive_failures=failures,
        consecutive_successes=0,
    )


def fold_sequence(
    state: CounterState,
    checks: list[bool],
    *,
    failures_to_open: int,
    successes_to_close: int,
) -> CounterState:
    """Fold an ordered list of results (oldest first)."""
    current = state
    for ok in checks:
        current = fold_check(
            current,
            ok=ok,
            failures_to_open=failures_to_open,
            successes_to_close=successes_to_close,
        )
    return current
