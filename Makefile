# Incident Engine — developer entrypoints.
#
# Windows users without `make`: use ./scripts/dev.ps1 with the same verbs.
#   .\scripts\dev.ps1 test

PY ?= python
VENV := .venv
BIN := $(VENV)/bin
ifeq ($(OS),Windows_NT)
	BIN := $(VENV)/Scripts
endif
PYTHON := $(BIN)/python

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

$(PYTHON):
	$(PY) -m venv $(VENV)
	$(PYTHON) -m pip install --upgrade pip

.PHONY: install
install: $(PYTHON) ## Create the venv and install the package with dev + no-Docker extras
	$(PYTHON) -m pip install -e ".[dev,pg]"

.PHONY: up
up: ## Start Postgres + Redis via docker compose
	docker compose up -d postgres redis

.PHONY: down
down: ## Stop the local stack (keeps the data volume)
	docker compose down

.PHONY: nuke
nuke: ## Stop the local stack AND delete the data volume
	docker compose down -v

.PHONY: dev
dev: ## Run the API with autoreload against the local stack
	$(PYTHON) -m uvicorn incident_engine.main:app --reload --port 8000

.PHONY: worker
worker: ## Run the scheduler/prober worker
	$(PYTHON) -m incident_engine.worker

.PHONY: probe-once
probe-once: ## Run exactly one worker batch and exit
	$(PYTHON) -m incident_engine.cli probe-once --limit 5

.PHONY: dead-letters
dead-letters: ## List probes that exhausted their retries
	$(PYTHON) -m incident_engine.cli dead-letters

.PHONY: migrate
migrate: ## Apply migrations up to head
	$(PYTHON) -m alembic upgrade head

.PHONY: migrate-down
migrate-down: ## Roll back one migration
	$(PYTHON) -m alembic downgrade -1

.PHONY: revision
revision: ## Autogenerate a migration: make revision m="add x"
	$(PYTHON) -m alembic revision --autogenerate -m "$(m)"

.PHONY: partitions
partitions: ## Ensure the rolling check_results partition window exists
	$(PYTHON) -m incident_engine.cli ensure-partitions

.PHONY: key
key: ## Mint an API key: make key name=local-dev
	$(PYTHON) -m incident_engine.cli create-key --name "$(or $(name),local-dev)"

.PHONY: test
test: ## Run the test suite
	$(PYTHON) -m pytest

.PHONY: lint
lint: ## Ruff lint
	$(PYTHON) -m ruff check src tests migrations scripts

.PHONY: fmt
fmt: ## Ruff format + autofix
	$(PYTHON) -m ruff format src tests migrations scripts
	$(PYTHON) -m ruff check --fix src tests migrations scripts

.PHONY: typecheck
typecheck: ## Mypy (strict)
	$(PYTHON) -m mypy

.PHONY: check
check: lint typecheck test ## Everything CI runs

.PHONY: smoke
smoke: ## End-to-end smoke test (real server, real Postgres, real HTTP)
	$(PYTHON) scripts/smoke_test.py

.PHONY: demo
demo: ## Populated demo instance: embedded Postgres, 90 days of seeded history
	$(PYTHON) scripts/demo_server.py

.PHONY: drill
drill: ## Backup/restore drill: dump, restore into a fresh database, verify checksums
	$(PYTHON) scripts/backup_restore_drill.py --embedded

.PHONY: load-test
load-test: ## Load test against a running instance (needs --base-url and an API key)
	$(PYTHON) scripts/load_test.py --help

# ── frontend ─────────────────────────────────────────────────────────────────
# npm, not pnpm: the frontend is a standalone Vite app with no workspace, so the
# tool that ships with Node is one less thing to install.

NPM ?= npm
WEB := web

.PHONY: web-install
web-install: ## Install frontend dependencies
	cd $(WEB) && $(NPM) install

.PHONY: web-dev
web-dev: ## Run the frontend dev server on :5173 (proxies /api to :8000)
	cd $(WEB) && $(NPM) run dev

.PHONY: web-test
web-test: ## Frontend tests (vitest)
	cd $(WEB) && $(NPM) test

.PHONY: web-build
web-build: ## Build the frontend into web/dist, which FastAPI then serves at /
	cd $(WEB) && $(NPM) run build

.PHONY: check-web
check-web: ## Frontend typecheck + tests + build
	cd $(WEB) && $(NPM) run typecheck
	cd $(WEB) && $(NPM) test
	cd $(WEB) && $(NPM) run build

.PHONY: clean
clean: ## Remove caches and build artifacts
	rm -rf .pytest_cache .ruff_cache .mypy_cache htmlcov .coverage dist build
	rm -rf $(WEB)/dist $(WEB)/node_modules/.vite
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
