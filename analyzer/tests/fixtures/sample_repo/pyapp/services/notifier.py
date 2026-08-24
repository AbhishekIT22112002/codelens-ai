"""Fan-out of draft events to subscribed channels.

The other half of the deliberate ``draft_service`` <-> ``notifier`` import cycle; see the
module docstring of :mod:`pyapp.services.draft_service`.
"""

from __future__ import annotations

from pyapp.models.base import Record
from pyapp.services.draft_service import SURCHARGE_TIERS


class Notifier:
    """Records draft notifications so callers can inspect them later."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, float]] = []

    def notify(self, draft_id: str, amount: float) -> None:
        """Record a notification for ``draft_id``."""
        self.sent.append((draft_id, amount))

    def digest(self, record: Record) -> str:
        """Return a digest line describing ``record`` and the configured tiers."""
        tier_count = SURCHARGE_TIERS[0][0]
        return f"{record.id}@{tier_count}"

    def digest_label(self) -> str:
        """Return a stable label used by service diagnostics."""
        return "notifier"
