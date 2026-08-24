# CodeLens AI — backend image (api + celery worker + celery beat).
#
# IMPORTANT: the build context is the REPOSITORY ROOT, not backend/:
#     docker build -f backend/Dockerfile -t codelens/backend:local .
# That is required so the sibling `analyzer/` and `ml/` packages can be installed into the
# image. docker-compose.yml already declares `context: .` + `dockerfile: backend/Dockerfile`.
#
# Stage 1 (builder)  compiles wheels into a self-contained virtualenv at /opt/venv.
# Stage 2 (runtime)  copies that virtualenv onto a slim base plus the OS tooling the static
#                    analysers need (git for GitPython/clone, node+npm for eslint/npm audit).

# ======================================================================================
# Stage 1 — builder
# ======================================================================================
FROM python:3.12-slim AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120

# Build toolchain for any dependency without a cp312 manylinux wheel.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        build-essential \
        gcc \
        g++ \
        git \
        curl \
        ca-certificates \
        libpq-dev \
        pkg-config; \
    rm -rf /var/lib/apt/lists/*

# Self-contained virtualenv — copied wholesale into the runtime stage.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}" \
    VIRTUAL_ENV=/opt/venv

RUN python -m pip install --upgrade pip setuptools wheel

# Dependency layer first: it only invalidates when requirements.txt changes.
COPY backend/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt

# Static-analysis toolchain in its own layer. These are subprocess tools, not imports:
# the app runs fine without them (tools are reported as skipped), but the PR review is
# much weaker, so we do install them and let a resolution failure fail the build loudly.
COPY backend/requirements-analysis.txt /tmp/requirements-analysis.txt
RUN pip install -r /tmp/requirements-analysis.txt

# Isolated CLI tools. semgrep and pip-audit pin transitive dependencies that conflict with
# the application's (semgrep needs PyJWT 2.13; the API pins 2.10.1). They are executed as
# subprocesses and never imported, so each gets a private virtualenv and we put only its
# bin directory on PATH. This keeps a linter's dependency graph out of the app's.
RUN set -eux; \
    for spec in "semgrep==1.174.0" "pip-audit==2.10.1"; do \
        name="${spec%%=*}"; \
        python -m venv "/opt/tools/${name}"; \
        "/opt/tools/${name}/bin/pip" install --no-cache-dir --quiet "${spec}"; \
    done; \
    /opt/tools/semgrep/bin/semgrep --version; \
    /opt/tools/pip-audit/bin/pip-audit --version

# The two first-party local packages (`codelens-analyzer`, `codelens-ml`). Their own
# dependency pins (tree-sitter, networkx, xgboost, pandas, ...) come from their pyproject.
COPY analyzer/ /src/analyzer/
COPY ml/ /src/ml/
RUN pip install /src/analyzer /src/ml

# Fail the build early if the installed packages are not importable.
RUN python -c "import codelens_analyzer, codelens_ml; print('analyzer+ml ok')"

# ======================================================================================
# Stage 2 — runtime
# ======================================================================================
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONFAULTHANDLER=1 \
    PATH="/opt/venv/bin:/opt/tools/semgrep/bin:/opt/tools/pip-audit/bin:${PATH}" \
    VIRTUAL_ENV=/opt/venv \
    CLONE_DIR=/tmp/codelens/repos \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NPM_CONFIG_FUND=false \
    NPM_CONFIG_AUDIT_LEVEL=low

# Runtime OS packages only:
#   git        — GitPython clone/fetch/diff/history (codelens_analyzer.git.*)
#   nodejs/npm — eslint + `npm audit` static-analysis tools (codelens_analyzer.static_analysis)
#   curl       — container HEALTHCHECK
#   libpq5     — psycopg 3 runtime (the [binary] wheel bundles libpq, this is belt-and-braces)
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        git \
        curl \
        ca-certificates \
        libpq5 \
        nodejs \
        npm \
        tini; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man /root/.npm; \
    git --version; node --version; npm --version

# Unprivileged runtime user. Analysed repositories are never executed, but they are
# untrusted input, so nothing here runs as root.
RUN set -eux; \
    groupadd --gid 10001 codelens; \
    useradd --uid 10001 --gid 10001 --create-home --home-dir /home/codelens --shell /usr/sbin/nologin codelens

COPY --from=builder --chown=codelens:codelens /opt/venv /opt/venv

# Isolated static-analysis CLIs (semgrep, pip-audit). Their bin directories are already on
# PATH above, so `shutil.which("semgrep")` resolves and StaticTool.is_available() is True.
COPY --from=builder --chown=codelens:codelens /opt/tools /opt/tools

# Application source. WORKDIR is backend/ so that both `app.main` and `alembic.ini`
# resolve without extra path juggling.
WORKDIR /app/backend
COPY --chown=codelens:codelens backend/ /app/backend/

# Clone workspace. Creating it here (owned by codelens) means the `clones` named volume
# inherits the right ownership the first time Docker populates it.
RUN set -eux; \
    mkdir -p /tmp/codelens/repos; \
    chown -R codelens:codelens /tmp/codelens /app; \
    chmod 750 /tmp/codelens/repos

USER codelens

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=5 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# tini reaps the short-lived static-analysis subprocesses the analyser spawns.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
