"""Draft pricing service.

Half of the deliberate import cycle: this module imports :mod:`pyapp.services.notifier`
and that module imports ``SURCHARGE_TIERS`` back from here. The fixture repository is
parsed, never executed, so the cycle is harmless — it is the golden input for the
analyzer's cycle-detection tests.
"""

from __future__ import annotations

from pyapp.models.draft import Draft, PriorityDraft, make_draft
from pyapp.services.notifier import Notifier

SURCHARGE_TIERS = ((100.0, 1.0), (500.0, 1.15), (2000.0, 1.3))

DEFAULT_CURRENCY = "USD"


class DraftService:
    """Prices drafts and fans the result out to the notifier."""

    def __init__(self, notifier: Notifier | None = None) -> None:
        self.notifier = notifier if notifier is not None else Notifier()

    def calculate_draft(
        self,
        draft: Draft,
        currency: str = DEFAULT_CURRENCY,
        express: bool = False,
    ) -> float:
        """Return the final price of ``draft``.

        The branch structure here is deliberately non-trivial: the metrics tests assert a
        cyclomatic complexity for this method that is strictly higher than that of the
        flat helpers around it.
        """
        if not draft.validate():
            raise ValueError("invalid draft")

        rate = draft.base_rate()
        for threshold, multiplier in SURCHARGE_TIERS:
            if rate > threshold:
                rate = rate * multiplier

        if express:
            if isinstance(draft, PriorityDraft):
                rate = rate * 1.1
            else:
                rate = rate * 1.6

        while rate > 100000.0:
            rate = rate / 2.0

        if currency != DEFAULT_CURRENCY:
            rate = self.convert(rate, currency)
        return rate

    def convert(self, amount: float, currency: str) -> float:
        """Convert ``amount`` from the default currency into ``currency``."""
        rates = {"EUR": 0.92, "GBP": 0.79, "INR": 83.2}
        return amount * rates.get(currency, 1.0)

    def quote(self, draft_id: str, weight_kg: float, distance_km: float) -> float:
        """Create a draft, price it, and notify watchers."""
        draft = make_draft(draft_id, weight_kg, distance_km)
        price = self.calculate_draft(draft)
        self.notifier.notify(draft_id, price)
        return price


def describe_service(service: DraftService) -> str:
    """Return a short description of ``service`` for diagnostics."""
    return service.notifier.digest_label()
