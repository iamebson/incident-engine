"""Serve the built frontend from the same origin as the API.

One process serving both is not a micro-optimisation, it is the deployment design:
the zero-cost target is a single always-on free-tier service (ADR 0004), so a
second host for a static bundle would mean a second thing to deploy, a second
place for CORS to be wrong, and possibly a second bill.

Two details carry the risk:

* **The catch-all must not answer API paths with HTML.** An unknown `/api/...`
  request that returns a 200 page is a bug report waiting to happen ("the API
  returned HTML"). Reserved prefixes are rejected before the SPA fallback.
* **It must not answer *any* unknown path with HTML either.** Routing is
  hash-based, so there are no server-side routes to fall back to — and a blanket
  `index.html` fallback means every typo, every crawler guess, and every probe at a
  wrong path gets a 200. That is not a cosmetic issue: this project's own monitor
  for a deliberately broken URL started reporting *up* because the SPA answered it.
  Only `/` and real files are served; everything else is an honest 404.
* **It must not escape the build directory.** `../` in a URL is resolved and then
  checked, so a crafted path cannot read a file one level up from `dist/`.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

INDEX = "index.html"

# Prefixes that belong to the API. A miss here must be a JSON 404, never the SPA.
_RESERVED_PREFIXES = ("api/",)
_RESERVED_EXACT = frozenset({"healthz", "openapi.json", "docs", "redoc", "docs/oauth2-redirect"})


def find_frontend_dir(explicit: str | Path | None = None) -> Path | None:
    """The build directory, or None when there is nothing to serve.

    Returning None rather than raising is deliberate: the API must be deployable
    without a frontend (a worker image, a curl-only environment, the test suite).
    """
    candidates: list[Path] = []
    if explicit is not None:
        # An explicit setting is not a hint. Falling back to a local build when the
        # configured path is wrong would silently serve a stale bundle in
        # production, which is worse than serving nothing.
        candidate = Path(explicit)
        return candidate.resolve() if (candidate / INDEX).is_file() else None

    module = Path(__file__).resolve()
    # src/incident_engine/frontend.py -> repo root is two parents up from src/.
    candidates.append(module.parents[2] / "web" / "dist")
    candidates.append(Path.cwd() / "web" / "dist")

    for candidate in candidates:
        if (candidate / INDEX).is_file():
            return candidate.resolve()
    return None


def mount_frontend(app: FastAPI, directory: Path) -> None:
    """Serve `directory` at `/`, with SPA fallback for unknown routes."""
    root = directory.resolve()
    assets = root / "assets"

    if assets.is_dir():
        # Hashed filenames are immutable, so they can be cached hard.
        app.mount(
            "/assets",
            StaticFiles(directory=assets),
            name="assets",
        )

        @app.middleware("http")
        async def _immutable_assets(request, call_next):  # type: ignore[no-untyped-def]
            response = await call_next(request)
            if request.url.path.startswith("/assets/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return response

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> FileResponse:
        if full_path in _RESERVED_EXACT or full_path.startswith(_RESERVED_PREFIXES):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        if full_path in ("", "/"):
            return FileResponse(root / INDEX, headers={"Cache-Control": "no-cache"})

        candidate = (root / full_path).resolve()
        if candidate.is_file() and candidate.is_relative_to(root):
            return FileResponse(candidate)

        # No blanket SPA rewrite: routing is hash-based, so an unknown path is a
        # genuine 404 rather than a 200 with the app in it.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
