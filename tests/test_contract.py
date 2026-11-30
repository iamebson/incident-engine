"""The frontend declares the HTTP contract by hand, so something must check it.

The TypeScript client in `web/src/api/endpoints.ts` is written manually — no code
generation. That is a deliberate trade (readable, minimal types) with an obvious
failure mode: a renamed or deleted route leaves the frontend calling a URL that no
longer exists, and nothing fails until a user clicks.

This test closes most of that gap without a browser or a running server: it pulls
every `/api/v1/...` literal out of the client, normalises path parameters, and
asserts each one exists in the app's own OpenAPI schema.
"""

from __future__ import annotations

import pathlib
import re

import pytest

from incident_engine.main import create_app

ENDPOINTS_TS = pathlib.Path(__file__).resolve().parents[1] / "web" / "src" / "api" / "endpoints.ts"

_LITERAL = re.compile(r"""["`](/api/v1/[^"`]+)["`]""")
_PARAM = re.compile(r"\$\{[^}]+\}|\{[^}]+\}")

# Routes that are real but absent from the OpenAPI document: FastAPI does not
# describe WebSocket routes there, so it cannot be compared this way.
_NON_OPENAPI = {"/api/v1/ws"}


def _normalise(path: str) -> str:
    """`/monitors/${id}/series${query({ hours })}` -> `/monitors/{}/series`.

    Template literals put a query helper after the path, and the helper's body
    spans lines, so it is stripped before parameters are collapsed.
    """
    without_helper = re.sub(r"\$\{query\(.*$", "", path, flags=re.DOTALL)
    without_query = without_helper.split("?", 1)[0]
    return _PARAM.sub("{}", without_query).rstrip("/")


def test_the_client_is_present_where_expected() -> None:
    """Guard against this test silently passing because the file moved."""
    assert ENDPOINTS_TS.is_file(), f"frontend client not found at {ENDPOINTS_TS}"


def test_every_path_the_frontend_calls_exists_in_the_api() -> None:
    source = ENDPOINTS_TS.read_text(encoding="utf-8")
    # Template literals matter here: most endpoint paths are built with them, and
    # matching only double-quoted strings silently covered a third of the client.
    called = {_normalise(literal) for literal in _LITERAL.findall(source)}
    assert len(called) >= 10, (
        f"only {len(called)} distinct paths extracted — the regex is probably stale"
    )

    checkable = called - _NON_OPENAPI
    declared = {_normalise(path) for path in create_app().openapi()["paths"]}
    missing = sorted(checkable - declared)

    assert not missing, (
        "the frontend calls paths the API does not serve: "
        + ", ".join(missing)
        + "\nAdd the route, or fix web/src/api/endpoints.ts."
    )


def test_the_websocket_path_is_still_what_the_client_uses() -> None:
    """The one route the OpenAPI comparison cannot see, asserted directly."""
    openapi_paths = create_app().openapi()["paths"]
    assert "/api/v1/ws" not in openapi_paths
    source = ENDPOINTS_TS.read_text(encoding="utf-8")
    assert "/api/v1/ws?api_key=" in source


@pytest.mark.parametrize(
    "method_name",
    ["status", "incidents", "uptime"],
)
def test_public_endpoints_are_declared_as_get(method_name: str) -> None:
    """Every public call must be a GET: the frontend sends no key for them."""
    paths = create_app().openapi()["paths"]
    public_paths = {path for path in paths if path.startswith("/api/v1/public")}
    assert public_paths, "expected at least one public endpoint"

    source = ENDPOINTS_TS.read_text(encoding="utf-8")
    public_block = source.split("export const publicApi", 1)[1].split(
        "export const monitorsApi", 1
    )[0]
    assert method_name in public_block, f"publicApi.{method_name} disappeared from the client"

    for path in public_paths:
        operations = paths[path]
        assert "get" in operations, f"{path} is public but not a GET"
