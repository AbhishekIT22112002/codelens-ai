"""The aggregate v1 router.

``api_router`` is the single ``APIRouter`` that ``app.main`` mounts -- twice: once at
``settings.api_v1_prefix`` (``/api/v1``, the documented base URL) and once at ``/api``
with ``include_in_schema=False``, which build-contract section 5 requires for
compatibility with the spec's shorter URLs. Mounting the *same* router object twice is
safe: :meth:`fastapi.APIRouter.include_router` copies each route rather than aliasing
it, so the two mounts share no mutable state.

**Why every ``include_router`` call below passes no ``prefix``.** The twelve modules in
``app.api.v1`` each declare their *full*, prefix-relative path in the decorator --
``@router.get("/repositories/{repository_id}/hotspots")``, not
``@router.get("/hotspots")``. That is the shape the four route agents built and the
shape build-contract section 5 lists, so the correct prefix here is the empty one.
Adding ``prefix="/repositories"`` would produce ``/repositories/repositories/...``.
The only thing this module contributes is the OpenAPI **tag**, which becomes the
navigation grouping in ``/docs``.

Include order is the contract's own reading order (auth -> github -> repositories ->
analysis -> ... -> health) so the generated documentation walks the product in the order
an integrator meets it. Order is *not* load-bearing for request matching: no two routes
in the twelve modules can match the same path, because every literal segment
(``repositories``, ``jobs``, ``pull-requests``, ``conversations``, ``impact-analysis``,
``health``) is distinct at its depth and no path parameter sits where another module
puts a literal.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import APIRouter

from app.api.v1 import (
    analysis,
    assistant,
    auth,
    github,
    graph,
    health,
    impact,
    jobs,
    pull_requests,
    repositories,
    search,
    webhooks,
)

__all__ = [
    "OPENAPI_TAGS",
    "TAG_ANALYSIS",
    "TAG_ASSISTANT",
    "TAG_AUTH",
    "TAG_GITHUB",
    "TAG_GRAPH",
    "TAG_HEALTH",
    "TAG_IMPACT",
    "TAG_JOBS",
    "TAG_PULL_REQUESTS",
    "TAG_REPOSITORIES",
    "TAG_SEARCH",
    "TAG_WEBHOOKS",
    "api_router",
]

# --------------------------------------------------------------------------- tags ----
# Declared as constants rather than inline strings so a typo cannot silently create a
# thirteenth, one-route tag in the OpenAPI navigation.

TAG_AUTH: Final[str] = "Auth"
TAG_GITHUB: Final[str] = "GitHub"
TAG_WEBHOOKS: Final[str] = "Webhooks"
TAG_REPOSITORIES: Final[str] = "Repositories"
TAG_ANALYSIS: Final[str] = "Analysis"
TAG_JOBS: Final[str] = "Jobs"
TAG_GRAPH: Final[str] = "Graph"
TAG_SEARCH: Final[str] = "Search"
TAG_IMPACT: Final[str] = "Impact"
TAG_PULL_REQUESTS: Final[str] = "Pull Requests"
TAG_ASSISTANT: Final[str] = "Assistant"
TAG_HEALTH: Final[str] = "Health"

#: Tag metadata handed to ``FastAPI(openapi_tags=...)``. The list order fixes the section
#: order in Swagger UI and ReDoc; the descriptions are what an integrator reads first.
OPENAPI_TAGS: Final[list[dict[str, Any]]] = [
    {
        "name": TAG_AUTH,
        "description": (
            "Registration, login and the current user. Registration creates the "
            "organization and its first `owner`; every other endpoint is scoped to that "
            "organization."
        ),
    },
    {
        "name": TAG_GITHUB,
        "description": (
            "GitHub App installation URL, installation callback, and repository sync. "
            "Returns `503 github_not_configured` when the App credentials are absent -- "
            "a supported mode, not a broken one."
        ),
    },
    {
        "name": TAG_WEBHOOKS,
        "description": (
            "Inbound GitHub deliveries. Unauthenticated but HMAC-verified against "
            "`GITHUB_WEBHOOK_SECRET`, and fails closed when no secret is configured."
        ),
    },
    {
        "name": TAG_REPOSITORIES,
        "description": (
            "Connect, list, inspect and disconnect repositories, plus the health "
            "scorecard and complexity/churn hotspots."
        ),
    },
    {
        "name": TAG_ANALYSIS,
        "description": (
            "Enqueue an index of a repository and read the latest indexed snapshot. "
            "Analysis never happens inside a request: expensive work answers `202` with "
            "a job you then follow."
        ),
    },
    {
        "name": TAG_JOBS,
        "description": (
            "Poll a job, retry a failed one, or follow its progress live over "
            "server-sent events."
        ),
    },
    {
        "name": TAG_GRAPH,
        "description": (
            "Code intelligence: the symbol table, the file tree, indexed file contents, "
            "and dependency/call-graph slices ready to render."
        ),
    },
    {
        "name": TAG_SEARCH,
        "description": (
            "Keyword search over symbols and files, and hybrid semantic search. Both "
            "degrade to lexical results when Qdrant or the embedding provider is absent."
        ),
    },
    {
        "name": TAG_IMPACT,
        "description": (
            "Blast-radius analysis: what breaks if one symbol changes, including the "
            "endpoints and tests reached and any dependency cycles crossed."
        ),
    },
    {
        "name": TAG_PULL_REQUESTS,
        "description": (
            "Pull requests, their risk analysis with a per-factor breakdown, and the "
            "findings the review published."
        ),
    },
    {
        "name": TAG_ASSISTANT,
        "description": (
            "Repository question answering. Answers always carry citations drawn from "
            "the retrieval layer rather than from model output, so they are always real."
        ),
    },
    {
        "name": TAG_HEALTH,
        "description": (
            "Liveness and readiness probes. `GET /health` touches nothing and backs the "
            "container healthcheck; `GET /health/ready` reports every component "
            "separately. Prometheus metrics are served from `/metrics` at the "
            "application root, outside this prefix."
        ),
    },
]


# ------------------------------------------------------------------------- router ----

api_router = APIRouter()

# Identity first: everything below needs a bearer token issued here.
api_router.include_router(auth.router, tags=[TAG_AUTH])

# GitHub App plumbing, then the unauthenticated webhook sink.
api_router.include_router(github.router, tags=[TAG_GITHUB])
api_router.include_router(webhooks.router, tags=[TAG_WEBHOOKS])

# The repository aggregate and the two things hung directly off it.
api_router.include_router(repositories.router, tags=[TAG_REPOSITORIES])
api_router.include_router(analysis.router, tags=[TAG_ANALYSIS])
api_router.include_router(jobs.router, tags=[TAG_JOBS])

# Read models over an indexed snapshot.
api_router.include_router(graph.router, tags=[TAG_GRAPH])
api_router.include_router(search.router, tags=[TAG_SEARCH])
api_router.include_router(impact.router, tags=[TAG_IMPACT])

# The review product itself, and the assistant that explains it.
api_router.include_router(pull_requests.router, tags=[TAG_PULL_REQUESTS])
api_router.include_router(assistant.router, tags=[TAG_ASSISTANT])

# Probes last: they are infrastructure, not product. ``app.main`` mounts this same
# module a second time at the application root (unversioned, hidden from the schema)
# because the container healthcheck and nginx both probe ``/health``, not
# ``/api/v1/health``.
api_router.include_router(health.router, tags=[TAG_HEALTH])
