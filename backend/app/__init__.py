"""CodeLens AI backend application package.

CodeLens is a GitHub App that indexes a repository's code structure (symbols +
dependency graph) and analyses Pull Requests for breaking changes, dependency risk,
missing tests and security issues.

Sub-packages:
    ``app.core``          cross-cutting infrastructure (config, logging, db, security)
    ``app.models``        SQLAlchemy 2.0 ORM models
    ``app.schemas``       Pydantic v2 request/response schemas
    ``app.api``           FastAPI routers
    ``app.repositories``  data-access layer
    ``app.services``      domain services (github, analysis, risk, ai, ml)
    ``app.workers``       Celery tasks
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.0.0"
