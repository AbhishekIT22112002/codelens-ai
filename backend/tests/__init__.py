"""CodeLens AI backend test suite.

This package exists so that test modules can import the shared harness by name::

    from tests.factories import make_repository, make_symbol

``pyproject.toml`` sets ``pythonpath = ["."]``, so ``backend/`` is on ``sys.path`` and
``tests`` resolves as a package from any working directory pytest is invoked from.

Layout
------

``conftest.py``
    The one place the harness lives: environment pinning (a dedicated ``codelens_test``
    database, a fixed ``SECRET_KEY``, ``LLM_PROVIDER=mock``), the transactional session,
    the ``TestClient`` fixtures, the tenancy pair, and the offline provider stubs. No
    other module may redefine any of it.
``factories.py``
    Explicit ``make_*`` builders for every model, with unique natural keys per call.
``test_<module>.py``
    One module per route module in ``app/api/v1/``.

Rules every module here follows
-------------------------------

* Tests run against the **real** ``app.main:app``. The only dependency ever overridden
  is ``app.core.db.get_db``, and it is overridden with the test's own transactional
  session — never with a mock router or a fake app.
* **PostgreSQL is required.** The models use ``JSONB`` and ``postgresql.UUID``; SQLite
  cannot host them. The whole run skips with a precise reason when the database is
  unreachable, so a machine with no Docker gets skips rather than errors.
* **No network.** An autouse guard fails any non-loopback socket connect, and the
  GitHub and LLM seams are stubbed by autouse fixtures.
* **Every protected endpoint gets a tenancy test**: a user from organization B must get
  **404** — not 403 — for organization A's resource.
"""

from __future__ import annotations
