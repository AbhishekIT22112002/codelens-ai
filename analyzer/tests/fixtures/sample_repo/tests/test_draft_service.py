"""Unit tests for the draft pricing service.

Part of the fixture repository: the analyzer parses this file to prove it can link a test
symbol back to the production symbol it exercises. It is excluded from CodeLens' own
pytest run by ``collect_ignore_glob`` in ``analyzer/tests/conftest.py``.
"""

from __future__ import annotations

import pytest

from pyapp.models.base import Record
from pyapp.models.draft import Draft, PriorityDraft
from pyapp.services.draft_service import DraftService


@pytest.fixture()
def service() -> DraftService:
    """Return a service wired to the default notifier."""
    return DraftService()


def test_calculate_draft(service: DraftService) -> None:
    """A heavy draft crosses the first surcharge tier."""
    draft = Draft(Record("d-1"), 120.0, 40.0)
    price = service.calculate_draft(draft)
    assert price > 0.0


def test_calculate_draft_rejects_invalid(service: DraftService) -> None:
    """A zero-weight draft is rejected outright."""
    draft = Draft(Record("d-2"), 0.0, 10.0)
    with pytest.raises(ValueError):
        service.calculate_draft(draft)


def test_base_rate() -> None:
    """The express multiplier is applied on top of the standard rate."""
    draft = PriorityDraft(Record("d-3"), 10.0, 10.0)
    assert draft.base_rate() > 0.0
