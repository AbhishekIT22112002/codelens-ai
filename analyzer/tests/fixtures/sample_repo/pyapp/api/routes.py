"""FastAPI router exposing the draft service over HTTP."""

from __future__ import annotations

from fastapi import APIRouter

from pyapp.services.draft_service import DraftService

router = APIRouter(prefix="/drafts", tags=["drafts"])

service = DraftService()


class QuoteRequest:
    """Payload accepted by the quote endpoint."""

    def __init__(self, draft_id: str, weight_kg: float, distance_km: float) -> None:
        self.draft_id = draft_id
        self.weight_kg = weight_kg
        self.distance_km = distance_km


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness probe for the drafts router."""
    return {"status": "ok"}


@router.post("/quote")
def create_quote(payload: QuoteRequest) -> dict[str, float]:
    """Price a draft and return the resulting quote."""
    price = service.quote(payload.draft_id, payload.weight_kg, payload.distance_km)
    return {"price": price}


@router.delete("/{draft_id}")
def delete_draft(draft_id: str) -> dict[str, str]:
    """Forget a stored draft."""
    return {"deleted": draft_id}
