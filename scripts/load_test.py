"""A dependency-free load generator for a running incident-engine instance.

Only ``asyncio`` and ``httpx`` are used; there is nothing to install. The client
is deliberately dumb: it saturates an endpoint, counts what came back, and prints
numbers that can be pasted into a README.

What it measures
================

Three scenarios, each run against an already-running server and reported
separately, so a slow endpoint stays visible as itself instead of disappearing
into one aggregate number:

``public-status``
    Concurrent ``GET /api/v1/public/status`` — the anonymous status page payload:
    the public monitor list, the 90-day uptime aggregate, and active incidents.
    Sent with **no** API key, exactly as a status page visitor would. Reported as
    latency percentiles and requests/sec.

``ingest``
    Concurrent ``POST /api/v1/checks`` batches. Each batch carries 50 checks and
    every check has a *unique* ``checked_at``, because the API deduplicates on
    ``(monitor_id, vantage, checked_at)`` with ``ON CONFLICT DO NOTHING``: reusing
    a timestamp would measure idempotent replay rather than insert throughput.
    The monitor the checks are posted to is created at startup through
    ``POST /api/v1/monitors`` with the supplied API key. Reported as latency
    percentiles and checks/sec (accepted rows, not attempts).

``sse-subscribers``
    N concurrent ``GET /api/v1/public/stream`` Server-Sent Events connections,
    held open for a fixed window. Reports how many connected, how many received
    the initial ``: connected`` comment the endpoint emits, and the time to first
    byte, then closes every connection.

Identity is chosen per scenario — anonymous for ``public-status``, the API key for
``ingest`` — because the server rate-limits by presented credential
(``services/rate_limit.py``): the two are separate buckets, and mixing them would
make one scenario's traffic spend the other's budget.

What it deliberately does not measure
=====================================

* **No think-time model.** Each task fires again as soon as the previous request
  returns. This is a saturation probe, not a synthetic user; real traffic has
  idle gaps between requests, so the throughput here is a ceiling, not a
  forecast.
* **One host, one server process.** The client, the FastAPI/uvicorn process, and
  embedded PostgreSQL all share this machine's CPU and disk, and uvicorn runs
  single-process with no worker pool. Every absolute number is a property of this
  box, not of the application in isolation.
* **No TLS, no proxy, no CDN.** Plain HTTP over loopback: no handshake cost, no
  network latency, and none of the buffering or idle-connection reaping that real
  edges apply to an SSE stream.
* **No scenario isolation.** The scenarios run in sequence against one instance,
  so the ingestion scenario leaves rows behind for later readers and can push the
  public status aggregate around between runs.
* **The server may rate-limit the test.** By default the app allows 300 requests
  per 60 seconds per anonymous address and 600 per 60 seconds per API key
  (``rate_limit_public_requests`` / ``rate_limit_requests``); ``/public/stream``
  is exempt. A scenario that exceeds its budget reports ``HTTP 429`` as a request
  failure — deliberately, because that is exactly what a real client would get.
  Keep the request count inside the budget when the goal is a capacity number
  rather than a demonstration of the limiter.
* **SSE is establishment, not fan-out.** No events are published during the hold
  window beyond the server's own keepalives, so delivery latency under a busy
  event stream — the part that actually breaks at scale — is not covered.
* **Percentiles are client-side wall clock** over successful operations only.
  Server-side timing, GC pauses inside the process, and the database's own
  statistics are all outside this measurement.

Usage::

    python scripts/load_test.py --base-url http://127.0.0.1:8000 --api-key ie_...
    python scripts/load_test.py --base-url http://127.0.0.1:8099 --api-key ie_... \\
        --scenario ingest --ingest-concurrency 8 --ingest-batches 40

Exit status is 0 only when every selected scenario ran and no request failed;
1 when something failed or a prerequisite (health check, monitor creation) could
not be satisfied, 2 on bad arguments. Failures are never swallowed — they are
counted by type and printed, because a load test that hides them is worse than
useless.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import math
import os
import platform
import statistics
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

SCENARIOS = ("public-status", "ingest", "sse-subscribers")

# The server rejects a batch above `settings.max_checks_per_batch` (default 500)
# with a 413, so refuse to build a test that would only exercise the error path.
SERVER_MAX_BATCH = 500

RULE = "-" * 78
BAR = "=" * 78


def log(message: str = "") -> None:
    print(message, flush=True)


def _pct(values: Sequence[float], pct: float) -> float | None:
    """Linear-interpolation percentile. No numpy needed for a handful of numbers."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[int(rank)]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _classify(exc: BaseException) -> str:
    """A short, countable error key. Timeouts are split out from other I/O errors."""
    if isinstance(exc, httpx.TimeoutException):
        return f"timeout:{type(exc).__name__}"
    return type(exc).__name__


def _auth_headers(args: argparse.Namespace) -> dict[str, str]:
    """The API key goes only on endpoints that require it, so scenarios stay in
    separate rate-limit buckets and `public-status` really is anonymous."""
    return {"X-API-Key": args.api_key} if args.api_key else {}


@dataclass(slots=True)
class SseSample:
    """One subscriber's own view of its connection."""

    ttfb_ms: float | None
    connected_ms: float | None
    held_s: float


@dataclass
class ScenarioReport:
    name: str
    op_label: str = "requests"
    throughput_label: str = "requests/s"
    attempted: int = 0
    succeeded: int = 0
    elapsed_s: float = 0.0
    throughput: float | None = None
    latencies_ms: list[float] = field(default_factory=list)
    errors: Counter[str] = field(default_factory=Counter)
    error_samples: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    fatal: str | None = None

    @property
    def failed(self) -> int:
        return sum(self.errors.values())

    def record_error(self, key: str, detail: str = "") -> None:
        self.errors[key] += 1
        if detail and key not in self.error_samples:
            self.error_samples[key] = " ".join(detail.split())[:180]


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="load_test.py",
        description="Dependency-free load generator for a running incident-engine instance.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--api-key",
        default=None,
        help="API key with 'ingest' and 'admin' scopes; required by the ingest scenario",
    )
    parser.add_argument("--scenario", default="all", choices=("all", *SCENARIOS))
    parser.add_argument("--timeout", type=float, default=30.0, help="per-request timeout, seconds")
    parser.add_argument("--connect-timeout", type=float, default=10.0)

    public = parser.add_argument_group("public-status")
    public.add_argument("--public-concurrency", type=int, default=50)
    public.add_argument("--public-requests", type=int, default=500)

    ingest = parser.add_argument_group("ingest")
    ingest.add_argument("--ingest-concurrency", type=int, default=20)
    ingest.add_argument("--ingest-batches", type=int, default=100)
    ingest.add_argument("--batch-size", type=int, default=50, help="checks per POST")
    ingest.add_argument("--ingest-vantage", default="load-test")
    ingest.add_argument("--ingest-monitor-name", default="load-test ingest monitor")

    sse = parser.add_argument_group("sse-subscribers")
    sse.add_argument("--sse-subscribers", type=int, default=100)
    sse.add_argument("--sse-hold-seconds", type=float, default=20.0)
    sse.add_argument(
        "--sse-connect-concurrency",
        type=int,
        default=None,
        help="cap on simultaneously open streams (default: same as --sse-subscribers)",
    )
    return parser.parse_args(argv)


async def _check_health(client: httpx.AsyncClient, base_url: str) -> dict[str, Any] | None:
    """Return the /healthz body, or None when the instance is not ready."""
    try:
        response = await client.get(f"{base_url}/healthz")
    except Exception as exc:
        log(f"error: cannot reach {base_url}/healthz: {_classify(exc)}: {exc}")
        return None
    if response.status_code != 200:
        log(f"error: /healthz returned HTTP {response.status_code}: {response.text[:200]}")
        return None
    try:
        body = response.json()
    except ValueError:
        log("error: /healthz did not return JSON")
        return None
    return body if isinstance(body, dict) else {"raw": body}


async def _run_public_status(args: argparse.Namespace, client: httpx.AsyncClient) -> ScenarioReport:
    report = ScenarioReport(name="public-status", op_label="requests")
    report.attempted = args.public_requests
    url = f"{args.base_url}/api/v1/public/status"
    semaphore = asyncio.Semaphore(args.public_concurrency)

    async def one() -> None:
        async with semaphore:
            started = time.perf_counter()
            try:
                response = await client.get(url)
            except Exception as exc:
                report.record_error(_classify(exc), str(exc))
                return
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            if response.status_code != 200:
                report.record_error(f"HTTP {response.status_code}", response.text)
                return
            report.succeeded += 1
            report.latencies_ms.append(elapsed_ms)

    wall = time.perf_counter()
    await asyncio.gather(*(one() for _ in range(args.public_requests)))
    report.elapsed_s = time.perf_counter() - wall
    if report.elapsed_s:
        report.throughput = report.succeeded / report.elapsed_s
    report.notes.append(
        f"concurrency={args.public_concurrency}; latency includes response body read and gzip"
    )
    return report


async def _create_monitor(args: argparse.Namespace, client: httpx.AsyncClient) -> str:
    """Create the monitor the ingest scenario posts to. Private and inactive on purpose.

    Private keeps the load run out of the public status payload it is measuring,
    and inactive keeps it out of any scheduler that may be running alongside.
    """
    payload = {
        "name": args.ingest_monitor_name,
        "url": "https://load-test.invalid/healthz",
        "method": "GET",
        "interval_seconds": 60,
        "is_public": False,
        "is_active": False,
    }
    response = await client.post(
        f"{args.base_url}/api/v1/monitors", json=payload, headers=_auth_headers(args)
    )
    if response.status_code != 201:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
    monitor_id = str(response.json()["id"])
    uuid.UUID(monitor_id)  # fail loudly here rather than 50 times in the loop
    return monitor_id


async def _run_ingest(
    args: argparse.Namespace, client: httpx.AsyncClient, monitor_id: str
) -> ScenarioReport:
    report = ScenarioReport(name="ingest", op_label="batches", throughput_label="checks/s")
    report.attempted = args.ingest_batches
    url = f"{args.base_url}/api/v1/checks"
    semaphore = asyncio.Semaphore(args.ingest_concurrency)
    headers = _auth_headers(args)

    # Timestamps march forward one microsecond at a time from a base an hour in the
    # past, so every check in the whole run has a distinct natural key. Duplicates
    # here would be silently collapsed by ON CONFLICT DO NOTHING and the throughput
    # would be measuring idempotency instead of ingestion.
    counter = itertools.count()
    base_time = datetime.now(UTC) - timedelta(hours=1)
    accepted = 0
    duplicates = 0
    rejected = 0
    batches_ok = 0

    def build_batch() -> dict[str, Any]:
        checks = []
        for _ in range(args.batch_size):
            index = next(counter)
            checks.append(
                {
                    "monitor_id": monitor_id,
                    "vantage": args.ingest_vantage,
                    "checked_at": (base_time + timedelta(microseconds=index)).isoformat(),
                    "ok": True,
                    "status_code": 200,
                    "latency_ms": 20 + (index % 60),
                }
            )
        return {"checks": checks}

    async def one() -> None:
        nonlocal accepted, duplicates, rejected, batches_ok
        payload = build_batch()
        async with semaphore:
            started = time.perf_counter()
            try:
                response = await client.post(url, json=payload, headers=headers)
            except Exception as exc:
                report.record_error(_classify(exc), str(exc))
                return
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            if response.status_code not in (200, 202):
                report.record_error(f"HTTP {response.status_code}", response.text)
                return
            try:
                body = response.json()
            except ValueError as exc:
                report.record_error("malformed-response", str(exc))
                return
            accepted += int(body.get("accepted", 0))
            duplicates += int(body.get("duplicates", 0))
            rejected += len(body.get("rejected") or [])
            batches_ok += 1
            report.latencies_ms.append(elapsed_ms)

    wall = time.perf_counter()
    await asyncio.gather(*(one() for _ in range(args.ingest_batches)))
    report.elapsed_s = time.perf_counter() - wall
    report.succeeded = batches_ok
    if report.elapsed_s:
        report.throughput = accepted / report.elapsed_s
    report.notes.extend(
        [
            f"monitor_id={monitor_id}",
            (
                f"batch_size={args.batch_size} checks, concurrency={args.ingest_concurrency}, "
                f"vantage={args.ingest_vantage!r}"
            ),
            (
                f"checks accepted={accepted} duplicates={duplicates} rejected={rejected} "
                f"(unique checked_at per check; duplicates should be 0)"
            ),
            *(
                [f"batch rate={batches_ok / report.elapsed_s:.1f} batches/s"]
                if report.elapsed_s
                else []
            ),
        ]
    )
    return report


async def _run_sse(args: argparse.Namespace, client: httpx.AsyncClient) -> ScenarioReport:
    report = ScenarioReport(name="sse-subscribers", op_label="connections", throughput_label="-")
    report.attempted = args.sse_subscribers
    url = f"{args.base_url}/api/v1/public/stream"
    semaphore = asyncio.Semaphore(args.sse_connect_concurrency)
    # A streaming read may legitimately be idle between the connected comment and a
    # keepalive, so the read timeout has to clear the hold window, not the RTT.
    stream_timeout = httpx.Timeout(
        connect=args.connect_timeout,
        read=args.sse_hold_seconds + args.timeout,
        write=args.timeout,
        pool=args.timeout,
    )
    samples: list[SseSample] = []

    async def one() -> None:
        async with semaphore:
            started = time.perf_counter()
            try:
                async with client.stream("GET", url, timeout=stream_timeout) as response:
                    if response.status_code != 200:
                        report.record_error(f"HTTP {response.status_code}", response.text)
                        return
                    deadline = time.perf_counter() + args.sse_hold_seconds
                    first_byte_ms: float | None = None
                    connected_ms: float | None = None
                    tail = ""
                    stream = response.aiter_bytes()
                    while True:
                        remaining = deadline - time.perf_counter()
                        if remaining <= 0:
                            break
                        try:
                            chunk = await asyncio.wait_for(anext(stream), remaining)
                        except TimeoutError:
                            break  # window elapsed with the stream still open
                        except (
                            StopAsyncIteration,
                            httpx.StreamClosed,
                            httpx.RemoteProtocolError,
                            httpx.ReadError,
                        ) as exc:
                            report.record_error(_classify(exc), str(exc))
                            return
                        now_ms = (time.perf_counter() - started) * 1000.0
                        if first_byte_ms is None:
                            first_byte_ms = now_ms
                        tail = (tail + chunk.decode("utf-8", "replace"))[-256:]
                        if connected_ms is None and ": connected" in tail:
                            connected_ms = now_ms
                    samples.append(
                        SseSample(
                            ttfb_ms=first_byte_ms,
                            connected_ms=connected_ms,
                            held_s=time.perf_counter() - started,
                        )
                    )
            except Exception as exc:
                report.record_error(_classify(exc), str(exc))

    wall = time.perf_counter()
    await asyncio.gather(*(one() for _ in range(args.sse_subscribers)))
    report.elapsed_s = time.perf_counter() - wall

    ttfb = [sample.ttfb_ms for sample in samples if sample.ttfb_ms is not None]
    connected = [sample for sample in samples if sample.connected_ms is not None]
    held = [sample.held_s for sample in samples]
    report.succeeded = len(ttfb)
    report.latencies_ms = [value for value in ttfb if value is not None]
    report.notes.extend(
        [
            (
                f"subscribers={args.sse_subscribers}, "
                f"connect concurrency={args.sse_connect_concurrency}, "
                f"hold window={args.sse_hold_seconds}s"
            ),
            f"connected (HTTP 200)= {len(samples)}/{args.sse_subscribers}",
            (
                f"received initial ': connected' comment = {len(connected)}/{args.sse_subscribers} "
                f"(n={len(connected)})"
            ),
            (
                "time to ': connected' ms: "
                f"p50={_fmt(_pct([s.connected_ms for s in connected], 50))} "  # type: ignore[list-item]
                f"p95={_fmt(_pct([s.connected_ms for s in connected], 95))} "  # type: ignore[list-item]
                f"p99={_fmt(_pct([s.connected_ms for s in connected], 99))}"  # type: ignore[list-item]
            ),
            (
                f"held open: min={min(held):.2f}s max={max(held):.2f}s (n={len(held)})"
                if held
                else "no connection was held open"
            ),
        ]
    )
    return report


def _print_context(health: dict[str, Any] | None) -> None:
    log(BAR)
    log(" CONTEXT — read every number below in this frame")
    log(BAR)
    log(f" client        : Python {platform.python_version()} on {platform.platform()}")
    log(f" cpu count     : {os.cpu_count()} (client, uvicorn and embedded Postgres share it)")
    log(" server        : uvicorn, single process, no worker pool (scripts/demo_server.py)")
    log(" database      : embedded PostgreSQL on the same host and disk, un-tuned")
    log(" transport     : plain HTTP over loopback; no TLS, no proxy, no CDN")
    log(" scenario order: public-status, ingest, sse-subscribers (not isolated from each other)")
    if health is not None:
        log(f" /healthz      : {health}")


def _print_scenario_report(
    report: ScenarioReport, index: int, total: int, target: str, config: str
) -> None:
    log("")
    log(RULE)
    log(f" scenario {index}/{total}: {report.name}")
    log(RULE)
    log(f"   target      : {target}")
    log(f"   config      : {config}")
    if report.fatal:
        log(f"   FATAL       : {report.fatal}")
    log(f"   completed   : {report.succeeded}/{report.attempted} {report.op_label}")
    log(f"   wall clock  : {report.elapsed_s:.3f} s")
    if report.throughput is not None and report.throughput_label != "-":
        log(f"   throughput  : {report.throughput:,.1f} {report.throughput_label}")
    if report.latencies_ms:
        values = report.latencies_ms
        log(
            f"   p50/p95/p99 : {_fmt(_pct(values, 50))} / {_fmt(_pct(values, 95))} / "
            f"{_fmt(_pct(values, 99))} ms"
        )
        log(
            f"   min/max/avg : {min(values):.1f} / {max(values):.1f} / "
            f"{statistics.fmean(values):.1f} ms"
        )
    else:
        log("   latency     : n/a — no successful operation produced a timing")
    if report.errors:
        log(f"   errors      : {report.failed} total")
        for key, count in report.errors.most_common():
            sample = report.error_samples.get(key, "")
            log(f"                 {count:>5} x {key}{'  e.g. ' + sample if sample else ''}")
    else:
        log("   errors      : none")
    if any(key.startswith("HTTP 429") for key in report.errors):
        log("   WARNING     : those 429s are the server's own rate limiter, not a crash:")
        log("                 300 req/60s per anonymous address, 600 req/60s per API key.")
        log("                 Latency and throughput above describe only the requests that")
        log("                 were admitted; lower the count to stay inside the budget.")
    for note in report.notes:
        if note:
            log(f"   note        : {note}")


def _print_summary(reports: Sequence[ScenarioReport]) -> None:
    log("")
    log(BAR)
    log(" SUMMARY — successful operations only; percentiles are client-side wall clock (ms)")
    log(BAR)
    log(f"{'scenario':<17}{'ops':<20}{'errors':>7}{'p50':>9}{'p95':>9}{'p99':>9}  throughput")
    for report in reports:
        if report.fatal:
            log(f"{report.name:<17}{'not run':<20}{'-':>7}{'-':>9}{'-':>9}{'-':>9}  -")
            continue
        ops = f"{report.succeeded}/{report.attempted} {report.op_label}"
        throughput = (
            "-"
            if report.throughput is None or report.throughput_label == "-"
            else f"{report.throughput:,.1f} {report.throughput_label}"
        )
        log(
            f"{report.name:<17}{ops:<20}{report.failed:>7}"
            f"{_fmt(_pct(report.latencies_ms, 50)):>9}"
            f"{_fmt(_pct(report.latencies_ms, 95)):>9}"
            f"{_fmt(_pct(report.latencies_ms, 99)):>9}  {throughput}"
        )
    log(BAR)
    log(" p50/p95/p99 columns: request or batch latency, except sse-subscribers,")
    log(" where they are time to first byte across subscribers that received data.")


async def _run(args: argparse.Namespace) -> int:
    selected = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    if "ingest" in selected and not args.api_key:
        log("error: --api-key is required by the ingest scenario (needs 'ingest' and 'admin')")
        return 2
    if args.batch_size > SERVER_MAX_BATCH:
        log(f"error: --batch-size {args.batch_size} exceeds the server limit {SERVER_MAX_BATCH}")
        return 2
    if args.batch_size < 1 or args.public_requests < 1 or args.ingest_batches < 1:
        log("error: request and batch counts must be positive")
        return 2
    if args.sse_connect_concurrency is None:
        args.sse_connect_concurrency = args.sse_subscribers

    max_connections = (
        max(
            args.public_concurrency,
            args.ingest_concurrency,
            args.sse_connect_concurrency,
            1,
        )
        + 16
    )
    limits = httpx.Limits(
        max_connections=max_connections, max_keepalive_connections=max_connections
    )
    timeout = httpx.Timeout(args.timeout, connect=args.connect_timeout)

    reports: list[ScenarioReport] = []
    async with httpx.AsyncClient(limits=limits, timeout=timeout) as client:
        health = await _check_health(client, args.base_url)
        if health is None:
            log("refusing to load test an instance that is not healthy")
            return 1
        _print_context(health)

        for index, name in enumerate(selected, start=1):
            try:
                if name == "public-status":
                    report = await _run_public_status(args, client)
                    target = f"GET {args.base_url}/api/v1/public/status"
                    config = (
                        f"concurrency={args.public_concurrency}, requests={args.public_requests}"
                    )
                elif name == "ingest":
                    target = f"POST {args.base_url}/api/v1/checks"
                    config = (
                        f"concurrency={args.ingest_concurrency}, batches={args.ingest_batches}, "
                        f"batch_size={args.batch_size}"
                    )
                    try:
                        monitor_id = await _create_monitor(args, client)
                    except Exception as exc:
                        report = ScenarioReport(
                            name="ingest", op_label="batches", throughput_label="checks/s"
                        )
                        report.fatal = f"monitor creation failed: {_classify(exc)}: {exc}"
                    else:
                        report = await _run_ingest(args, client, monitor_id)
                else:
                    report = await _run_sse(args, client)
                    target = f"GET {args.base_url}/api/v1/public/stream"
                    config = f"subscribers={args.sse_subscribers}, hold={args.sse_hold_seconds}s"
            except Exception as exc:
                report = ScenarioReport(name=name)
                report.fatal = f"scenario aborted: {_classify(exc)}: {exc}"
                target = config = "n/a"
            _print_scenario_report(report, index, len(selected), target, config)
            reports.append(report)

    _print_summary(reports)

    failures = sum(report.failed for report in reports)
    fatals = [report for report in reports if report.fatal]
    if fatals or failures:
        log("")
        log(
            f"RESULT: {len(fatals)} scenario(s) not run, "
            f"{failures} failed operation(s) across {len(reports)} scenario(s)."
        )
        return 1
    log("")
    log(f"RESULT: all {len(reports)} scenario(s) completed with no failures.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        log("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
