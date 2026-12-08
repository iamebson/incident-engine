"""M8: the free-tier topology, where one process must be both API and worker."""

from __future__ import annotations

import asyncio

import pytest

from incident_engine.config import Settings
from incident_engine.main import EmbeddedWorker, _start_embedded_worker


class FakeWorker:
    """Stands in for the real Worker: records lifecycle calls, never probes."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.owner = "fake-worker"
        self.stopped = asyncio.Event()
        self.started = False
        self.stop_requests = 0

    def request_stop(self) -> None:
        self.stop_requests += 1
        self.stopped.set()

    async def run(self) -> None:
        self.started = True
        await self.stopped.wait()


def test_unit_no_embedded_worker_by_default() -> None:
    """Separate services is the right default; embedding is a free-tier concession."""
    assert Settings().embedded_worker is False


async def test_unit_embedded_worker_is_not_started_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import structlog

    settings = Settings(embedded_worker=False)
    result = await _start_embedded_worker(settings, structlog.get_logger())
    assert result is None


async def test_unit_embedded_worker_starts_and_stops_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It must be asked to stop, not just cancelled: an in-flight probe holds a
    lease, and abandoning it delays that monitor's next check."""
    import structlog

    import incident_engine.worker.runner as runner_module

    created: list[FakeWorker] = []

    def factory(settings: Settings) -> FakeWorker:
        worker = FakeWorker(settings)
        created.append(worker)
        return worker

    monkeypatch.setattr(runner_module, "Worker", factory)

    settings = Settings(embedded_worker=True, worker_idle_sleep_seconds=0.01)
    embedded = await _start_embedded_worker(settings, structlog.get_logger())

    assert isinstance(embedded, EmbeddedWorker)
    worker = created[0]

    # Let the loop reach its wait.
    for _ in range(50):
        if worker.started:
            break
        await asyncio.sleep(0.01)
    assert worker.started, "the loop should have started"

    await embedded.stop(budget=2)
    assert embedded.task.done()
    assert not embedded.task.cancelled(), "a graceful stop, not a cancel"
    assert worker.stop_requests == 1, "the loop is asked, not just cancelled"


async def test_unit_embedded_worker_stop_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wedged worker must not block shutdown forever."""
    import structlog

    import incident_engine.worker.runner as runner_module

    class Wedged(FakeWorker):
        async def run(self) -> None:
            self.started = True
            await asyncio.sleep(3600)  # ignores the stop request entirely

    monkeypatch.setattr(runner_module, "Worker", Wedged)

    settings = Settings(embedded_worker=True)
    embedded = await _start_embedded_worker(settings, structlog.get_logger())
    assert embedded is not None

    await asyncio.wait_for(embedded.stop(budget=0.2), timeout=5)
    assert embedded.task.cancelled() or embedded.task.done()


async def test_unit_a_failing_worker_does_not_break_the_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The API still serving the status page beats a dead process.

    The supervisor catches and logs the failure, so the task completes normally
    and the exception never reaches the event loop's default handler (which would
    print a traceback and, depending on configuration, take the process down).
    """
    import structlog

    import incident_engine.worker.runner as runner_module

    class Exploding(FakeWorker):
        async def run(self) -> None:
            raise RuntimeError("worker bug")

    monkeypatch.setattr(runner_module, "Worker", Exploding)

    settings = Settings(embedded_worker=True)
    embedded = await _start_embedded_worker(settings, structlog.get_logger())
    assert embedded is not None

    await asyncio.wait_for(embedded.task, timeout=2)
    assert embedded.task.done()
    assert embedded.task.exception() is None, "the supervisor consumed the failure"
