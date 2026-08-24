"""Base persistence primitives shared by every domain model."""

from __future__ import annotations


class Record:
    """Identity fields that every persisted row carries."""

    def __init__(self, id: str, created_at: str = "") -> None:
        self.id = id
        self.created_at = created_at

    def to_dict(self) -> dict[str, str]:
        """Return a plain-dict representation of the record."""
        return {"id": self.id, "created_at": self.created_at}


class BaseModel:
    """Root of the model hierarchy."""

    table_name = "base"

    def __init__(self, record: Record) -> None:
        self.record = record

    def validate(self) -> bool:
        """Return True when the model satisfies its invariants."""
        return self.record.id != ""

    def summary(self) -> str:
        """Return a one-line human summary of the model."""
        return f"{self.table_name}:{self.record.id}"
