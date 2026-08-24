from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import Language
from app.schemas.symbol import SymbolRead

__all__ = ["FileContent", "FileRead", "FileTreeNode"]


class FileRead(BaseModel):
    """A source file belonging to one indexed repository version."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_version_id: UUID
    path: str
    language: Language = Language.UNKNOWN
    content_hash: str
    size_bytes: int = 0
    loc: int = 0
    is_test: bool = False
    is_generated: bool = False
    is_vendored: bool = False
    created_at: datetime


class FileTreeNode(BaseModel):
    """One node of the repository file tree.

    Directories carry ``children``; files carry ``language``, ``size_bytes`` and ``loc``.
    """

    model_config = ConfigDict(from_attributes=True)

    name: str
    path: str
    type: Literal["file", "dir"]
    language: Language | None = None
    size_bytes: int | None = None
    loc: int | None = None
    children: list[FileTreeNode] = Field(default_factory=list)


FileTreeNode.model_rebuild()


class FileContent(BaseModel):
    """Body of ``GET /repositories/{id}/files/content``.

    ``truncated`` is ``True`` when the file exceeded ``settings.max_file_size_kb`` and only
    a prefix of its content is returned.
    """

    model_config = ConfigDict(from_attributes=True)

    path: str
    language: Language = Language.UNKNOWN
    content: str
    sha: str
    loc: int = 0
    symbols: list[SymbolRead] = Field(default_factory=list)
    truncated: bool = False
