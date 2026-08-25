"""Domain services — the layer between the HTTP/Celery entry points and the data.

A *service* owns one externally-visible behaviour end to end. It is handed an open
:class:`~sqlalchemy.orm.Session` (never opens its own), composes the data-access
repositories in ``app.repositories``, and returns domain objects. Nothing here commits:
transaction ownership belongs to :func:`app.core.db.get_db` for HTTP requests and
:func:`app.core.db.session_scope` for Celery workers, which is what lets one request
compose several services into a single atomic unit of work.

Sub-packages (build contract section 8):

``app.services.github``
    The GitHub App integration — installation auth, the REST client, webhook dispatch,
    check runs, review publication and the markdown CodeLens writes into a pull request.
``app.services.analysis``
    The analysis pipeline: clone, diff, index, impact, tests, static analysis, signals.
``app.services.risk``
    The deterministic risk engine and its rule-based findings.
``app.services.ai``
    Pluggable LLM and embedding providers, retrieval, prompting and the finding filter.
``app.services.ml``
    The optional defect-probability model, which degrades to ``None`` when absent.

This module deliberately re-exports nothing. Importing ``app.services`` must stay cheap
and side-effect free: the sub-packages pull in httpx, Qdrant and optional ML wheels, and a
worker that only indexes a repository should not pay for the ones it never calls.
"""

from __future__ import annotations

__all__: list[str] = []
