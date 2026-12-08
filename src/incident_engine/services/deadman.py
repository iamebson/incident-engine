"""The outbound half of a dead-man's switch.

A monitor that lives inside the service it monitors cannot report that the service
is gone: if the process dies, so does the alert. The fix is a **third party that
expects to hear from us** — the worker pings an external endpoint
(healthchecks.io or similar) on a schedule, and that service alerts when the pings
stop. Silence is the signal.

This module is only the pinging side: throttled, never raising, and cheap enough to
call on every loop iteration.

Two details matter:

* **The timestamp is recorded before the request.** A ping that hangs must not
  cause the next iteration to fire another one, or a dead upstream turns into a
  request storm at exactly the moment the service is least healthy.
* **A failed ping is logged and swallowed.** The dead-man's switch is a safety
  net; it must never be the reason the worker stops doing its actual job.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import structlog

log = structlog.get_logger("incident_engine.deadman")


class DeadmanSwitch:
    def __init__(
        self,
        url: str | None,
        *,
        client: httpx.AsyncClient,
        interval_seconds: float = 60.0,
        timeout_seconds: float = 5.0,
        clock: Any = time.monotonic,
    ) -> None:
        self._url = url
        self._client = client
        self._interval = interval_seconds
        self._timeout = timeout_seconds
        self._clock = clock
        self._last_attempt: float | None = None
        self.attempts = 0
        self.failures = 0
        self.consecutive_failures = 0

    @property
    def enabled(self) -> bool:
        return bool(self._url)

    async def maybe_ping(self) -> bool:
        """Ping if due. Returns True when a ping was attempted this call.

        Never raises: the caller is a worker loop that has real work to do.
        """
        if not self._url:
            return False

        now = self._clock()
        if self._last_attempt is not None and now - self._last_attempt < self._interval:
            return False

        # Before the await, deliberately. See the module docstring.
        self._last_attempt = now
        self.attempts += 1

        try:
            response = await self._client.get(self._url, timeout=self._timeout)
        except Exception as exc:
            self.failures += 1
            self.consecutive_failures += 1
            log.warning(
                "deadman.ping_failed",
                error=str(exc),
                consecutive_failures=self.consecutive_failures,
            )
            return True

        if response.status_code >= 300:
            self.failures += 1
            self.consecutive_failures += 1
            log.warning(
                "deadman.ping_rejected",
                status_code=response.status_code,
                consecutive_failures=self.consecutive_failures,
            )
            return True

        if self.consecutive_failures:
            log.info("deadman.recovered", after_failures=self.consecutive_failures)
        self.consecutive_failures = 0
        return True
