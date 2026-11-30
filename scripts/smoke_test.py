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
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
PORT = 8123
BASE = f"http://127.0.0.1:{PORT}"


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
        print("[1/7] starting embedded PostgreSQL")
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
        env = {**os.environ, "DATABASE_URL": url, "ENVIRONMENT": "local"}
        print(f"  ok   postgres at {admin_dsn.rsplit('/', 1)[0]}")

        # ── 2. Migrations ───────────────────────────────────────────────────
        print("[2/7] alembic upgrade head")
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
        print("[3/7] cli ensure-partitions")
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
        print("[4/7] cli create-key")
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
        print(f"[5/7] starting uvicorn on :{PORT}")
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
        print("[6/7] exercising the HTTP API")
        status, body = _request(
            "POST",
            "/api/v1/monitors",
            body={"name": "Smoke API", "url": "https://example.com/health"},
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

        # ── 7. Teardown ─────────────────────────────────────────────────────
        print("[7/7] tearing down")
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
