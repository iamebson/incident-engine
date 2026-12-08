"""M8: the dead-man's switch — the one alert that must survive this service dying."""

from __future__ import annotations

import httpx
import pytest

from incident_engine.services.deadman import DeadmanSwitch


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Recorder:
    """A mock transport that records pings and can fail on demand."""

    def __init__(self, *, status_code: int = 200, raises: bool = False) -> None:
        self.calls: list[str] = []
        self.status_code = status_code
        self.raises = raises

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        if self.raises:
            raise httpx.ConnectError("upstream is gone")
        return httpx.Response(self.status_code)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def build(
    recorder: Recorder, clock: FakeClock, *, url: str | None = "https://hc-ping.test/abc"
) -> DeadmanSwitch:
    return DeadmanSwitch(
        url,
        client=recorder.client(),
        interval_seconds=60.0,
        clock=clock,
    )


async def test_disabled_without_a_url_does_nothing() -> None:
    recorder = Recorder()
    switch = build(recorder, FakeClock(), url=None)

    assert switch.enabled is False
    assert await switch.maybe_ping() is False
    assert recorder.calls == []


async def test_it_pings_when_due() -> None:
    recorder = Recorder()
    clock = FakeClock()
    switch = build(recorder, clock)

    assert await switch.maybe_ping() is True
    assert recorder.calls == ["https://hc-ping.test/abc"]
    assert switch.attempts == 1
    assert switch.failures == 0


async def test_it_throttles_within_the_interval() -> None:
    """Otherwise a fast worker loop would hammer the watcher."""
    recorder = Recorder()
    clock = FakeClock()
    switch = build(recorder, clock)

    await switch.maybe_ping()
    clock.advance(30)
    assert await switch.maybe_ping() is False
    assert len(recorder.calls) == 1

    clock.advance(31)
    assert await switch.maybe_ping() is True
    assert len(recorder.calls) == 2


async def test_a_failing_ping_is_recorded_and_never_raised() -> None:
    """The safety net must not become the reason the worker stops working."""
    recorder = Recorder(raises=True)
    clock = FakeClock()
    switch = build(recorder, clock)

    assert await switch.maybe_ping() is True, "the attempt still counts"
    assert switch.failures == 1
    assert switch.consecutive_failures == 1


async def test_a_rejected_ping_counts_as_a_failure() -> None:
    recorder = Recorder(status_code=500)
    switch = build(recorder, FakeClock())

    await switch.maybe_ping()
    assert switch.failures == 1
    assert switch.consecutive_failures == 1


async def test_recovery_resets_the_failure_streak() -> None:
    recorder = Recorder(raises=True)
    clock = FakeClock()
    switch = build(recorder, clock)

    await switch.maybe_ping()
    assert switch.consecutive_failures == 1

    recorder.raises = False
    clock.advance(61)
    await switch.maybe_ping()

    assert switch.consecutive_failures == 0
    assert switch.failures == 1, "the historical count is kept"
    assert switch.attempts == 2


async def test_a_hanging_ping_does_not_cause_a_retry_storm() -> None:
    """The timestamp is recorded *before* the request, deliberately.

    If it were set after, every iteration during an upstream outage would fire
    another ping — turning a dead watcher into a load problem at the worst moment.
    """

    class SlowRecorder(Recorder):
        def handler(self, request: httpx.Request) -> httpx.Response:
            self.calls.append(str(request.url))
            raise httpx.ReadTimeout("no response")

    recorder = SlowRecorder()
    clock = FakeClock(start=0.0)
    switch = build(recorder, clock)

    # The clock does not advance between calls, simulating a ping that is still
    # in flight when the loop comes back around.
    assert await switch.maybe_ping() is True
    for _ in range(5):
        assert await switch.maybe_ping() is False
    assert len(recorder.calls) == 1, "one attempt per interval, not one per loop"


@pytest.mark.parametrize("status_code", [200, 202, 204])
async def test_any_2xx_is_success(status_code: int) -> None:
    recorder = Recorder(status_code=status_code)
    switch = build(recorder, FakeClock())

    await switch.maybe_ping()
    assert switch.failures == 0
