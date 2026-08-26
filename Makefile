# ==============================================================================
# CodeLens AI — developer task runner
#
#   make            # show this help
#   make demo       # build, boot, migrate and seed the whole stack
#
# Every recipe is plain POSIX sh, so this file works from Linux, macOS and a
# Windows Git-Bash shell. Docker Compose v2 syntax (`docker compose`, no
# hyphen) is used throughout.
#
# Git-Bash notes:
#   * Interactive targets (shell, psql, redis-cli) need a real TTY. If you see
#     "the input device is not a TTY", run them as e.g. `make psql TTY=winpty`.
#   * Celery's prefork pool does not work on native Windows; use
#     `make worker WORKER_OPTS=--pool=solo` for a host-native worker.
# ==============================================================================

.DEFAULT_GOAL := help

# ------------------------------------------------------------------------------
# Overridable configuration — any value can be replaced on the command line,
# e.g. `make logs SERVICE=worker` or `make test-backend PYTEST="pytest -x -vv"`.
# ------------------------------------------------------------------------------
COMPOSE       ?= docker compose
PYTHON        ?= python
PIP           ?= $(PYTHON) -m pip
NPM           ?= npm
PYTEST        ?= pytest
RUFF          ?= ruff
MYPY          ?= mypy
UVICORN       ?= uvicorn
CELERY        ?= celery

# Compose service names (build contract section 13, in the private codelens-docs repo).
API_SVC       ?= api
WORKER_SVC    ?= worker
BEAT_SVC      ?= beat
DB_SVC        ?= postgres
REDIS_SVC     ?= redis
QDRANT_SVC    ?= qdrant
WEB_SVC       ?= web

# Database credentials — keep in sync with DATABASE_URL in .env.
POSTGRES_USER ?= codelens
POSTGRES_DB   ?= codelens

# Host-native dev servers.
API_HOST      ?= 0.0.0.0
API_PORT      ?= 8000
CELERY_APP    ?= app.core.celery_app:celery_app
CELERY_QUEUES ?= analysis,indexing,publish,default
WORKER_OPTS   ?= --concurrency=2

# Optional arguments.
SERVICE       ?=
TTY           ?=
m             ?=

.PHONY: help up down build restart ps logs migrate revision seed reset-db psql \
        redis-cli shell api worker beat web test test-backend test-analyzer \
        test-ml test-frontend lint fmt typecheck install clean demo

# ------------------------------------------------------------------------------

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} /^##@/ {printf "\n\033[1m%s\033[0m\n", substr($$0, 5); next} /^[a-zA-Z0-9_.-]+:.*## / {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}' Makefile
	@echo ""

##@ Stack lifecycle

up: ## Start the full stack in the background (creates .env from the template)
	@test -f .env || cp .env.example .env
	$(COMPOSE) up -d
	@echo ""
	@echo "  API docs  http://localhost:8000/docs"
	@echo "  Dashboard http://localhost:5173"
	@echo "  Proxy     http://localhost:8080"
	@echo "  Grafana   http://localhost:3001"
	@echo ""

down: ## Stop the stack and remove its containers (named volumes are preserved)
	$(COMPOSE) down --remove-orphans

build: ## Rebuild every image, pulling fresher base layers
	$(COMPOSE) build --pull

restart: ## Restart every service, or one: make restart SERVICE=worker
	$(COMPOSE) restart $(SERVICE)

ps: ## Show the status of every container
	$(COMPOSE) ps

logs: ## Tail logs for all services, or one: make logs SERVICE=api
	$(COMPOSE) logs -f --tail=200 $(SERVICE)

##@ Database

migrate: ## Apply all Alembic migrations inside the api container
	$(COMPOSE) exec -T $(API_SVC) alembic upgrade head

revision: ## Autogenerate a migration: make revision m="add findings table"
	@test -n "$(m)" || (echo 'usage: make revision m="short description"'; exit 1)
	$(COMPOSE) exec -T $(API_SVC) alembic revision --autogenerate -m "$(m)"

seed: ## Load the demo organization, user, repository and sample analysis
	$(COMPOSE) exec -T $(API_SVC) python -m app.scripts.seed

reset-db: ## DESTRUCTIVE - drop the database, recreate it and re-run migrations
	@echo "Dropping and recreating database '$(POSTGRES_DB)' ..."
	-$(COMPOSE) stop $(API_SVC) $(WORKER_SVC) $(BEAT_SVC)
	$(COMPOSE) exec -T $(DB_SVC) psql -U $(POSTGRES_USER) -d postgres -c "DROP DATABASE IF EXISTS $(POSTGRES_DB) WITH (FORCE);"
	$(COMPOSE) exec -T $(DB_SVC) psql -U $(POSTGRES_USER) -d postgres -c "CREATE DATABASE $(POSTGRES_DB) OWNER $(POSTGRES_USER);"
	$(COMPOSE) start $(API_SVC) $(WORKER_SVC) $(BEAT_SVC)
	@i=0; while [ $$i -lt 30 ]; do $(COMPOSE) exec -T $(DB_SVC) pg_isready -U $(POSTGRES_USER) -d $(POSTGRES_DB) >/dev/null 2>&1 && break; i=$$((i + 1)); sleep 2; done
	$(MAKE) migrate

psql: ## Open an interactive psql session against the dev database
	$(TTY) $(COMPOSE) exec $(DB_SVC) psql -U $(POSTGRES_USER) -d $(POSTGRES_DB)

redis-cli: ## Open an interactive redis-cli session
	$(TTY) $(COMPOSE) exec $(REDIS_SVC) redis-cli

shell: ## Open an interactive shell inside the api container
	$(TTY) $(COMPOSE) exec $(API_SVC) bash

##@ Host-native dev servers (run `make install` first)

api: ## Run the FastAPI dev server on the host with autoreload
	cd backend && $(UVICORN) app.main:app --reload --host $(API_HOST) --port $(API_PORT)

worker: ## Run a Celery worker on the host across every queue
	cd backend && $(CELERY) -A $(CELERY_APP) worker --loglevel=INFO -Q $(CELERY_QUEUES) $(WORKER_OPTS)

beat: ## Run the Celery beat scheduler on the host
	cd backend && $(CELERY) -A $(CELERY_APP) beat --loglevel=INFO

web: ## Run the Vite dev server for the dashboard
	cd frontend && $(NPM) run dev

##@ Quality gates

test: test-backend test-analyzer test-ml test-frontend ## Run every test suite
	@echo "All test suites passed."

test-backend: ## Run the backend pytest suite
	cd backend && $(PYTEST) -q

test-analyzer: ## Run the analyzer pytest suite
	cd analyzer && $(PYTEST) -q

test-ml: ## Run the ml package pytest suite
	cd ml && $(PYTEST) -q

test-frontend: ## Run the frontend vitest suite once (non-watch)
	cd frontend && $(NPM) run test --if-present -- --run

lint: ## Lint Python with ruff and TypeScript with eslint
	cd backend && $(RUFF) check app tests
	cd analyzer && $(RUFF) check codelens_analyzer tests
	cd ml && $(RUFF) check codelens_ml tests
	cd frontend && $(NPM) run lint --if-present

fmt: ## Auto-format and auto-fix Python and TypeScript sources
	cd backend && $(RUFF) format app tests && $(RUFF) check --fix app tests
	cd analyzer && $(RUFF) format codelens_analyzer tests && $(RUFF) check --fix codelens_analyzer tests
	cd ml && $(RUFF) format codelens_ml tests && $(RUFF) check --fix codelens_ml tests
	cd frontend && $(NPM) run format --if-present

typecheck: ## Static type checking: mypy for Python, tsc for the frontend
	cd backend && $(MYPY) app
	cd analyzer && $(MYPY) codelens_analyzer
	cd ml && $(MYPY) codelens_ml
	cd frontend && $(NPM) exec -- tsc --noEmit

##@ Setup and housekeeping

install: ## Install backend, analyzer, ml and frontend dependencies for host-native dev
	cd backend && $(PIP) install -r requirements.txt -r requirements-dev.txt
	$(PIP) install -e analyzer -e ml
	cd frontend && $(NPM) install

clean: ## Remove caches, build artifacts, coverage output and local clones
	find . -name node_modules -prune -o -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -name node_modules -prune -o -type d -name '*.egg-info' -prune -exec rm -rf {} +
	find . -name node_modules -prune -o -type f -name '*.py[co]' -exec rm -f {} +
	rm -rf .pytest_cache .ruff_cache .mypy_cache .coverage coverage.xml htmlcov
	rm -rf backend/.pytest_cache backend/.ruff_cache backend/.mypy_cache
	rm -rf backend/.coverage backend/coverage.xml backend/htmlcov
	rm -rf analyzer/.pytest_cache analyzer/.ruff_cache analyzer/.mypy_cache
	rm -rf analyzer/build analyzer/dist
	rm -rf ml/.pytest_cache ml/.ruff_cache ml/.mypy_cache ml/build ml/dist
	rm -rf frontend/dist frontend/coverage frontend/.vite frontend/node_modules/.vite
	rm -rf clones
	@echo "Workspace cleaned."

demo: ## One command from zero to a running, seeded CodeLens
	$(MAKE) build
	$(MAKE) up
	@echo "Waiting for PostgreSQL to accept connections ..."
	@i=0; while [ $$i -lt 60 ]; do $(COMPOSE) exec -T $(DB_SVC) pg_isready -U $(POSTGRES_USER) -d $(POSTGRES_DB) >/dev/null 2>&1 && break; i=$$((i + 1)); sleep 2; done
	$(MAKE) migrate
	$(MAKE) seed
	@echo ""
	@echo "CodeLens is ready."
	@echo "  Dashboard  http://localhost:5173"
	@echo "  API docs   http://localhost:8000/docs"
	@echo "  Metrics    http://localhost:8000/metrics"
	@echo ""
