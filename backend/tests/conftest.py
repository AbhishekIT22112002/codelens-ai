"""The shared test harness: environment, database, client, tenancy and offline stubs.

Every other test module imports from here and **must not redefine any of it**.

What this file guarantees
-------------------------

**A dedicated database.** The environment is pinned *before* ``app.core.config`` is
imported, so ``settings.database_url`` names ``codelens_test`` on port **55432** (the
container; native PostgreSQL owns 5432/5433 on this machine and is never touched). The
database is created if absent and the schema is built once per session. If PostgreSQL is
unreachable the whole run **skips** with a precise reason — the suite must not hard-fail
on a machine with no Docker. That guard lives in :func:`db_engine` alone.

**Order independence.** :func:`db_session` runs each test inside an outer transaction on
a dedicated connection and hands the ORM a ``Session`` with
``join_transaction_mode="create_savepoint"``. A ``commit()`` inside a route therefore
releases a SAVEPOINT rather than the outer transaction, and the outer transaction is
rolled back when the test ends. Nothing a test writes — including rows committed by
``POST /auth/register`` — survives it. The naive version of this fixture (a plain
``Session`` bound to the engine) silently leaks committed rows into the next test.

**The real application.** Tests drive ``app.main:app`` through ``TestClient``. The only
dependency ever overridden is ``app.core.db.get_db``, replaced by the test's own
transactional session. The router, the middleware stack, the error envelope and the
rate limiter are all the production ones.

**No network.** :func:`no_network` fails any non-loopback socket connect, and
:func:`stub_github` / :func:`stub_llm` are autouse, so no test can reach GitHub or a
model provider even by accident. The LLM seam is the offline ``MockLLMProvider`` from
ADR-0011 (``LLM_PROVIDER=mock``), wrapped in a recorder — not a hand-rolled fake.
Embeddings need no stub: ``EMBEDDING_PROVIDER=hash`` is already deterministic and
offline.

**Deterministic rate limiting.** The real limiter talks to Redis. :func:`rate_limiter`
replaces it with an in-memory counter that is *fresh for every test*, so per-route
budgets (``auth:register`` = 5/min, ``auth:login`` = 10/min) are exercised honestly
without a broker and without leaking a spent budget into the next test.

Environment overrides
---------------------

``CODELENS_TEST_DATABASE_URL``
    Point the suite at a different PostgreSQL. Defaults to
    ``postgresql+psycopg://codelens:codelens@localhost:55432/codelens_test``.
``CODELENS_TEST_RECREATE=1``
    Drop and rebuild the schema at session start, after a model change.
"""

# ruff: noqa: E402 - the environment must be pinned before any `app.*` import runs.

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

# ======================================================================================
# Environment pinning — MUST run before `app.core.config` is imported anywhere
# ======================================================================================
#
# `Settings` is a module-level singleton built at import time, so by the time any
# `app.*` module is loaded these values are already frozen in. Assignment (not
# `setdefault`) is deliberate: a stray `.env` or an inherited shell variable must never
# be able to point the suite at the development database and drop its tables.

#: DSN of the throwaway database. 55432 is the Docker container; 5432/5433 are the
#: machine's native PostgreSQL and are deliberately out of reach.
TEST_DATABASE_URL: str = os.environ.get(
    "CODELENS_TEST_DATABASE_URL",
    "postgresql+psycopg://codelens:codelens@localhost:55432/codelens_test",
)

#: Fixed signing key, so a token minted in one test verifies in another and a token
#: signed with anything else is provably rejected.
TEST_SECRET_KEY: str = "test-secret-key-for-the-codelens-suite-only"

#: Repository root, derived from this file: backend/tests/conftest.py -> ../../
REPO_ROOT: Path = Path(__file__).resolve().parents[2]

os.environ["ENVIRONMENT"] = "test"
os.environ["DEBUG"] = "false"
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["SECRET_KEY"] = TEST_SECRET_KEY
os.environ["LLM_PROVIDER"] = "mock"
os.environ["EMBEDDING_PROVIDER"] = "hash"
os.environ["GITHUB_APP_ID"] = ""
os.environ["GITHUB_APP_PRIVATE_KEY"] = ""
os.environ["GITHUB_APP_PRIVATE_KEY_PATH"] = ""
os.environ["GITHUB_CLIENT_ID"] = ""
os.environ["GITHUB_CLIENT_SECRET"] = ""
os.environ["GITHUB_WEBHOOK_SECRET"] = ""
os.environ["QDRANT_URL"] = ""
os.environ["OTEL_ENABLED"] = "false"
os.environ["LOG_LEVEL"] = "WARNING"
os.environ["LOG_JSON"] = "false"
# High enough that the global middleware budget never fires mid-suite. Per-route budgets
# (auth:register = 5, auth:login = 10) are small on purpose and stay enforceable.
os.environ["RATE_LIMIT_PER_MINUTE"] = "100000"
# Never used for real traffic (Redis is stubbed), but db 15 keeps a live local Redis
# from sharing keys with the development stack if one happens to be running.
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")

# `codelens_analyzer` is a sibling package, not installed into the backend. Putting it on
# the path is what makes GET /health/ready report the (required) analyzer component as
# `ok` rather than `unavailable`, which is the difference between a 200 and a 503.
_ANALYZER_PATH = str(REPO_ROOT / "analyzer")
if _ANALYZER_PATH not in sys.path:
    sys.path.insert(0, _ANALYZER_PATH)

# ======================================================================================
# Application imports (safe now that the environment is pinned)
# ======================================================================================

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app import main as main_module
from app.core import db as db_module, rate_limit as rate_limit_module
from app.core.config import Settings, settings
from app.core.db import get_db
from app.core.rate_limit import RateLimitStatus
from app.core.security import create_access_token
from app.main import app
from app.models import (
    AnalysisJob,
    Base,
    Conversation,
    File,
    GitHubInstallation,
    Organization,
    PRAnalysis,
    PullRequest,
    Repository,
    RepositoryVersion,
    Symbol,
    User,
    UserRole,
)
from app.services.ai import llm as llm_module
from app.services.ai.llm import LLMMessage, LLMResponse, MockLLMProvider
from app.services.github import app_auth as app_auth_module
from app.services.github.client import GitHubClient
from tests import factories
from tests.factories import DEFAULT_PASSWORD

__all__ = [
    "DEFAULT_PASSWORD",
    "REPO_ROOT",
    "TEST_DATABASE_URL",
    "TEST_SECRET_KEY",
    "MemoryRateLimiter",
    "RecordingLLMProvider",
    "StubGitHub",
]


# ======================================================================================
# Database
# ======================================================================================


def _ensure_database_exists(url_string: str) -> None:
    """Create the test database if it does not exist yet.

    Connects to the ``postgres`` maintenance database on the same server in
    ``AUTOCOMMIT`` (``CREATE DATABASE`` cannot run inside a transaction) and issues the
    create only when ``pg_database`` says it is missing.

    Args:
        url_string: The test DSN.

    Raises:
        OperationalError: The server is unreachable — the caller turns this into a skip.
    """
    url = make_url(url_string)
    database = url.database or "codelens_test"
    admin_engine = create_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    try:
        with admin_engine.connect() as connection:
            exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": database},
            ).scalar()
            if not exists:
                # The identifier comes from our own constant, not from user input; it is
                # still quoted so a database name with a hyphen works.
                connection.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        admin_engine.dispose()


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    """Session-scoped engine bound to ``codelens_test``, with the schema built once.

    This is the single place PostgreSQL availability is checked. When the server cannot
    be reached, every test that needs a database is skipped with a reason that names the
    DSN and the override, instead of the run collapsing into connection errors.

    Yields:
        ``app.core.db.engine`` — the *same* engine the application uses, because the
        environment was pinned before it was constructed. That matters: it is what makes
        ``check_database()`` (and therefore ``GET /health/ready``) probe the test
        database rather than the development one.
    """
    try:
        _ensure_database_exists(TEST_DATABASE_URL)
    except OperationalError as exc:
        pytest.skip(
            "PostgreSQL is not reachable at "
            f"{make_url(TEST_DATABASE_URL).render_as_string(hide_password=True)}. "
            "Start the local container (it listens on 55432) or set "
            f"CODELENS_TEST_DATABASE_URL. Driver said: {type(exc).__name__}."
        )

    engine = db_module.engine
    if os.environ.get("CODELENS_TEST_RECREATE") == "1":
        Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session(db_engine: Engine) -> Iterator[Session]:
    """A ``Session`` inside a transaction that is rolled back when the test ends.

    The connection owns an outer transaction that the session never sees. The session is
    opened with ``join_transaction_mode="create_savepoint"``, so:

    * ``session.flush()``    -> writes inside the SAVEPOINT;
    * ``session.commit()``   -> ``RELEASE SAVEPOINT``, then a new one — the outer
      transaction is untouched, so a route's ``db.commit()`` cannot escape the test;
    * ``session.rollback()`` -> ``ROLLBACK TO SAVEPOINT`` — a route's error path still
      works, and still cannot escape;
    * teardown               -> ``ROLLBACK`` of the outer transaction, discarding
      everything.

    ``expire_on_commit=False`` and ``autoflush=False`` mirror ``app.core.db.SessionLocal``
    so objects behave here exactly as they do in production.

    Yields:
        The transactional session, which is also what ``get_db`` resolves to inside a
        request for the duration of the test.
    """
    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        future=True,
    )
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


# ======================================================================================
# Application lifespan and HTTP clients
# ======================================================================================


@pytest.fixture(scope="session", autouse=True)
def application_lifespan() -> Iterator[None]:
    """Run the app's startup/shutdown once for the whole session.

    Autouse and session-scoped, so it is set up before every other fixture and torn down
    after all of them. The lifespan opens no connections by design (build-contract
    section 5 — ``worker`` and ``beat`` wait on ``api: service_healthy``), so running it
    is cheap; running it means a regression that breaks startup fails the suite instead
    of hiding behind per-test clients that never boot the app.

    The per-test :func:`client` fixtures deliberately do *not* re-enter the lifespan:
    its shutdown disposes the shared engine, which would pull the rug out from under a
    still-open ``db_session``.
    """
    with TestClient(app):
        yield


@pytest.fixture()
def override_db(db_session: Session) -> Iterator[Session]:
    """Point ``app.core.db.get_db`` at the test's transactional session.

    Restores whatever the overrides mapping held before, rather than clearing it wholesale
    — clearing would silently discard an override a test installed itself.

    Yields:
        The same session as :func:`db_session`, for convenience.
    """

    def _get_test_db() -> Iterator[Session]:
        yield db_session

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _get_test_db
    try:
        yield db_session
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


@pytest.fixture()
def client(override_db: Session) -> Iterator[TestClient]:
    """An **unauthenticated** ``TestClient`` on the real ``app.main:app``.

    ``raise_server_exceptions=False`` so an unhandled server error arrives as the 500
    envelope the production stack would return, and a test can assert on the body
    instead of seeing the traceback escape into pytest.

    Yields:
        The client. Its ``base_url`` is ``http://testserver``; request paths are absolute
        (``/api/v1/...``).
    """
    test_client = TestClient(app, raise_server_exceptions=False)
    try:
        yield test_client
    finally:
        test_client.close()


@pytest.fixture()
def authed_client(
    override_db: Session,
    auth_headers: dict[str, str],
) -> Iterator[TestClient]:
    """A ``TestClient`` that sends :func:`user`'s bearer token on every request.

    A separate instance from :func:`client`, so a test can hold both and compare an
    authenticated call against an anonymous one.

    Yields:
        The authenticated client for organization ``org``.
    """
    test_client = TestClient(app, raise_server_exceptions=False, headers=auth_headers)
    try:
        yield test_client
    finally:
        test_client.close()


@pytest.fixture()
def admin_client(
    override_db: Session,
    admin_headers: dict[str, str],
) -> Iterator[TestClient]:
    """A ``TestClient`` authenticated as :func:`admin_user` (role ``admin``) in ``org``.

    Needed by the three role-gated routes: ``PATCH``/``DELETE /repositories/{id}`` and
    ``POST /github/installations/{id}/sync``.

    Yields:
        The admin-authenticated client.
    """
    test_client = TestClient(app, raise_server_exceptions=False, headers=admin_headers)
    try:
        yield test_client
    finally:
        test_client.close()


@pytest.fixture()
def other_org_client(
    override_db: Session,
    other_org_headers: dict[str, str],
) -> Iterator[TestClient]:
    """A ``TestClient`` authenticated as a member of a **different** organization.

    This is the fixture every tenancy test drives: any id belonging to ``org`` must come
    back **404** through this client, never 403 and never 200.

    Yields:
        The authenticated client for ``other_org``.
    """
    test_client = TestClient(app, raise_server_exceptions=False, headers=other_org_headers)
    try:
        yield test_client
    finally:
        test_client.close()


# ======================================================================================
# Tenancy fixtures
# ======================================================================================


@pytest.fixture()
def org(db_session: Session) -> Organization:
    """The organization under test — the tenant that owns every other fixture here."""
    return factories.make_organization(db_session, name="Acme Engineering")


@pytest.fixture()
def user(db_session: Session, org: Organization) -> User:
    """An active ``member`` of :func:`org`.

    Deliberately the *least* privileged role, so a route that should require ``admin``
    fails loudly here instead of silently passing.
    """
    return factories.make_user(
        db_session,
        organization=org,
        email="member@acme.example.com",
        full_name="Ada Member",
        role=UserRole.MEMBER,
    )


@pytest.fixture()
def admin_user(db_session: Session, org: Organization) -> User:
    """An active ``admin`` of :func:`org` (also satisfies ``require_role(ADMIN)``)."""
    return factories.make_user(
        db_session,
        organization=org,
        email="admin@acme.example.com",
        full_name="Ivy Admin",
        role=UserRole.ADMIN,
    )


@pytest.fixture()
def owner_user(db_session: Session, org: Organization) -> User:
    """An active ``owner`` of :func:`org` — the only role that clears ``require_role(OWNER)``."""
    return factories.make_user(
        db_session,
        organization=org,
        email="owner@acme.example.com",
        full_name="Otto Owner",
        role=UserRole.OWNER,
    )


@pytest.fixture()
def other_org(db_session: Session) -> Organization:
    """A second, unrelated tenant. Nothing in it may ever be reachable from :func:`org`."""
    return factories.make_organization(db_session, name="Globex Industries")


@pytest.fixture()
def other_org_user(db_session: Session, other_org: Organization) -> User:
    """An active ``owner`` of :func:`other_org` — the attacker in every tenancy test.

    Given the strongest role inside their own organization on purpose: a 404 for
    ``org``'s resources must come from the tenant filter, not from a role check that
    happened to fire first.
    """
    return factories.make_user(
        db_session,
        organization=other_org,
        email="owner@globex.example.com",
        full_name="Hank Scorpio",
        role=UserRole.OWNER,
    )


# ======================================================================================
# Authentication
# ======================================================================================


@pytest.fixture()
def auth_headers_for() -> Callable[..., dict[str, str]]:
    """Return a helper that mints a **real** JWT for any user.

    The token is produced by :func:`app.core.security.create_access_token` — the same
    function ``POST /auth/login`` uses — so signature, issuer, ``type`` and ``exp`` are
    all genuine. Never hand-roll a token in a test; use this.

    Usage::

        headers = auth_headers_for(user)
        stale = auth_headers_for(user, expires_delta=timedelta(seconds=-10))
        headers = auth_headers_for(user, scope="custom")  # extra claims

    Returns:
        ``(user, *, expires_delta=None, **extra_claims) -> {"Authorization": "Bearer ..."}``.
        Reserved claims (``sub``, ``exp``, ``iat``, ``nbf``, ``jti``, ``type``, ``iss``)
        cannot be overridden through ``extra_claims``; ``create_access_token`` drops them.
    """

    def _headers(
        target: User,
        *,
        expires_delta: timedelta | int | float | None = None,
        **extra_claims: Any,
    ) -> dict[str, str]:
        token = create_access_token(
            str(target.id),
            expires_delta,
            extra={
                "org": str(target.organization_id),
                "role": target.role.value,
                **extra_claims,
            },
        )
        return {"Authorization": f"Bearer {token}"}

    return _headers


@pytest.fixture()
def auth_headers(
    user: User,
    auth_headers_for: Callable[..., dict[str, str]],
) -> dict[str, str]:
    """Bearer headers for :func:`user` (an active ``member`` of ``org``)."""
    return auth_headers_for(user)


@pytest.fixture()
def admin_headers(
    admin_user: User,
    auth_headers_for: Callable[..., dict[str, str]],
) -> dict[str, str]:
    """Bearer headers for :func:`admin_user`."""
    return auth_headers_for(admin_user)


@pytest.fixture()
def other_org_headers(
    other_org_user: User,
    auth_headers_for: Callable[..., dict[str, str]],
) -> dict[str, str]:
    """Bearer headers for :func:`other_org_user` — the foreign tenant."""
    return auth_headers_for(other_org_user)


# ======================================================================================
# Persisted domain fixtures
# ======================================================================================


@pytest.fixture()
def github_installation(db_session: Session, org: Organization) -> GitHubInstallation:
    """A GitHub App installation owned by :func:`org`."""
    return factories.make_installation(
        db_session,
        organization=org,
        installation_id=42_424_242,
        account_login="acme-eng",
    )


@pytest.fixture()
def repository(db_session: Session, org: Organization) -> Repository:
    """An active, analysis-enabled repository owned by :func:`org`.

    Connected without an installation (the public-clone-URL path), so tests do not need
    GitHub credentials to reach it.
    """
    return factories.make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/payments",
        github_repo_id=555_001,
    )


@pytest.fixture()
def other_repository(db_session: Session, other_org: Organization) -> Repository:
    """A repository owned by :func:`other_org`, for the reverse direction of tenancy tests."""
    return factories.make_repository(
        db_session,
        organization=other_org,
        full_name="globex/hammer",
        github_repo_id=555_002,
    )


@pytest.fixture()
def repository_version(db_session: Session, repository: Repository) -> RepositoryVersion:
    """An ``INDEXED`` baseline snapshot of :func:`repository`.

    ``repository.last_indexed_sha`` / ``last_indexed_at`` are updated to match, so the
    repository looks like one that has actually been indexed.
    """
    version = factories.make_repository_version(
        db_session,
        repository=repository,
        branch=repository.default_branch,
        file_count=2,
        symbol_count=2,
        relationship_count=1,
    )
    repository.last_indexed_sha = version.commit_sha
    repository.last_indexed_at = version.indexed_at
    db_session.flush()
    return version


@pytest.fixture()
def source_file(db_session: Session, repository_version: RepositoryVersion) -> File:
    """A non-test source file inside :func:`repository_version`."""
    return factories.make_file(
        db_session,
        version=repository_version,
        path="src/payments/service.py",
    )


@pytest.fixture()
def symbol(
    db_session: Session,
    repository_version: RepositoryVersion,
    source_file: File,
) -> Symbol:
    """An exported function symbol in :func:`source_file`."""
    return factories.make_symbol(
        db_session,
        version=repository_version,
        file=source_file,
        name="charge_card",
        qualified_name="src.payments.service.charge_card",
    )


@pytest.fixture()
def symbols(
    db_session: Session,
    repository_version: RepositoryVersion,
    source_file: File,
    symbol: Symbol,
) -> list[Symbol]:
    """Three symbols plus one resolved ``CALLS`` edge into :func:`symbol`.

    Enough shape for graph traversal, search and impact endpoints to return something
    non-trivial. The list is ``[charge_card, refund_card, checkout_handler]``; the edge
    runs ``checkout_handler -> charge_card``.
    """
    refund = factories.make_symbol(
        db_session,
        version=repository_version,
        file=source_file,
        name="refund_card",
        qualified_name="src.payments.service.refund_card",
    )
    caller_file = factories.make_file(
        db_session,
        version=repository_version,
        path="src/payments/api.py",
    )
    caller = factories.make_symbol(
        db_session,
        version=repository_version,
        file=caller_file,
        name="checkout_handler",
        qualified_name="src.payments.api.checkout_handler",
    )
    factories.make_relationship(
        db_session,
        version=repository_version,
        source_symbol=caller,
        target_symbol=symbol,
    )
    return [symbol, refund, caller]


@pytest.fixture()
def pull_request(db_session: Session, repository: Repository) -> PullRequest:
    """An open pull request on :func:`repository`."""
    return factories.make_pull_request(
        db_session,
        repository=repository,
        number=101,
        github_pr_id=900_101,
        title="Charge cards in minor units",
    )


@pytest.fixture()
def pr_analysis(
    db_session: Session,
    repository: Repository,
    pull_request: PullRequest,
) -> PRAnalysis:
    """A completed analysis of :func:`pull_request`, scored ``high``."""
    return factories.make_pr_analysis(
        db_session,
        pull_request=pull_request,
        repository=repository,
    )


@pytest.fixture()
def analysis_job(db_session: Session, repository: Repository) -> AnalysisJob:
    """A ``QUEUED`` ``repository_index`` job for :func:`repository`.

    Its ``idempotency_key`` is built with the production
    :func:`app.workers.idempotency.build_idempotency_key`, so ``get_or_create_job`` will
    find *this* row when a route is asked to index the same commit again.
    """
    return factories.make_analysis_job(db_session, repository=repository)


@pytest.fixture()
def conversation(
    db_session: Session,
    repository: Repository,
    user: User,
) -> Conversation:
    """An assistant conversation on :func:`repository`, started by :func:`user`."""
    return factories.make_conversation(
        db_session,
        repository=repository,
        user=user,
        title="Why is charge_card slow?",
    )


# ======================================================================================
# Settings
# ======================================================================================


@pytest.fixture()
def settings_override(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Settings]:
    """Return a helper that patches fields on the ``app.core.config.settings`` singleton.

    Values are restored by ``monkeypatch`` when the test ends. Unknown field names raise
    immediately rather than quietly adding an attribute nothing reads.

    Beware of what is read **once at import**: ``settings.rate_limit_per_minute`` and
    ``settings.prometheus_enabled`` are baked into the middleware stack when
    ``create_app()`` runs, so overriding them here changes what routes and probes see but
    not the already-built middleware. Overriding them and calling ``create_app()`` builds
    a fresh application that does honour them.

    Usage::

        def test_metrics_can_be_disabled(client, settings_override):
            settings_override(prometheus_enabled=False)
            assert client.get("/metrics").status_code == 404

    Returns:
        ``(**fields) -> Settings`` — the patched singleton.
    """

    def _override(**fields: Any) -> Settings:
        for name, value in fields.items():
            if name not in type(settings).model_fields:
                raise AttributeError(
                    f"{name!r} is not a field on Settings; "
                    f"known fields: {sorted(type(settings).model_fields)}"
                )
            monkeypatch.setattr(settings, name, value, raising=False)
        return settings

    return _override


# ======================================================================================
# Offline guards and provider stubs
# ======================================================================================

#: Hosts a test is allowed to open a socket to: the loopback interface only. PostgreSQL
#: (55432) and a local Redis both live here; everything else is a bug in a test.
_LOOPBACK_HOSTS = frozenset({"", "0.0.0.0", "127.0.0.1", "::", "::1", "localhost"})


def _is_loopback(address: Any) -> bool:
    """Return ``True`` when ``address`` names the local machine.

    Args:
        address: The value passed to ``socket.socket.connect``. A ``str`` is an AF_UNIX
            path and is always allowed; a tuple's first element is the host.

    Returns:
        Whether the connection may proceed.
    """
    if not isinstance(address, tuple) or not address:
        return True
    host = address[0]
    if not isinstance(host, str):
        return False
    normalised = host.strip("[]").lower()
    return (
        normalised in _LOOPBACK_HOSTS
        or normalised.startswith("127.")
        or normalised.startswith("::ffff:127.")
    )


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any socket connect that leaves the loopback interface.

    Autouse, so a test that forgets to stub an outbound call gets a loud, immediate
    ``RuntimeError`` naming the address instead of a multi-second timeout, a flaky
    result, or — worst of all — a real request to github.com from CI.

    Loopback is allowed because PostgreSQL (55432) and Redis (6379) are legitimately
    local. AF_UNIX addresses are allowed for the same reason.
    """
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _refuse(address: Any) -> RuntimeError:
        return RuntimeError(
            f"Network access is disabled in tests, but something tried to connect to "
            f"{address!r}. Stub the call at its provider seam (see the stub_github and "
            f"stub_llm fixtures) instead of reaching the network."
        )

    def _guarded_connect(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise _refuse(address)
        return real_connect(self, address)

    def _guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise _refuse(address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)


class MemoryRateLimiter:
    """In-memory stand-in for :class:`app.core.rate_limit.RateLimiter`.

    Same ``check``/``peek``/``reset`` surface, no Redis, no clock-bucketing: counters
    live for the life of one test, which is exactly the isolation the real limiter
    cannot give (its Redis window would carry a spent budget into the next test and
    make 429s appear from nowhere).

    Attributes:
        calls: Every ``(key, limit, window)`` triple that was checked, in order.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, int]] = []
        self._counts: dict[str, int] = {}

    def check(self, key: str, limit: int, window_seconds: int) -> RateLimitStatus:
        """Consume one unit of ``key``'s budget and report the result.

        Args:
            key: Caller identity plus scope, as built by the limiter's callers.
            limit: Requests allowed per window. ``<= 0`` denies everything, matching
                the real limiter.
            window_seconds: Window length, reflected in ``reset_at`` only.

        Returns:
            The resulting :class:`~app.core.rate_limit.RateLimitStatus`.
        """
        window = max(int(window_seconds), 1)
        reset_at = datetime.now(UTC) + timedelta(seconds=window)
        if limit <= 0:
            return RateLimitStatus(allowed=False, remaining=0, reset_at=reset_at, limit=limit)

        self.calls.append((key, limit, window))
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        return RateLimitStatus(
            allowed=count <= limit,
            remaining=max(limit - count, 0),
            reset_at=reset_at,
            limit=limit,
        )

    def peek(self, key: str, limit: int, window_seconds: int) -> int:
        """Return ``key``'s current count without consuming a unit."""
        return self._counts.get(key, 0)

    def reset(self, key: str | None = None, window_seconds: int = 60) -> None:
        """Forget ``key``'s count, or every count when ``key`` is ``None``."""
        if key is None:
            self._counts.clear()
        else:
            self._counts.pop(key, None)


@pytest.fixture(autouse=True)
def rate_limiter(monkeypatch: pytest.MonkeyPatch) -> MemoryRateLimiter:
    """Replace the Redis-backed limiter with a fresh in-memory one for this test.

    Both seams are patched: ``app.core.rate_limit.get_rate_limiter`` (used by the
    per-route ``Depends(rate_limit(...))`` guards) and ``app.main.get_rate_limiter``
    (used by ``RateLimitMiddleware``, which imported the name at module load).

    Because the counter starts empty in every test, per-route budgets are honestly
    enforceable::

        def test_register_is_throttled(client):
            for _ in range(REGISTER_RATE_LIMIT):
                client.post("/api/v1/auth/register", json={...})
            assert client.post("/api/v1/auth/register", json={...}).status_code == 429

    Returns:
        The limiter, so a test can inspect ``.calls`` or pre-fill a budget.
    """
    limiter = MemoryRateLimiter()
    monkeypatch.setattr(rate_limit_module, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return limiter


class RecordingLLMProvider:
    """The offline :class:`~app.services.ai.llm.MockLLMProvider`, wrapped in a recorder.

    ADR-0011's mock is the provider under test — it derives real findings from the
    prompt's evidence block — so this wrapper delegates to it rather than inventing
    answers. What it adds is a record of every call (for asserting *what* was sent, and
    that it was redacted) and a queue for forcing a specific answer.

    Attributes:
        calls: One dict per ``complete()`` call, with ``messages``, ``max_tokens``,
            ``temperature`` and ``json_schema``.
    """

    def __init__(self, inner: MockLLMProvider) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []
        self._queued: list[LLMResponse] = []

    @property
    def name(self) -> str:
        """Provider name — ``"mock"``, which is what ``/health/ready`` reports."""
        return self._inner.name

    @property
    def model(self) -> str:
        """Model id the mock reports."""
        return self._inner.model

    @property
    def available(self) -> bool:
        """Always ``True``: the mock has no dependencies."""
        return True

    @property
    def last_prompt(self) -> str:
        """Every message of the most recent call, joined — handy for redaction asserts."""
        if not self.calls:
            return ""
        return "\n".join(message.content for message in self.calls[-1]["messages"])

    def queue_response(self, text: str, **fields: Any) -> LLMResponse:
        """Force the next ``complete()`` to return ``text`` instead of calling the mock.

        Args:
            text: The response body (a JSON document for schema-constrained calls).
            **fields: Any other :class:`~app.services.ai.llm.LLMResponse` field.

        Returns:
            The queued response, so a test can assert identity.
        """
        response = LLMResponse(
            text=text,
            model=fields.pop("model", self.model),
            provider=fields.pop("provider", "mock"),
            finish_reason=fields.pop("finish_reason", "stop"),
            **fields,
        )
        self._queued.append(response)
        return response

    def complete(
        self,
        messages: Any,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Record the call, then answer from the queue or from the real mock provider."""
        recorded = [
            message
            if isinstance(message, LLMMessage)
            else LLMMessage(role=message["role"], content=message["content"])
            for message in messages
        ]
        self.calls.append(
            {
                "messages": recorded,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "json_schema": json_schema,
            }
        )
        if self._queued:
            return self._queued.pop(0)
        return self._inner.complete(
            recorded,
            max_tokens=max_tokens,
            temperature=temperature,
            json_schema=json_schema,
        )


@pytest.fixture(autouse=True)
def stub_llm(monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordingLLMProvider]:
    """Route every LLM call to the offline mock provider, and record it.

    Autouse: no test can reach a model API even by forgetting to ask for the fixture.
    All three seams are patched — ``app.services.ai.llm.get_llm_provider`` (used by the
    readiness probe and by ``orchestrator`` through a function-local import),
    ``app.services.ai.assistant.get_llm_provider`` (imported at module load) and the
    ``app.services.ai`` re-export.

    Returns:
        The :class:`RecordingLLMProvider`. Request it by name to assert on ``.calls``,
        ``.last_prompt``, or to ``queue_response(...)``.
    """
    from app.services import ai as ai_package
    from app.services.ai import assistant as assistant_module

    provider = RecordingLLMProvider(MockLLMProvider())
    llm_module.reset_llm_provider_cache()

    def _get_provider(name: str | None = None) -> RecordingLLMProvider:
        return provider

    monkeypatch.setattr(llm_module, "get_llm_provider", _get_provider)
    monkeypatch.setattr(assistant_module, "get_llm_provider", _get_provider)
    monkeypatch.setattr(ai_package, "get_llm_provider", _get_provider, raising=False)
    yield provider
    llm_module.reset_llm_provider_cache()


class StubGitHub:
    """An in-memory GitHub, wired into the real client so its logic is still exercised.

    Rather than replacing :class:`~app.services.github.client.GitHubClient` with a fake,
    this hands the genuine client an ``httpx.MockTransport``. Retries, ``Link``-header
    pagination, rate-limit handling and error translation therefore all run for real;
    only the socket is gone.

    By default the App is **not configured**, which is the honest default for a test
    environment with no credentials: ``GET /github/install`` and friends answer
    ``503 github_not_configured`` (build-contract section 15). Call :meth:`enable` to
    make the App configured — that mints a throwaway RSA key so ``app_jwt()`` really
    signs, and registers a default installation-token route.

    Attributes:
        requests: Every ``httpx.Request`` the application made, in order.
    """

    #: Process-wide throwaway RSA key, generated at most once (keygen costs ~100 ms).
    _private_key_pem: str | None = None

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.requests: list[httpx.Request] = []
        self._routes: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._install_transport()

    # ------------------------------------------------------------------ routing --

    def route(
        self,
        method: str,
        path: str,
        *,
        status_code: int = 200,
        json: Any = None,
        text: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Register the reply for one ``(method, path)`` pair.

        Registering the same pair more than once builds a queue: successive calls get
        successive replies, and the last one repeats once the queue is down to one.

        Args:
            method: HTTP method, case-insensitive.
            path: URL path only, e.g. ``"/repos/acme/payments"`` — no host, no query.
            status_code: Status to answer with.
            json: JSON body.
            text: Text body, when ``json`` is not appropriate.
            headers: Extra response headers (``Link``, ``X-RateLimit-*``, ...).
        """
        key = (method.upper(), path)
        self._routes.setdefault(key, []).append(
            {"status_code": status_code, "json": json, "text": text, "headers": headers or {}}
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one request from the registered routes.

        Args:
            request: The outbound request the application built.

        Returns:
            The registered response, or a 404 whose body says which route was missing —
            an unrouted call should read as a missing stub, not as GitHub saying no.
        """
        self.requests.append(request)
        queue = self._routes.get((request.method.upper(), request.url.path))
        if not queue:
            return httpx.Response(
                404,
                json={
                    "message": (
                        f"StubGitHub has no route for {request.method} {request.url.path}; "
                        "register one with stub_github.route(...)."
                    )
                },
                request=request,
            )
        spec = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(
            spec["status_code"],
            json=spec["json"],
            text=spec["text"],
            headers=spec["headers"],
            request=request,
        )

    def requests_for(self, method: str, path: str) -> list[httpx.Request]:
        """Return the recorded requests matching one ``(method, path)`` pair."""
        wanted = (method.upper(), path)
        return [r for r in self.requests if (r.method.upper(), r.url.path) == wanted]

    # ------------------------------------------------------------ configuration --

    @classmethod
    def private_key_pem(cls) -> str:
        """Return a throwaway RS256 private key, generated at most once per process."""
        if cls._private_key_pem is None:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa

            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            cls._private_key_pem = key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ).decode("utf-8")
        return cls._private_key_pem

    def enable(
        self,
        *,
        app_id: str = "123456",
        client_id: str = "Iv1.test-client-id",
        client_secret: str = "test-client-secret",
        webhook_secret: str = "test-webhook-secret",
        installation_token: str = "ghs_stub_installation_token",
    ) -> None:
        """Make the GitHub App look fully configured for the rest of this test.

        Sets the credential settings (so ``GitHubAppAuth.is_configured()`` is ``True``
        and ``settings.github_oauth_configured`` / ``github_webhooks_configured`` hold),
        clears the ``get_app_auth`` cache so a new instance picks them up, and registers
        the installation-token route every authenticated path needs.

        Args:
            app_id: ``GITHUB_APP_ID``.
            client_id: ``GITHUB_CLIENT_ID``, for the OAuth install URL.
            client_secret: ``GITHUB_CLIENT_SECRET``.
            webhook_secret: ``GITHUB_WEBHOOK_SECRET``; also what :meth:`sign` uses.
            installation_token: The token ``POST /app/installations/{id}/access_tokens``
                hands back.
        """
        self._monkeypatch.setattr(settings, "github_app_id", app_id)
        self._monkeypatch.setattr(settings, "github_app_private_key", self.private_key_pem())
        self._monkeypatch.setattr(settings, "github_app_private_key_path", None)
        self._monkeypatch.setattr(settings, "github_client_id", client_id)
        self._monkeypatch.setattr(settings, "github_client_secret", client_secret)
        self._monkeypatch.setattr(settings, "github_webhook_secret", webhook_secret)
        app_auth_module.get_app_auth.cache_clear()

        expires_at = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.route(
            "POST",
            "/app/installations/42424242/access_tokens",
            status_code=201,
            json={
                "token": installation_token,
                "expires_at": expires_at,
                "permissions": {"contents": "read", "pull_requests": "write"},
                "repository_selection": "all",
            },
        )

    def token_route_for(self, installation_id: int, token: str = "ghs_stub_token") -> None:
        """Register the access-token route for another numeric installation id.

        Args:
            installation_id: GitHub's numeric installation id.
            token: The token to hand back.
        """
        expires_at = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.route(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            status_code=201,
            json={
                "token": token,
                "expires_at": expires_at,
                "permissions": {"contents": "read", "pull_requests": "write"},
                "repository_selection": "all",
            },
        )

    def sign(self, body: bytes) -> str:
        """Return the ``X-Hub-Signature-256`` header value for ``body``.

        Signs with the *current* ``settings.github_webhook_secret``, so call this after
        :meth:`enable`. The bytes must be exactly what the request will send —
        re-serialising the JSON changes them and verification fails, which is the point
        of the header.

        Args:
            body: The raw request body.

        Returns:
            ``"sha256=<hex digest>"``.
        """
        import hashlib
        import hmac

        digest = hmac.new(
            settings.github_webhook_secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        return f"sha256={digest}"

    # ----------------------------------------------------------------- internals --

    def _build_client(
        self,
        token: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float | None = None,
        client: httpx.Client | None = None,
    ) -> GitHubClient:
        """Construct a real ``GitHubClient`` whose transport is this stub."""
        resolved_base = str(base_url or settings.github_api_url).rstrip("/")
        transport_client = client or httpx.Client(
            base_url=resolved_base,
            transport=httpx.MockTransport(self.handle),
        )
        github_client = GitHubClient(
            token,
            base_url=resolved_base,
            timeout=timeout,
            client=transport_client,
        )
        if client is None:
            # We built the httpx client, so close() must shut it down. GitHubClient only
            # sets this when it builds the client itself.
            github_client._owns_client = True
        return github_client

    def _install_transport(self) -> None:
        """Point every ``GitHubClient`` construction site and ``httpx.post`` at the stub."""
        from app.api.v1 import github as github_routes
        from app.services import github as github_package
        from app.services.github import client as client_module

        for module in (github_routes, github_package, client_module, app_auth_module):
            self._monkeypatch.setattr(module, "GitHubClient", self._build_client, raising=False)

        # `GitHubAppAuth._mint_installation_token` calls the module-level `httpx.post`
        # rather than going through GitHubClient, so app_auth's view of httpx is swapped
        # for a shim that keeps every other attribute and routes POSTs here.
        self._monkeypatch.setattr(app_auth_module, "httpx", _HttpxShim(self.handle))


class _HttpxShim:
    """``httpx`` with ``post`` redirected to a handler; every other attribute is real."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self._handler = handler

    def __getattr__(self, name: str) -> Any:
        """Delegate everything except ``post`` to the real ``httpx`` module."""
        return getattr(httpx, name)

    def post(
        self,
        url: str,
        *,
        headers: Any = None,
        json: Any = None,
        content: Any = None,
        timeout: Any = None,
        **_: Any,
    ) -> httpx.Response:
        """Build the request the real ``httpx.post`` would send and answer it locally."""
        request = httpx.Request("POST", url, headers=headers, json=json, content=content)
        return self._handler(request)


@pytest.fixture(autouse=True)
def stub_github(monkeypatch: pytest.MonkeyPatch) -> Iterator[StubGitHub]:
    """Keep every GitHub call in-process, and record it.

    Autouse, so nothing can reach api.github.com. The App starts **unconfigured**, which
    is the graceful-degradation path: GitHub endpoints answer ``503``
    ``github_not_configured`` and the rest of the product keeps working.

    Request the fixture by name to drive it::

        def test_sync(admin_client, stub_github, github_installation):
            stub_github.enable()
            stub_github.route("GET", "/installation/repositories", json={"repositories": []})
            response = admin_client.post(f"/api/v1/github/installations/{...}/sync")

    Returns:
        The :class:`StubGitHub`.
    """
    stub = StubGitHub(monkeypatch)
    yield stub
    app_auth_module.get_app_auth.cache_clear()
