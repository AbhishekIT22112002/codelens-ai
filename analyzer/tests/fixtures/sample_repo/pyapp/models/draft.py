"""Draft domain models — a two-level class hierarchy over :mod:`pyapp.models.base`."""

from __future__ import annotations

from pyapp.models.base import BaseModel, Record


class Draft(BaseModel):
    """A shipment draft awaiting confirmation."""

    table_name = "drafts"

    def __init__(self, record: Record, weight_kg: float, distance_km: float) -> None:
        super().__init__(record)
        self.weight_kg = weight_kg
        self.distance_km = distance_km

    def base_rate(self) -> float:
        """Return the unadjusted rate for this draft."""
        return self.weight_kg * 1.25 + self.distance_km * 0.4

    def validate(self) -> bool:
        """Reject drafts whose weight is not positive."""
        return super().validate() and self.weight_kg > 0


class PriorityDraft(Draft):
    """A draft that ships on the express lane."""

    table_name = "priority_drafts"

    def base_rate(self) -> float:
        """Apply the express multiplier on top of the standard rate."""
        return super().base_rate() * 1.6


def make_draft(draft_id: str, weight_kg: float, distance_km: float) -> Draft:
    """Build a :class:`Draft` from primitive values."""
    record = Record(draft_id)
    return Draft(record, weight_kg, distance_km)
