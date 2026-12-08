"""The worker loop.

Failure handling is deliberately split in two, and the split is the interesting
part of this module:

* **A probe that completes** — success, timeout, connection refused — is recorded
  as a check result and resets the retry counter. It is data about the target.
* **An exception escaping us** — a bug, broken config, database failure — is an
  execution failure. It increments `lease_attempts`, schedules a jittered retry,
  and eventually dead-letters.

Retrying a failing probe would be actively harmful: it would double-report
failures and corrupt the consecutive-failure counter that decides when an
incident opens. See ADR 0005.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import time
from datetime import UTC, datetime

import httpx
import structlog

from incident_engine import __version__
from incident_engine.config import Settings, get_settings
from incident_engine.db import get_session_factory
from incident_engine.logging_setup import configure_logging
from incident_engine.realtime import PUBLIC_CHANNEL, get_backplane
from incident_engine.services.alerting import dispatch_once
from incident_engine.services.deadman import DeadmanSwitch
from incident_engine.services.heartbeat import beat
from incident_engine.services.outbox import relay_once
from incident_engine.worker.prober import probe_monitor
from incident_engine.worker.scheduling import (
    ClaimedMonitor,
    claim_due_monitors,
    complete_probe,
    record_execution_failure,
)

log = structlog.get_logger("incident_engine.worker")


def default_owner() -> str:
    """Stable, human-readable lease holder: `hostname:pid`."""
    return f"{socket.gethostname()}:{os.getpid()}"


class Worker:
    """Claim → probe → record loop."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        owner: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.owner = owner or self.settings.worker_owner or default_owner()
        self._client = client
        self._owns_client = client is None
        self._stop = asyncio.Event()
        self._deadman: DeadmanSwitch | None = None
        self._started_at = datetime.now(UTC)
        self._last_beat: float | None = None
        self.stats: dict[str, int] = {
            "claimed": 0,
            "completed": 0,
            "failed": 0,
            "dead_lettered": 0,
            "published": 0,
            "alerts_sent": 0,
        }

    # ── lifecycle ────────────────────────────────────────────────────────────

    def request_stop(self) -> None:
        """Ask the loop to finish the current batch and exit."""
        self._stop.set()

    def install_signal_handlers(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Stop cleanly on SIGINT/SIGTERM.

        Windows event loops do not implement `add_signal_handler`, so fall back to
        `signal.signal`, which is only legal on the main thread.
        """
        target = loop or asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                target.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError, AttributeError):
                try:
                    signal.signal(sig, lambda *_: self.request_stop())
                except (ValueError, OSError):
                    log.warning("worker.signal_unavailable", signal=sig.name)

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            # One pooled client for the whole worker: connection reuse across
            # probes is most of the difference between a prober that scales and
            # one that spends its time in TCP handshakes.
            self._client = httpx.AsyncClient(headers={"User-Agent": "incident-engine-prober/0.1"})
        return self._client

    # ── one iteration ────────────────────────────────────────────────────────

    async def claim(self) -> list[ClaimedMonitor]:
        async with get_session_factory()() as session:
            claims = await claim_due_monitors(
                session,
                owner=self.owner,
                batch_size=self.settings.claim_batch_size,
                lease_grace_seconds=self.settings.lease_grace_seconds,
            )
            # Commit makes the leases visible to other workers. An uncommitted
            # claim is a claim that never happened.
            await session.commit()
            return claims

    async def process(self, claim: ClaimedMonitor) -> None:
        client = await self._http()
        try:
            outcome = await probe_monitor(client, claim.monitor)
        except Exception as exc:  # becomes an execution failure
            await self._record_failure(claim, exc)
            return

        try:
            async with get_session_factory()() as session:
                await complete_probe(
                    session,
                    claim=claim,
                    outcome=outcome,
                    vantage=self.settings.worker_vantage,
                )
                await session.commit()
            self.stats["completed"] += 1
            log.info(
                "probe.completed",
                monitor_id=str(claim.monitor.id),
                ok=outcome.ok,
                status_code=outcome.status_code,
                latency_ms=outcome.latency_ms,
            )
        except Exception as exc:
            await self._record_failure(claim, exc)

    async def _record_failure(self, claim: ClaimedMonitor, exc: BaseException) -> None:
        """Record an execution failure in its own session.

        A separate session on purpose: if the failure came from a broken database
        transaction, the original session is unusable and would roll back the very
        bookkeeping that lets us retry.
        """
        self.stats["failed"] += 1
        error = f"{type(exc).__name__}: {exc}"
        log.error(
            "probe.execution_failed",
            monitor_id=str(claim.monitor.id),
            error=error,
        )
        try:
            async with get_session_factory()() as session:
                dead_lettered = await record_execution_failure(
                    session, claim=claim, error=error, settings=self.settings
                )
                await session.commit()
        except Exception:
            log.exception("probe.failure_unrecorded", monitor_id=str(claim.monitor.id))
            return

        if dead_lettered:
            self.stats["dead_lettered"] += 1
            log.error(
                "probe.dead_lettered",
                monitor_id=str(claim.monitor.id),
                attempts=claim.attempts + 1,
                parked_seconds=self.settings.dead_letter_park_seconds,
            )

    async def relay(self) -> int:
        """Publish pending outbox events.

        Runs on every iteration, not just when work was claimed, because events
        are also produced by the HTTP API (manual incidents, timeline updates).
        """
        async with get_session_factory()() as session:
            outcome = await relay_once(session, limit=self.settings.outbox_batch_size)
            await session.commit()

        # After the commit: a payload that rolled back must never reach a
        # subscriber, and the sequence number it carries must already exist in
        # stream_events for replay to be able to resume from it.
        backplane = get_backplane()
        for payload in outcome.payloads:
            # Each payload carries the channel it belongs to: public-safe events
            # are published to `status`, everything to `internal`.
            await backplane.publish(str(payload.get("channel", PUBLIC_CHANNEL)), payload)

        self.stats["published"] += outcome.published
        return outcome.published

    async def send_heartbeat(self) -> None:
        """Record liveness, throttled to one write per `worker_heartbeat_seconds`.

        Throttled because the loop can spin quickly when there is work, and an
        upsert per iteration would be a database write per probe. A failure here is
        logged and swallowed: not being able to *report* liveness must not stop the
        worker from doing the work it is alive for.
        """
        now = time.monotonic()
        if (
            self._last_beat is not None
            and now - self._last_beat < self.settings.worker_heartbeat_seconds
        ):
            return
        self._last_beat = now

        try:
            async with get_session_factory()() as session:
                await beat(
                    session,
                    worker_id=self.owner,
                    hostname=socket.gethostname(),
                    version=__version__,
                    started_at=self._started_at,
                    stats=dict(self.stats),
                )
                await session.commit()
        except Exception as exc:
            log.warning("worker.heartbeat_failed", error=str(exc))

    async def ping_deadman(self) -> None:
        """Tell the external watcher this process is alive. Never raises."""
        if not self.settings.deadman_ping_url:
            return
        if self._deadman is None:
            self._deadman = DeadmanSwitch(
                self.settings.deadman_ping_url,
                client=await self._http(),
                interval_seconds=self.settings.deadman_ping_seconds,
            )
        await self._deadman.maybe_ping()

    async def dispatch_alerts(self) -> int:
        """Send any alert deliveries that have come due."""
        client = await self._http()
        outcome = await dispatch_once(client, settings=self.settings)
        self.stats["alerts_sent"] += outcome.sent
        if outcome.claimed:
            log.info(
                "alerts.dispatched",
                claimed=outcome.claimed,
                sent=outcome.sent,
                retrying=outcome.retrying,
                dead=outcome.dead,
                skipped=outcome.skipped,
            )
        return outcome.sent

    async def run_once(self) -> int:
        """Claim and process one batch, then publish events and send alerts."""
        claims = await self.claim()
        if not claims:
            # The idle path is the common one — a worker with nothing due spends
            # nearly all of its life here — so liveness must be reported here too,
            # or a perfectly healthy idle worker would look dead.
            await self.relay()
            await self.dispatch_alerts()
            await self.send_heartbeat()
            await self.ping_deadman()
            return 0

        self.stats["claimed"] += len(claims)
        semaphore = asyncio.Semaphore(max(1, self.settings.worker_concurrency))

        async def _guarded(claim: ClaimedMonitor) -> None:
            async with semaphore:
                await self.process(claim)

        # One monitor's failure must never abort the batch. Each `process` opens
        # and commits its own transaction, so a rollback is local to one probe.
        await asyncio.gather(*(_guarded(claim) for claim in claims), return_exceptions=True)

        # Relay after the probes so their events go out in the same iteration,
        # then send alerts. Order matters: relay must commit before an alert can
        # reference an incident a subscriber has not yet been told about.
        await self.relay()
        await self.dispatch_alerts()

        # Liveness last: the worker has finished a full iteration, which is the
        # most honest definition of "alive" available.
        await self.send_heartbeat()
        await self.ping_deadman()
        return len(claims)

    async def _sleep_until_idle(self) -> None:
        # Wake immediately if stop was requested; otherwise sleep out the idle
        # interval. Both outcomes are normal, so neither is an error.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                self._stop.wait(), timeout=self.settings.worker_idle_sleep_seconds
            )

    async def run(self) -> None:
        log.info(
            "worker.started",
            owner=self.owner,
            vantage=self.settings.worker_vantage,
            concurrency=self.settings.worker_concurrency,
            batch_size=self.settings.claim_batch_size,
        )
        try:
            while not self._stop.is_set():
                try:
                    processed = await self.run_once()
                except Exception:  # the loop must survive its own bugs
                    log.exception("worker.iteration_failed")
                    processed = 0

                if processed == 0:
                    await self._sleep_until_idle()
        finally:
            await self.close()
            log.info("worker.stopped", **self.stats)


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    settings.validate_for_runtime()

    async def _run() -> None:
        worker = Worker(settings)
        worker.install_signal_handlers()
        await worker.run()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        return 130
    return 0
