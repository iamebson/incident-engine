"""Serving the built SPA from FastAPI: fallback rules, caching, and no escapes."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from incident_engine.frontend import find_frontend_dir, mount_frontend

INDEX_HTML = "<!doctype html><title>status</title><div id=root></div>"


@pytest.fixture()
def dist(tmp_path: Path) -> Path:
    """A miniature build directory with the same shape Vite produces."""
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    (root / "assets" / "index-abc123.js").write_text("console.log(1)", encoding="utf-8")
    (root / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    return root


@pytest.fixture()
def app(dist: Path) -> FastAPI:
    application = FastAPI()
    mount_frontend(application, dist)
    return application


@pytest.fixture()
async def web(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client  # type: ignore[misc]


def test_find_frontend_dir_returns_none_when_absent(tmp_path: Path) -> None:
    assert find_frontend_dir(tmp_path / "does-not-exist") is None
    # An explicit setting is not a hint: it must not fall back to a local build.
    assert find_frontend_dir("") is None


def test_an_explicit_directory_does_not_fall_back_to_the_checkout(dist: Path) -> None:
    """A typo in FRONTEND_DIR must serve nothing, not somebody else's build."""
    assert find_frontend_dir(dist.parent / "wrong") is None


def test_find_frontend_dir_finds_an_explicit_build(dist: Path) -> None:
    found = find_frontend_dir(dist)
    assert found is not None
    assert (found / "index.html").is_file()


@pytest.mark.integration
async def test_root_serves_the_shell(web: httpx.AsyncClient) -> None:
    response = await web.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "id=root" in response.text


@pytest.mark.integration
async def test_an_unknown_path_is_a_404_not_the_app(web: httpx.AsyncClient) -> None:
    """A blanket SPA fallback answers every typo with 200.

    That is not cosmetic: this project's own monitor for a deliberately broken URL
    started reporting *up* because the fallback served the app there. Routing is
    hash-based, so no server-side routes need rewriting.
    """
    for path in ("/war-room", "/nope", "/does-not-exist"):
        response = await web.get(path)
        assert response.status_code == 404, path
        assert "id=root" not in response.text, path


@pytest.mark.integration
async def test_static_assets_are_served_with_a_long_cache(web: httpx.AsyncClient) -> None:
    response = await web.get("/assets/index-abc123.js")
    assert response.status_code == 200
    assert "immutable" in response.headers.get("cache-control", "")


@pytest.mark.integration
async def test_a_file_at_the_root_is_served_directly(web: httpx.AsyncClient) -> None:
    response = await web.get("/favicon.svg")
    assert response.status_code == 200
    assert response.text == "<svg/>"


@pytest.mark.integration
async def test_unknown_api_path_is_a_json_404_not_the_app(web: httpx.AsyncClient) -> None:
    """The single worst failure mode for this mount: an API typo returning HTML."""
    response = await web.get("/api/v1/does-not-exist")
    assert response.status_code == 404
    assert "id=root" not in response.text


@pytest.mark.integration
async def test_healthz_is_not_swallowed_by_the_spa(web: httpx.AsyncClient) -> None:
    response = await web.get("/healthz")
    assert response.status_code == 404
    assert "id=root" not in response.text


@pytest.mark.integration
async def test_index_is_not_cached_so_a_deploy_is_picked_up(web: httpx.AsyncClient) -> None:
    response = await web.get("/")
    assert response.headers.get("cache-control") == "no-cache"


@pytest.mark.integration
async def test_it_cannot_escape_the_build_directory(dist: Path) -> None:
    """`../` must resolve to nothing, not to a file next to `dist/`."""
    secret = dist.parent / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")

    application = FastAPI()
    mount_frontend(application, dist)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/../../secret.txt"):
            response = await client.get(path)
            assert "TOP-SECRET" not in response.text, f"{path} leaked a file outside dist/"
