"""End-to-end smoke test: real server process, real Postgres, real HTTP.

Verifies the M0/M1 acceptance criteria that the in-process (ASGI) tests cannot:
that `alembic upgrade`, the CLI, `uvicorn`, and the HTTP surface actually work
together as separate processes.

Deliberately avoids piped stdio — all child output goes to log files — so it
works in constrained environments.

Run:  python scripts/smoke_test.py
Exit code 0 means every step passed.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.server
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
PORT = 8123
BASE = f"http://127.0.0.1:{PORT}"

# Shared secret for the signed deploy webhooks this script sends.
DEPLOY_SECRET = "smoke-deploy-secret"

# Webhook POSTs seen by the in-test receiver.
RECEIVED: list[dict] = []


class _Receiver(http.server.BaseHTTPRequestHandler):
    """Records alert deliveries. Proves the wire format, not just the call."""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        RECEIVED.append(
            {"headers": {key.lower(): value for key, value in self.headers.items()}, "body": body}
        )
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:  # keep the smoke output readable
        pass


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _decode(payload: str):
    """JSON when the body is JSON, raw text otherwise (e.g. the /docs HTML)."""
    try:
        return json.loads(payload) if payload else None
    except json.JSONDecodeError:
        return payload


def _request(method: str, path: str, *, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, _decode(response.read().decode())
    except urllib.error.HTTPError as error:
        return error.code, _decode(error.read().decode())


def main() -> int:
    if not _port_is_free(PORT):
        print(f"FAIL: port {PORT} is already in use")
        return 1

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="ie-smoke-"))
    log = open(workdir / "smoke.log", "w", encoding="utf-8")  # noqa: SIM115
    server = None
    api = None
    failures: list[str] = []

    def check(label: str, condition: bool, detail: str = "") -> None:
        if condition:
            print(f"  ok   {label}")
        else:
            print(f"  FAIL {label} {detail}")
            failures.append(label)

    try:
        # ── 1. PostgreSQL ───────────────────────────────────────────────────
        print("[1/14] starting embedded PostgreSQL")
        import embedded_postgres as ep

        server = ep.get_server(workdir / "pgdata", cleanup_mode="delete")
        server.ensure_postgres_running()
        admin_dsn = server.get_uri()

        import asyncio

        import asyncpg

        db_name = "incident_engine_smoke"

        async def create_db() -> None:
            connection = await asyncpg.connect(admin_dsn)
            try:
                await connection.execute(f'CREATE DATABASE "{db_name}"')
            finally:
                await connection.close()

        asyncio.run(create_db())
        raw = f"{admin_dsn.rsplit('/', 1)[0]}/{db_name}"
        url = "postgresql+asyncpg://" + raw.split("://", 1)[1]
        env = {
            **os.environ,
            "DATABASE_URL": url,
            "ENVIRONMENT": "local",
            # Deploy webhooks are signed in the smoke test, so the server must
            # know the secret it verifies against.
            "DEPLOY_WEBHOOK_SECRET": DEPLOY_SECRET,
        }
        print(f"  ok   postgres at {admin_dsn.rsplit('/', 1)[0]}")

        # ── 2. Migrations ───────────────────────────────────────────────────
        print("[2/14] alembic upgrade head")
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=log,
            check=False,
        )
        check("migrations applied", result.returncode == 0, f"exit {result.returncode}")

        # ── 3. Partition window ─────────────────────────────────────────────
        print("[3/14] cli ensure-partitions")
        part_log = (workdir / "partitions.txt").open("w", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "incident_engine.cli", "ensure-partitions"],
            cwd=ROOT,
            env=env,
            stdout=part_log,
            stderr=log,
            check=False,
        )
        part_log.close()
        check("partitions created", result.returncode == 0, f"exit {result.returncode}")
        print(f"       {(workdir / 'partitions.txt').read_text(encoding='utf-8').strip()}")

        # ── 4. API key via CLI ──────────────────────────────────────────────
        print("[4/14] cli create-key")
        key_file = workdir / "key.txt"
        key_out = key_file.open("w", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "incident_engine.cli", "create-key", "--name", "smoke"],
            cwd=ROOT,
            env=env,
            stdout=key_out,
            stderr=log,
            check=False,
        )
        key_out.close()
        check("api key minted", result.returncode == 0, f"exit {result.returncode}")
        api_key = key_file.read_text(encoding="utf-8").strip()
        check("key has expected prefix", api_key.startswith("ie_"), api_key[:8])
        auth = {"X-API-Key": api_key}

        # ── 5. Server ───────────────────────────────────────────────────────
        print(f"[5/14] starting uvicorn on :{PORT}")
        api = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "incident_engine.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(PORT),
            ],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=log,
        )
        ready = False
        for _ in range(60):
            if api.poll() is not None:
                break
            try:
                status, _ = _request("GET", "/healthz")
                if status == 200:
                    ready = True
                    break
            except (urllib.error.URLError, ConnectionError):
                pass
            time.sleep(0.5)
        check("server became healthy", ready)
        if not ready:
            raise RuntimeError("uvicorn never became healthy")

        # ── 6. HTTP flow ────────────────────────────────────────────────────
        print("[6/14] exercising the HTTP API")
        status, body = _request(
            "POST",
            "/api/v1/monitors",
            # Points back at this server's own /healthz, so the whole smoke test
            # is hermetic: no external network, no flaky third party.
            body={"name": "Smoke API", "url": f"{BASE}/healthz"},
            headers=auth,
        )
        check("create monitor -> 201", status == 201, str(status))
        monitor_id = (body or {}).get("id") or str(uuid.uuid4())
        check(
            "monitor state starts unknown",
            (body or {}).get("state", {}).get("current_status") == "unknown",
        )

        check_idem = {"Idempotency-Key": "smoke-batch-1"}
        check_body = {
            "checks": [
                {
                    "monitor_id": monitor_id,
                    "vantage": "smoke",
                    "checked_at": None,
                    "ok": True,
                    "status_code": 200,
                    "latency_ms": 88,
                }
            ]
        }
        from datetime import UTC, datetime

        check_body["checks"][0]["checked_at"] = datetime.now(UTC).isoformat()

        status, body = _request(
            "POST", "/api/v1/checks", body=check_body, headers={**auth, **check_idem}
        )
        check("ingest -> 202", status == 202, str(status))
        check("ingest accepted 1", (body or {}).get("accepted") == 1, str(body))

        status, body = _request(
            "POST", "/api/v1/checks", body=check_body, headers={**auth, **check_idem}
        )
        check("replay -> 200", status == 200, str(status))
        check("replay flagged", (body or {}).get("replayed") is True, str(body))
        check("replay did not duplicate", (body or {}).get("accepted") == 1, str(body))

        status, body = _request("GET", f"/api/v1/monitors/{monitor_id}/state", headers=auth)
        check("state is up", (body or {}).get("current_status") == "up", str(body))

        status, body = _request("GET", "/api/v1/public/status")
        check("public status -> 200", status == 200, str(status))
        check("public overall up", (body or {}).get("overall_status") == "up", str(body))
        check("public lists monitor", len((body or {}).get("monitors", [])) == 1, str(body))

        status, body = _request("GET", "/api/v1/monitors", headers={})
        check("no key -> 401", status == 401, str(status))

        status, _ = _request("GET", "/docs")
        check("openapi docs served", status == 200, str(status))

        # ── 7. Worker: the real scheduler → prober → ingest loop ────────────
        print("[7/14] running one worker batch against the live server")
        status, self_monitor = _request(
            "POST",
            "/api/v1/monitors",
            body={"name": "Self", "url": f"{BASE}/healthz", "interval_seconds": 60},
            headers=auth,
        )
        check("create self-monitor -> 201", status == 201, str(status))

        probe_log = workdir / "probe-once.txt"
        with probe_log.open("w", encoding="utf-8") as handle:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "incident_engine.cli",
                    "probe-once",
                    "--limit",
                    "5",
                    "--owner",
                    "smoke",
                ],
                cwd=ROOT,
                env=env,
                stdout=handle,
                stderr=log,
                check=False,
            )
        check("probe-once exit 0", result.returncode == 0, f"exit {result.returncode}")

        summary = probe_log.read_text(encoding="utf-8").strip()
        for line in summary.splitlines():
            print(f"       {line}")
        check("worker claimed a due monitor", "processed: 0" not in summary, summary)
        check("no execution failures", "failed=0" in summary, summary)

        self_id = (self_monitor or {}).get("id")
        status, body = _request("GET", f"/api/v1/monitors/{self_id}/state", headers=auth)
        check("worker-probed monitor is up", (body or {}).get("current_status") == "up", str(body))

        status, body = _request("GET", "/api/v1/checks/count", headers=auth)
        check("worker stored its own sample", (body or {}).get("total", 0) >= 2, str(body))

        # ── 8. Incidents: a failing monitor opens one, end to end ────────────
        print("[8/14] opening an incident from a failing monitor")
        status, _broken = _request(
            "POST",
            "/api/v1/monitors",
            body={
                "name": "Broken",
                # This path 404s, which is not the expected status — a completed
                # probe reporting failure, exactly what should open an incident.
                "url": f"{BASE}/does-not-exist",
                "interval_seconds": 10,
                # Open on the first failure so the smoke test needs one probe
                # rather than three 10-second waits.
                "consecutive_failures_to_open": 1,
                "min_dwell_seconds": 0,
            },
            headers=auth,
        )
        check("create failing monitor -> 201", status == 201, str(status))

        with probe_log.open("w", encoding="utf-8") as handle:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "incident_engine.cli",
                    "probe-once",
                    "--limit",
                    "5",
                    "--owner",
                    "smoke-incident",
                ],
                cwd=ROOT,
                env=env,
                stdout=handle,
                stderr=log,
                check=False,
            )
        check("failing probe exit 0", result.returncode == 0, f"exit {result.returncode}")
        for line in probe_log.read_text(encoding="utf-8").strip().splitlines():
            print(f"       {line}")

        status, body = _request("GET", "/api/v1/incidents?active_only=true", headers=auth)
        check("incidents -> 200", status == 200, str(status))
        incidents = body if isinstance(body, list) else []
        check("an incident opened", len(incidents) == 1, str(body))
        incident_id = incidents[0]["id"] if incidents else "missing"

        status, detail = _request("GET", f"/api/v1/incidents/{incident_id}", headers=auth)
        check("incident -> 200", status == 200, str(status))
        updates = (detail or {}).get("updates", [])
        check("incident has a timeline entry", len(updates) >= 1, str(detail))
        check("timeline names the vantages", "vantage" in str(updates), str(updates))

        status, public = _request("GET", "/api/v1/public/status")
        active = (public or {}).get("active_incidents", [])
        check("public status shows the incident", len(active) == 1, str(public))
        check("public incident is titled", bool(active and active[0].get("title")), str(active))
        check("public overall is down", (public or {}).get("overall_status") == "down", str(public))

        # ── 9. Alerting: incident → escalation → a real HTTP webhook ────────
        # The pytest suite fakes the transport (MockTransport). This drives the
        # whole path over a real socket with a real signature, which is the part
        # a fake cannot prove.
        print("[9/14] paging a real HTTP receiver")
        secret = "smoke-secret"
        receiver = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        hook_port = receiver.server_address[1]
        try:
            status, channel = _request(
                "POST",
                "/api/v1/alert-channels",
                body={
                    "name": "smoke-hook",
                    "kind": "webhook",
                    "config": {"url": f"http://127.0.0.1:{hook_port}/hook", "secret": secret},
                },
                headers=auth,
            )
            check("create alert channel -> 201", status == 201, str(status))

            status, policy = _request(
                "POST",
                "/api/v1/escalation-policies",
                body={
                    "name": "smoke-default",
                    "steps": [
                        {"channel_id": (channel or {}).get("id"), "delay_seconds": 0},
                        {"channel_id": (channel or {}).get("id"), "delay_seconds": 600},
                    ],
                },
                headers=auth,
            )
            check("create escalation policy -> 201", status == 201, str(status))
            check("policy has both rungs", len((policy or {}).get("steps", [])) == 2, str(policy))

            # A fresh failing monitor: a policy applies when an incident opens,
            # so the incident has to open after the policy exists.
            status, _ = _request(
                "POST",
                "/api/v1/monitors",
                body={
                    "name": "Broken 2",
                    "url": f"{BASE}/does-not-exist",
                    "interval_seconds": 10,
                    "consecutive_failures_to_open": 1,
                    "min_dwell_seconds": 0,
                },
                headers=auth,
            )
            check("create second failing monitor -> 201", status == 201, str(status))

            with probe_log.open("w", encoding="utf-8") as handle:
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "incident_engine.cli",
                        "probe-once",
                        "--limit",
                        "5",
                        "--owner",
                        "smoke-alert",
                    ],
                    cwd=ROOT,
                    env=env,
                    stdout=handle,
                    stderr=log,
                    check=False,
                )
            check("alert probe exit 0", result.returncode == 0, f"exit {result.returncode}")

            # The worker sends due alerts as part of its own loop, so the first
            # rung is already delivered by the time probe-once returns. That is
            # the whole path in one process: incident → schedule → real POST.
            status, ledger = _request("GET", "/api/v1/alert-deliveries?limit=10", headers=auth)
            rows = ledger if isinstance(ledger, list) else []
            check("incident scheduled the ladder", len(rows) == 2, str(ledger))
            check(
                "worker delivered the first rung",
                sorted(row["status"] for row in rows) == ["pending", "sent"],
                str(rows),
            )

            check("receiver got the webhook", len(RECEIVED) == 1, f"{len(RECEIVED)} request(s)")
            if RECEIVED:
                delivered = RECEIVED[0]
                payload = json.loads(delivered["body"])
                check(
                    "webhook carries the step index", payload.get("step_index") == 0, str(payload)
                )
                check("webhook carries the severity", bool(payload.get("severity")), str(payload))

                stamp = delivered["headers"].get("x-incident-timestamp", "")
                expected = hmac.new(
                    secret.encode(), f"{stamp}.".encode() + delivered["body"], hashlib.sha256
                ).hexdigest()
                check(
                    "webhook signature verifies",
                    delivered["headers"].get("x-incident-signature") == f"sha256={expected}",
                    delivered["headers"].get("x-incident-signature", "missing"),
                )

            # dispatch-once must not re-send what the worker already sent. This is
            # the duplicate-page property, checked across two processes.
            dispatch_log = workdir / "dispatch-once.txt"
            with dispatch_log.open("w", encoding="utf-8") as handle:
                result = subprocess.run(
                    [sys.executable, "-m", "incident_engine.cli", "dispatch-once"],
                    cwd=ROOT,
                    env=env,
                    stdout=handle,
                    stderr=log,
                    check=False,
                )
            summary = dispatch_log.read_text(encoding="utf-8").strip()
            for line in summary.splitlines():
                print(f"       {line}")
            check("dispatch-once exit 0", result.returncode == 0, f"exit {result.returncode}")
            check(
                "dispatch-once did not page twice",
                len(RECEIVED) == 1,
                f"{len(RECEIVED)} request(s)",
            )

            status, ledger = _request("GET", "/api/v1/alert-deliveries?limit=10", headers=auth)
            rows = ledger if isinstance(ledger, list) else []
            check(
                "second rung waits, is not sent early",
                sorted(row["status"] for row in rows) == ["pending", "sent"],
                str(rows),
            )

            # Resolving by hand must cancel the rung that has not fired yet.
            incident_id = rows[0]["incident_id"] if rows else "missing"
            status, _ = _request("POST", f"/api/v1/incidents/{incident_id}/resolve", headers=auth)
            check("manual resolve -> 200", status == 200, str(status))

            status, ledger = _request("GET", "/api/v1/alert-deliveries?limit=10", headers=auth)
            rows = ledger if isinstance(ledger, list) else []
            check(
                "manual resolve cancelled the remaining rung",
                sorted(row["status"] for row in rows) == ["cancelled", "sent"],
                str(rows),
            )
        finally:
            receiver.shutdown()
            receiver.server_close()

        # ── 9. SSE over real HTTP ───────────────────────────────────────────
        # The automated suite drives the SSE generator directly, because an ASGI
        # test transport buffers whole responses and an infinite stream hangs it.
        # That leaves the HTTP framing untested there, so it is checked here
        # against a real uvicorn process: headers, framing, and replay.
        print("[10/14] reading the live stream over HTTP")
        sse_lines: list[str] = []
        stream_request = urllib.request.Request(f"{BASE}/api/v1/public/stream")
        stream_request.add_header("Last-Event-ID", "0")
        stream_request.add_header("Accept", "text/event-stream")
        # Ask for gzip explicitly. The server excludes the stream from compression
        # because compressing it buffers frames and breaks incremental delivery; if
        # that exclusion is ever removed, urllib does not decompress and the frames
        # below stop parsing — so this line is the regression guard.
        stream_request.add_header("Accept-Encoding", "gzip")
        try:
            with urllib.request.urlopen(stream_request, timeout=15) as stream_response:
                content_type = stream_response.headers.get("content-type", "")
                check(
                    "stream content-type is event-stream",
                    "text/event-stream" in content_type,
                    content_type,
                )
                # Read just far enough to see one replayed event.
                for _ in range(16):
                    raw = stream_response.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\n")
                    sse_lines.append(line)
                    if line.startswith("data: "):
                        break
        except Exception as error:
            check("stream readable", False, str(error))

        check(
            "stream sent a frame id",
            any(line.startswith("id: ") for line in sse_lines),
            str(sse_lines),
        )
        check(
            "stream replayed the incident event",
            any("IncidentOpened" in line for line in sse_lines),
            str(sse_lines),
        )

        # ── 11. The built frontend ──────────────────────────────────────────
        # FastAPI serves web/dist when it exists, so the single free-tier service
        # is both the API and the status page. Skipped, not failed, when the
        # bundle was never built: the API must run without a frontend.
        bundle = ROOT / "web" / "dist" / "index.html"
        if bundle.is_file():
            print("[11/14] serving the built frontend")
            status, page = _request("GET", "/")
            check("frontend served at /", status == 200, str(status))
            check(
                "served page is the SPA shell",
                isinstance(page, str) and 'id="root"' in page,
                str(page)[:120],
            )

            status, body = _request("GET", "/api/v1/definitely-not-a-route")
            check("unknown API path -> 404", status == 404, str(status))
            check(
                "unknown API path is JSON, not the SPA",
                isinstance(body, dict),
                str(body)[:120],
            )

            # No blanket SPA fallback: an unknown page path must not answer 200,
            # or a probe pointed at a wrong URL would look healthy.
            status, _ = _request("GET", "/not-a-real-page")
            check("unknown page path -> 404", status == 404, str(status))
        else:
            print("[11/14] web/dist not built; skipping the frontend check")

        # ── 12. Deploy correlation ──────────────────────────────────────────
        # A signed deploy that fails must open an incident, and the retry-then-
        # succeed sequence must update one deploy row rather than creating two.
        print("[12/14] correlating a signed deploy with an incident")

        def post_deploy(status: str, *, sha: str, run_id: str) -> tuple[int, object]:
            payload = {
                "repo": "acme/smoke",
                "service": "smoke-api",
                "environment": "production",
                "sha": sha,
                "status": status,
                "actor": "smoke",
                "run_id": run_id,
                "run_url": f"{BASE}/runs/{run_id}",
            }
            body = json.dumps(payload, separators=(",", ":")).encode()
            stamp = int(time.time())
            signature = hmac.new(
                DEPLOY_SECRET.encode(), f"{stamp}.".encode() + body, hashlib.sha256
            ).hexdigest()

            request = urllib.request.Request(BASE + "/api/v1/deploys", data=body, method="POST")
            request.add_header("Content-Type", "application/json")
            request.add_header("X-Incident-Timestamp", str(stamp))
            request.add_header("X-Incident-Signature", f"sha256={signature}")
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, _decode(response.read().decode())
            except urllib.error.HTTPError as error:
                return error.code, _decode(error.read().decode())

        status, failed = post_deploy("failed", sha="abcdef1234567", run_id="1")
        check("signed failed deploy -> 201", status == 201, str(failed))
        check("failed deploy opened an incident", (failed or {}).get("incident_opened") is True)
        deploy_incident = (failed or {}).get("incident_id")

        status, body = _request("GET", "/api/v1/incidents?active_only=true", headers=auth)
        incidents = body if isinstance(body, list) else []
        deploy_titles = [item["title"] for item in incidents]
        check(
            "the deploy incident is the expected one",
            "Deploy abcdef1 to production failed" in deploy_titles,
            str(deploy_titles),
        )

        # Same run, later outcome: an update, not a second deploy.
        status, succeeded = post_deploy("succeeded", sha="abcdef1234567", run_id="1")
        check("outcome update -> 200", status == 200, str(status))
        check(
            "outcome update did not duplicate the deploy", (succeeded or {}).get("created") is False
        )

        status, detail = _request("GET", f"/api/v1/incidents/{deploy_incident}", headers=auth)
        deploys = (detail or {}).get("deploys", [])
        check("incident shows the correlated deploy", len(deploys) == 1, str(deploys))
        check(
            "deploy carries the reconciled status",
            bool(deploys) and deploys[0].get("status") == "succeeded",
            str(deploys),
        )

        # A signature with the wrong secret must be refused, and must not write.
        payload = {
            "repo": "acme/smoke",
            "sha": "deadbeef1234",
            "status": "succeeded",
            "run_id": "999",
        }
        body_bytes = json.dumps(payload, separators=(",", ":")).encode()
        stamp = int(time.time())
        wrong = hmac.new(b"not-the-secret", f"{stamp}.".encode() + body_bytes, hashlib.sha256)
        forged = urllib.request.Request(BASE + "/api/v1/deploys", data=body_bytes, method="POST")
        forged.add_header("Content-Type", "application/json")
        forged.add_header("X-Incident-Timestamp", str(stamp))
        forged.add_header("X-Incident-Signature", f"sha256={wrong.hexdigest()}")
        try:
            with urllib.request.urlopen(forged, timeout=10) as response:
                forged_status = response.status
        except urllib.error.HTTPError as error:
            forged_status = error.code
        check("forged deploy signature -> 401", forged_status == 401, str(forged_status))

        # ── 13. Ops health ──────────────────────────────────────────────────
        # The heartbeat is written by whichever process ran the worker, and read
        # by the API — so this asserts liveness *across* processes, which is the
        # only version of it that matters.
        print("[13/14] reading the deep health check")
        status, health = _request("GET", "/api/v1/ops/health")
        health = health if isinstance(health, dict) else {}
        check("ops health -> 200", status == 200, str(status))
        check("ops health reports ok", health.get("status") == "ok", str(health.get("status")))

        worker = health.get("worker") or {}
        check("a worker is alive", worker.get("healthy") is True, str(worker))
        check("the worker count is positive", int(worker.get("count") or 0) >= 1, str(worker))
        check(
            "the heartbeat is fresh",
            worker.get("newest_heartbeat_age_seconds") is not None
            and float(worker["newest_heartbeat_age_seconds"]) < 120,
            str(worker.get("newest_heartbeat_age_seconds")),
        )

        queues = health.get("queues") or {}
        check("queue depths are reported", "outbox_pending" in queues, str(queues))

        # It is unauthenticated: it must not become a way to enumerate the fleet.
        status, raw = _request("GET", "/api/v1/ops/health")
        check(
            "ops health leaks no worker identity",
            isinstance(raw, dict) and "worker_id" not in str(raw) and "hostname" not in str(raw),
            str(raw)[:200],
        )

        # ── 10. Teardown ────────────────────────────────────────────────────
        print("[14/14] tearing down")
        check("no failures recorded", not failures)

    except Exception as error:
        print(f"  FAIL unexpected error: {error}")
        failures.append(str(error))
    finally:
        if api is not None and api.poll() is None:
            api.terminate()
            try:
                api.wait(timeout=10)
            except subprocess.TimeoutExpired:
                api.kill()
        if server is not None:
            with contextlib.suppress(Exception):
                server.cleanup()
        log.close()

    print()
    if failures:
        print(f"SMOKE TEST FAILED ({len(failures)} failure(s))")
        print(f"child process log: {workdir / 'smoke.log'}")
        return 1
    print("SMOKE TEST PASSED — server, migrations, CLI, and HTTP all agree")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
