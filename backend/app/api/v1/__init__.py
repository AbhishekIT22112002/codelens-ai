"""Version 1 route modules.

One module per resource group, each exposing a module-level ``router: APIRouter``
that ``app.api.router`` includes with its own prefix and OpenAPI tag:

    ``auth``           registration, login, logout, current user
    ``github``         App install URL, OAuth callback, installations, repo sync
    ``webhooks``       ``POST /webhooks/github`` -- unauthenticated, HMAC-verified
    ``repositories``   connect / list / inspect / delete repositories, health, hotspots
    ``pull_requests``  pull requests, their risk analysis and findings
    ``analysis``       enqueue indexing and PR analysis runs
    ``jobs``           job status, SSE progress stream, retry
    ``graph``          symbols, files, dependency and call graphs
    ``search``         keyword and semantic search
    ``impact``         impact / blast-radius analysis
    ``assistant``      repository Q&A conversations
    ``health``         liveness and readiness probes

This package deliberately imports nothing: the modules are pulled in by
``app.api.router``, which is the single place that decides mount order and prefixes.
"""

from __future__ import annotations

__all__: list[str] = []
