"""The :class:`RiskProfile` model — tunable weights for the risk engine."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.models.organization import Organization
    from app.models.repository import Repository

__all__ = ["RiskProfile"]


class RiskProfile(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """A named set of risk-engine weights and score thresholds.

    ``weights`` mirrors ``app.services.risk.weights.DEFAULT_WEIGHTS`` — keys
    such as ``dependency_impact``, ``complexity``, ``change_size``,
    ``historical_churn``, ``test_coverage`` and ``security`` mapped to floats
    that sum to 1.0.  ``thresholds`` maps :class:`~app.models.enums.RiskLevel`
    values to their inclusive upper bound on the 0-100 score.

    A profile with ``organization_id IS NULL`` and ``is_default`` set is the
    global built-in profile used by repositories that have not opted into a
    custom one.
    """

    __tablename__ = "risk_profiles"
    __repr_fields__ = ("name", "is_default")

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(nullable=False)
    is_default: Mapped[bool] = mapped_column(nullable=False, default=False)
    weights: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    thresholds: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)

    organization: Mapped[Organization | None] = relationship(back_populates="risk_profiles")
    repositories: Mapped[list[Repository]] = relationship(
        back_populates="risk_profile",
        passive_deletes=True,
    )
