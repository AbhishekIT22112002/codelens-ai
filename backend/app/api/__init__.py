"""The CodeLens HTTP layer.

Layout:
    ``app.api.deps``    request-scoped dependencies -- authentication, tenancy and
                        id-to-entity resolution.  Every route module builds on these.
    ``app.api.router``  ``api_router``, the aggregate ``APIRouter`` that ``app.main``
                        mounts at ``settings.api_v1_prefix``.
    ``app.api.v1``      one module per resource group (auth, github, repositories, ...).

Nothing is imported here on purpose.  ``app.api.router`` imports every route module,
each route module imports ``app.api.deps``, and keeping this package's ``__init__``
free of imports means ``import app.api.deps`` never drags the whole router graph --
and never risks a cycle -- just to resolve a dependency.
"""

from __future__ import annotations

__all__: list[str] = []
