"""Operational entry points that are run with ``python -m``, not imported.

Unlike every other sub-package of :mod:`app`, nothing here is part of the request or
worker path: these modules are one-shot commands an operator (or the ``Makefile``) runs
against a live database.

Modules:
    ``seed``  The demo dataset behind ``make seed`` / ``make demo`` — an organization,
              two repositories, one indexed snapshot each, pull requests, findings and a
              conversation, all created idempotently.

Importing this package is deliberately side-effect free; each module owns its own
``main()`` and its own ``if __name__ == "__main__":`` guard.
"""

from __future__ import annotations

__all__: list[str] = []
