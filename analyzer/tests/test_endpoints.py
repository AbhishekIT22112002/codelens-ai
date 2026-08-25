"""Tests for :mod:`codelens_analyzer.extractors.endpoints`.

The invariant protected here is the exact ``(method, path)`` set a file exposes. Endpoint
detection is what turns "this function changed" into "this PR can break
``POST /api/drafts/quote``", so a silently dropped route or a prefix that stops being
composed would quietly disable the risk engine's ``apis_affected`` signal rather than fail
anything. Every set below is asserted exhaustively against the golden fixture repository.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from codelens_analyzer.extractors.endpoints import (
    ANY_METHOD,
    FRAMEWORK_EXPRESS,
    FRAMEWORK_FASTAPI,
    FRAMEWORK_FLASK,
    WEBSOCKET_METHOD,
    detect_endpoints,
    endpoint_key,
    join_paths,
    normalize_path,
)
from codelens_analyzer.languages import detect_language
from codelens_analyzer.models import ParsedEndpoint, ParsedFile, RepositoryAnalysis
from codelens_analyzer.parsers import get_parser

PY_ROUTES = "pyapp/api/routes.py"
TS_ROUTES = "webapp/src/server/routes.ts"

pytestmark = pytest.mark.usefixtures("require_tree_sitter")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse(source: bytes, path: str) -> ParsedFile:
    """Parse raw bytes through the parser registry."""
    parser = get_parser(detect_language(path))
    assert parser is not None, f"no parser registered for {path}"
    return parser.parse(source, path)


def _detect(source: str, path: str) -> list[ParsedEndpoint]:
    """Parse an in-memory source string and detect its endpoints."""
    return detect_endpoints(_parse(source.encode("utf-8"), path), source)


def _detect_fixture(
    read_bytes: Callable[[str], bytes], path: str
) -> tuple[ParsedFile, list[ParsedEndpoint]]:
    """Parse a fixture-repository file and detect its endpoints with the source supplied."""
    raw = read_bytes(path)
    parsed = _parse(raw, path)
    return parsed, detect_endpoints(parsed, raw)


def _routes(endpoints: list[ParsedEndpoint]) -> set[tuple[str, str]]:
    """The ``(method, path)`` pairs of a detection result."""
    return {(endpoint.method, endpoint.path) for endpoint in endpoints}


def _by_key(endpoints: list[ParsedEndpoint]) -> dict[str, ParsedEndpoint]:
    """Endpoints keyed by their canonical ``"METHOD /path"`` identity."""
    return {endpoint_key(e.method, e.path): e for e in endpoints}


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("users/", "/users"),
        ("/users", "/users"),
        ("//users//", "/users"),
        ("", "/"),
        ("/", "/"),
        ("/items?page=1", "/items"),
        ("/items#anchor", "/items"),
    ],
)
def test_normalize_path_canonicalises_route_paths(raw: str, expected: str) -> None:
    """One leading slash, no trailing slash, no query string or fragment."""
    assert normalize_path(raw) == expected


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        (("/api/v1", "users/{id}"), "/api/v1/users/{id}"),
        (("", "/x"), "/x"),
        (("/api", ""), "/api"),
        (("", ""), "/"),
    ],
)
def test_join_paths_composes_prefix_and_route(parts: tuple[str, ...], expected: str) -> None:
    """A missing prefix is harmless; segments never collide into a double slash."""
    assert join_paths(*parts) == expected


def test_endpoint_key_uppercases_and_defaults_the_method() -> None:
    """The canonical identity is ``"METHOD /path"``, with ANY for a missing verb."""
    assert endpoint_key("get", "users/") == "GET /users"
    assert endpoint_key("", "/x") == f"{ANY_METHOD} /x"


# ---------------------------------------------------------------------------
# FastAPI (pyapp/api/routes.py)
# ---------------------------------------------------------------------------


def test_fastapi_routes_match_the_fixture_exactly(read_bytes: Callable[[str], bytes]) -> None:
    """`pyapp/api/routes.py` exposes exactly three routes under the router prefix."""
    _parsed, endpoints = _detect_fixture(read_bytes, PY_ROUTES)
    assert _routes(endpoints) == {
        ("GET", "/drafts/health"),
        ("POST", "/drafts/quote"),
        ("DELETE", "/drafts/{draft_id}"),
    }
    assert {endpoint.framework for endpoint in endpoints} == {FRAMEWORK_FASTAPI}


def test_fastapi_handlers_and_lines_are_attributed(read_bytes: Callable[[str], bytes]) -> None:
    """Each route points at the decorated function and at its declaration line."""
    _parsed, endpoints = _detect_fixture(read_bytes, PY_ROUTES)
    handlers = {
        key: (endpoint.handler_qualified_name, endpoint.line)
        for key, endpoint in _by_key(endpoints).items()
    }
    assert handlers == {
        "GET /drafts/health": ("health", 24),
        "POST /drafts/quote": ("create_quote", 30),
        "DELETE /drafts/{draft_id}": ("delete_draft", 37),
    }


def test_fastapi_path_parameter_is_kept_in_the_path(read_bytes: Callable[[str], bytes]) -> None:
    """`@router.delete("/{draft_id}")` keeps its ``{draft_id}`` template segment."""
    _parsed, endpoints = _detect_fixture(read_bytes, PY_ROUTES)
    delete = _by_key(endpoints)["DELETE /drafts/{draft_id}"]
    assert delete.path == "/drafts/{draft_id}"
    assert "{draft_id}" in delete.path


def test_api_router_prefix_requires_the_source_text(read_bytes: Callable[[str], bytes]) -> None:
    """`APIRouter(prefix=...)` lives in the text, not on the AST metadata.

    Decorators alone still yield the routes — they are simply un-prefixed — so an indexer
    that forgets to pass the bytes degrades to relative paths rather than to nothing.
    """
    parsed = _parse(read_bytes(PY_ROUTES), PY_ROUTES)
    assert _routes(detect_endpoints(parsed)) == {
        ("GET", "/health"),
        ("POST", "/quote"),
        ("DELETE", "/{draft_id}"),
    }


def test_fastapi_prefix_is_composed_for_a_synthetic_router() -> None:
    """A multi-segment `APIRouter` prefix is joined onto every route it decorates."""
    endpoints = _detect(
        "from fastapi import APIRouter\n"
        "\n"
        'admin = APIRouter(prefix="/api/v1/admin")\n'
        "\n"
        "\n"
        '@admin.get("/users/{user_id}")\n'
        "def read_user(user_id: str) -> dict:\n"
        "    return {}\n"
        "\n"
        "\n"
        '@admin.websocket("/ws")\n'
        "def socket() -> None:\n"
        "    return None\n",
        "svc/admin.py",
    )
    assert _routes(endpoints) == {
        ("GET", "/api/v1/admin/users/{user_id}"),
        (WEBSOCKET_METHOD, "/api/v1/admin/ws"),
    }
    assert {endpoint.framework for endpoint in endpoints} == {FRAMEWORK_FASTAPI}


def test_non_route_decorator_is_ignored() -> None:
    """`@lru_cache` sits on a function in a FastAPI module and yields no endpoint."""
    endpoints = _detect(
        "from functools import lru_cache\n"
        "\n"
        "from fastapi import FastAPI\n"
        "\n"
        "app = FastAPI()\n"
        "\n"
        "\n"
        "@lru_cache(maxsize=8)\n"
        "def cached() -> int:\n"
        "    return 1\n"
        "\n"
        "\n"
        '@app.get("/ready")\n'
        "def ready() -> dict:\n"
        "    return {}\n",
        "svc/main.py",
    )
    assert _routes(endpoints) == {("GET", "/ready")}
    assert _by_key(endpoints)["GET /ready"].handler_qualified_name == "ready"


# ---------------------------------------------------------------------------
# Flask
# ---------------------------------------------------------------------------


def test_flask_route_yields_one_endpoint_per_declared_method() -> None:
    """`methods=["GET", "POST"]` becomes two endpoints sharing one handler."""
    endpoints = _detect(
        "from flask import Flask\n"
        "\n"
        "app = Flask(__name__)\n"
        "\n"
        "\n"
        '@app.route("/items", methods=["GET", "POST"])\n'
        "def items():\n"
        '    return ""\n'
        "\n"
        "\n"
        '@app.route("/ping")\n'
        "def ping():\n"
        '    return ""\n'
        "\n"
        "\n"
        "@app.errorhandler(404)\n"
        "def not_found(err):\n"
        '    return ""\n',
        "svc/web.py",
    )
    assert _routes(endpoints) == {("GET", "/items"), ("POST", "/items"), ("GET", "/ping")}
    assert {endpoint.framework for endpoint in endpoints} == {FRAMEWORK_FLASK}
    # `@app.route` without `methods` defaults to GET, and errorhandler is not a route.
    assert "not_found" not in {endpoint.handler_qualified_name for endpoint in endpoints}


def test_flask_blueprint_url_prefix_is_composed() -> None:
    """`Blueprint(url_prefix="/admin")` prefixes the routes registered on it."""
    endpoints = _detect(
        "from flask import Blueprint\n"
        "\n"
        'bp = Blueprint("admin", __name__, url_prefix="/admin")\n'
        "\n"
        "\n"
        '@bp.route("/users", methods=["DELETE"])\n'
        "def drop_users():\n"
        '    return ""\n',
        "svc/admin.py",
    )
    assert _routes(endpoints) == {("DELETE", "/admin/users")}


# ---------------------------------------------------------------------------
# Express (webapp/src/server/routes.ts)
# ---------------------------------------------------------------------------


def test_express_routes_match_the_fixture_exactly(read_bytes: Callable[[str], bytes]) -> None:
    """`routes.ts` exposes three router routes plus the `app.use` mount."""
    _parsed, endpoints = _detect_fixture(read_bytes, TS_ROUTES)
    assert _routes(endpoints) == {
        (ANY_METHOD, "/api"),
        ("GET", "/api/drafts"),
        ("POST", "/api/drafts/quote"),
        ("DELETE", "/api/drafts/:id"),
    }
    assert {endpoint.framework for endpoint in endpoints} == {FRAMEWORK_EXPRESS}


def test_express_use_mounts_the_router_under_its_prefix(
    read_bytes: Callable[[str], bytes],
) -> None:
    """`app.use("/api", router)` becomes an ANY route and prefixes the router's routes."""
    _parsed, endpoints = _detect_fixture(read_bytes, TS_ROUTES)
    mount = _by_key(endpoints)[f"{ANY_METHOD} /api"]
    assert mount.handler_qualified_name == "router"
    assert mount.line == 27
    assert all(endpoint.path.startswith("/api") for endpoint in endpoints)


def test_express_param_syntax_is_preserved(read_bytes: Callable[[str], bytes]) -> None:
    """Express keeps its own ``:id`` parameter syntax; it is not rewritten to ``{id}``."""
    _parsed, endpoints = _detect_fixture(read_bytes, TS_ROUTES)
    delete = _by_key(endpoints)["DELETE /api/drafts/:id"]
    assert delete.path == "/api/drafts/:id"
    assert delete.line == 21


def test_express_routes_require_the_source_text(read_bytes: Callable[[str], bytes]) -> None:
    """`ParsedCall` records the callee but not its arguments, so the bytes are mandatory."""
    parsed = _parse(read_bytes(TS_ROUTES), TS_ROUTES)
    assert detect_endpoints(parsed) == []


def test_inline_express_handlers_are_not_attributed_to_a_file_symbol(
    read_bytes: Callable[[str], bytes],
) -> None:
    """An anonymous arrow callback must not be mis-attributed to a declared symbol.

    All three fixture routes pass inline arrows, so no route may claim a handler that
    resolves inside the file — a wrong CALLS target is worse than an unresolved one.
    """
    parsed, endpoints = _detect_fixture(read_bytes, TS_ROUTES)
    declared = {symbol.qualified_name for symbol in parsed.symbols}
    router_routes = [e for e in endpoints if e.method != ANY_METHOD]
    assert len(router_routes) == 3
    for endpoint in router_routes:
        assert endpoint.handler_qualified_name not in declared


def test_express_named_handler_is_attributed() -> None:
    """A route registered with a named function records that function as the handler."""
    endpoints = _detect(
        'const express = require("express");\n'
        "\n"
        "const app = express();\n"
        "\n"
        "function listUsers(req, res) {\n"
        "  res.json([]);\n"
        "}\n"
        "\n"
        'app.get("/users", listUsers);\n'
        'app.put("/users/:id", listUsers);\n'
        'app.patch("/users/:id", listUsers);\n'
        'app.all("/health", listUsers);\n',
        "server/app.js",
    )
    assert _routes(endpoints) == {
        ("GET", "/users"),
        ("PUT", "/users/:id"),
        ("PATCH", "/users/:id"),
        (ANY_METHOD, "/health"),
    }
    assert {endpoint.handler_qualified_name for endpoint in endpoints} == {"listUsers"}


# ---------------------------------------------------------------------------
# Files without routes, and idempotency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "pyapp/services/draft_service.py",
        "pyapp/models/draft.py",
        "webapp/src/services/apiClient.ts",
        "webapp/src/components/DraftCard.tsx",
        "tests/test_draft_service.py",
    ],
)
def test_file_without_routes_yields_no_endpoints(
    read_bytes: Callable[[str], bytes], path: str
) -> None:
    """Ordinary modules expose nothing, with or without the source text."""
    parsed, endpoints = _detect_fixture(read_bytes, path)
    assert endpoints == []
    assert detect_endpoints(parsed) == []


def test_detection_is_idempotent(read_bytes: Callable[[str], bytes]) -> None:
    """Endpoints already attached to a ParsedFile are re-normalised, never duplicated."""
    raw = read_bytes(PY_ROUTES)
    parsed = _parse(raw, PY_ROUTES)
    first = detect_endpoints(parsed, raw)
    parsed.endpoints = list(first)
    second = detect_endpoints(parsed, raw)
    assert [(e.method, e.path, e.handler_qualified_name, e.framework, e.line) for e in second] == [
        (e.method, e.path, e.handler_qualified_name, e.framework, e.line) for e in first
    ]


def test_results_are_sorted_by_path_then_method(read_bytes: Callable[[str], bytes]) -> None:
    """A stable order keeps stored endpoint lists diffable between two commits."""
    _parsed, endpoints = _detect_fixture(read_bytes, TS_ROUTES)
    keys = [(endpoint.path, endpoint.method) for endpoint in endpoints]
    assert keys == sorted(keys)


# ---------------------------------------------------------------------------
# End to end through the facade
# ---------------------------------------------------------------------------


def test_endpoints_surface_on_the_repository_analysis(analysis: RepositoryAnalysis) -> None:
    """Both fixture frameworks reach `RepositoryAnalysis.endpoints`, prefixes included."""
    found = {
        (endpoint.framework, endpoint.method, endpoint.path) for endpoint in analysis.endpoints
    }
    assert found == {
        (FRAMEWORK_FASTAPI, "GET", "/drafts/health"),
        (FRAMEWORK_FASTAPI, "POST", "/drafts/quote"),
        (FRAMEWORK_FASTAPI, "DELETE", "/drafts/{draft_id}"),
        (FRAMEWORK_EXPRESS, ANY_METHOD, "/api"),
        (FRAMEWORK_EXPRESS, "GET", "/api/drafts"),
        (FRAMEWORK_EXPRESS, "POST", "/api/drafts/quote"),
        (FRAMEWORK_EXPRESS, "DELETE", "/api/drafts/:id"),
    }
    assert len(analysis.endpoints) == 7


def test_analysis_endpoint_handlers_resolve_to_python_symbols(
    analysis: RepositoryAnalysis,
) -> None:
    """The FastAPI handlers name real symbols declared in `pyapp/api/routes.py`."""
    routes_file = next(parsed for parsed in analysis.files if parsed.path == PY_ROUTES)
    declared = {symbol.qualified_name for symbol in routes_file.symbols}
    fastapi_handlers = {
        endpoint.handler_qualified_name
        for endpoint in analysis.endpoints
        if endpoint.framework == FRAMEWORK_FASTAPI
    }
    assert fastapi_handlers == {"health", "create_quote", "delete_draft"}
    assert fastapi_handlers <= declared
