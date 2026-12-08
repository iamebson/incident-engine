# Multi-stage build. The runtime stage carries no compilers, no Node, and no dev
# extras, which keeps the image small and shrinks the attack surface.
#
#   docker build -t incident-engine .
#
# The frontend is built here rather than on a separate host: FastAPI serves
# `web/dist` at `/`, so one image is the whole product. A deployment that only
# built the Python half would serve an API and a 404 where the status page should
# be — which is exactly what happened the first time this was deployed.
#
# NOTE (M9): this same image is what gets pushed to ECR and run as an ECS
# Fargate task. Keep it self-contained and configuration-by-environment.

# ---------- frontend ----------
FROM node:22-alpine AS frontend

WORKDIR /web

# Manifests first: dependency installation is the slow layer, and it only needs
# to be invalidated when the dependencies actually change.
COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/tsconfig.json web/vite.config.ts web/index.html ./
COPY web/src ./src
RUN npm run build

# ---------- builder ----------
FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

# Build tools are needed only if a dependency lacks a manylinux wheel.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install .

# ---------- runtime ----------
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

# Run as a non-root user. ECS Fargate and most security scanners expect this.
RUN groupadd --system --gid 1001 app \
    && useradd --system --uid 1001 --gid app --create-home app

COPY --from=builder /opt/venv /opt/venv
# The built SPA. FRONTEND_DIR points at it explicitly rather than relying on
# path discovery, so a wrong layout fails loudly at startup instead of silently
# serving no page.
COPY --from=frontend /web/dist /app/web/dist

WORKDIR /app
COPY --chown=app:app alembic.ini ./
COPY --chown=app:app migrations ./migrations
COPY --chown=app:app docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENV FRONTEND_DIR=/app/web/dist

USER app
EXPOSE 8000

# CloudWatch/ALB health checks hit this. Keep it cheap.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status==200 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "incident_engine.main:app", "--host", "0.0.0.0", "--port", "8000"]
