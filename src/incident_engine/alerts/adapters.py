"""Alert delivery: message rendering and per-provider adapters.

Email deliberately goes over an HTTP API rather than SMTP. Render's free tier
blocks outbound ports 25/465/587, so an SMTP implementation would work locally and
fail silently in the deployment it was built for — the kind of bug that only shows
up where you can least afford it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx


class ChannelError(RuntimeError):
    """A channel rejected the message. Retryable unless the status code says not."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        # 4xx means we sent something wrong; retrying it will not help and would
        # burn the delivery's attempts on a permanent error.
        if self.status_code is None:
            return True
        return not 400 <= self.status_code < 500 or self.status_code in (408, 429)


@dataclass(frozen=True, slots=True)
class AlertMessage:
    """Provider-agnostic description of what happened."""

    incident_id: str
    title: str
    severity: str
    status: str
    monitor_name: str | None
    body: str
    step_index: int = 0
    public_url: str | None = None

    def as_text(self) -> str:
        lines = [
            f"[{self.severity.upper()}] {self.title}",
            f"Status: {self.status}",
        ]
        if self.monitor_name:
            lines.append(f"Monitor: {self.monitor_name}")
        lines.append("")
        lines.append(self.body)
        if self.public_url:
            lines.append("")
            lines.append(self.public_url)
        return "\n".join(lines)


def sign_payload(secret: str, timestamp: int, body: bytes) -> str:
    """HMAC over `timestamp.body`.

    The timestamp is inside the signed material so a captured request cannot be
    replayed later: a receiver that rejects old timestamps makes the signature
    time-bound.
    """
    return hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()


async def _post(client: httpx.AsyncClient, url: str, **kwargs: Any) -> None:
    try:
        response = await client.post(url, **kwargs)
    except httpx.HTTPError as exc:
        raise ChannelError(f"{type(exc).__name__}: {exc}") from exc
    if response.status_code >= 300:
        raise ChannelError(
            f"channel returned {response.status_code}", status_code=response.status_code
        )


async def send_slack(
    client: httpx.AsyncClient, config: dict[str, Any], message: AlertMessage
) -> None:
    url = config.get("webhook_url")
    if not url:
        raise ChannelError("slack channel is missing webhook_url")
    await _post(client, url, json={"text": message.as_text()})


async def send_discord(
    client: httpx.AsyncClient, config: dict[str, Any], message: AlertMessage
) -> None:
    url = config.get("webhook_url")
    if not url:
        raise ChannelError("discord channel is missing webhook_url")
    await _post(client, url, json={"content": message.as_text()})


async def send_webhook(
    client: httpx.AsyncClient, config: dict[str, Any], message: AlertMessage
) -> None:
    url = config.get("url")
    if not url:
        raise ChannelError("webhook channel is missing url")

    timestamp = int(time.time())
    body = json.dumps(
        {
            "incident_id": message.incident_id,
            "title": message.title,
            "severity": message.severity,
            "status": message.status,
            "monitor_name": message.monitor_name,
            "body": message.body,
            "step_index": message.step_index,
            "public_url": message.public_url,
        },
        separators=(",", ":"),
    ).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "X-Incident-Timestamp": str(timestamp),
    }
    secret = config.get("secret")
    if secret:
        headers["X-Incident-Signature"] = f"sha256={sign_payload(secret, timestamp, body)}"

    await _post(client, url, content=body, headers=headers)


async def send_email(
    client: httpx.AsyncClient, config: dict[str, Any], message: AlertMessage
) -> None:
    endpoint = config.get("endpoint")
    to = config.get("to")
    if not endpoint or not to:
        raise ChannelError("email channel is missing endpoint or to")

    headers = {"Content-Type": "application/json"}
    api_key = config.get("api_key")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    await _post(
        client,
        endpoint,
        headers=headers,
        json={
            "from": config.get("from", "alerts@incident-engine.local"),
            "to": [to] if isinstance(to, str) else to,
            "subject": f"[{message.severity.upper()}] {message.title}",
            "text": message.as_text(),
        },
    )


ADAPTERS = {
    "slack": send_slack,
    "discord": send_discord,
    "webhook": send_webhook,
    "email": send_email,
}


async def deliver(
    client: httpx.AsyncClient,
    *,
    kind: str,
    config: dict[str, Any],
    message: AlertMessage,
) -> None:
    """Send via the adapter for `kind`. Raises ChannelError on failure.

    The timeout is owned by the caller's httpx client, not passed here: one place
    to configure it, and no way for a caller to pass a value that the transport
    silently ignores.
    """
    adapter = ADAPTERS.get(kind)
    if adapter is None:
        raise ChannelError(f"unknown channel kind: {kind!r}")
    try:
        await adapter(client, config, message)
    except httpx.TimeoutException as exc:
        raise ChannelError("timed out") from exc
