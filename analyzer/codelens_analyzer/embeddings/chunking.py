from __future__ import annotations

# Symbol-aware chunking for semantic code search.
#
# The analyzer produces the chunks; it does not embed or store them. Vector storage
# (Qdrant) and the embedding providers live in the backend, so this module stays
# dependency-free: it turns `ParsedFile` + source text into `CodeChunk` records and
# nothing else.
#
# Why chunk on symbols instead of a fixed sliding window
# ------------------------------------------------------
# A fixed window cuts functions in half, so half the retrieved neighbours are body
# fragments with no signature and no name. Chunking on declaration boundaries means every
# vector corresponds to a thing a developer would name in a question ("what does
# calculate_draft do?"), and the chunk that comes back can be cited with a real
# `file:line` reference in a PR comment.
#
# Why every chunk carries a synthetic context header
# --------------------------------------------------
# Embedding a bare function body loses the information a reader gets for free from the
# file tree: the language, where the file sits, and which class the method hangs off.
# Two `handle()` methods in different services embed almost identically without it. A
# short preamble —
#
#     # python | pyapp/services/draft_service.py | class DraftService | method calculate_draft
#     # Return the final price of ``draft``.
#
# — puts those discriminators (and the docstring's first line, which is usually a
# one-sentence summary of intent written in the same register as a user's question)
# directly into the embedded text. It costs ~20 tokens per chunk and materially improves
# retrieval precision on queries phrased in natural language rather than in code.
import hashlib
import logging
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..models import ParsedFile, ParsedSymbol

logger = logging.getLogger(__name__)

__all__ = [
    "CHARS_PER_TOKEN",
    "CONTAINER_SYMBOL_TYPES",
    "DEFAULT_MAX_CHARS",
    "DEFAULT_SYMBOL_TYPES",
    "CodeChunk",
    "chunk_file",
    "chunk_id",
    "chunk_symbols",
    "estimate_tokens",
]

#: Average characters per BPE token for source code. Real tokenizers land between 3.2
#: (dense TypeScript) and 4.6 (comment-heavy Python); 4 is the conventional midpoint and
#: keeps the estimate within ~20% without importing a tokenizer into the analyzer.
CHARS_PER_TOKEN = 4

#: Default ceiling on the characters of source text in one chunk (~600 tokens), chosen to
#: sit well inside the 512-token window of the small sentence-transformer models the
#: backend defaults to while still holding a typical whole function.
DEFAULT_MAX_CHARS = 2400

#: Declaration kinds that get their own chunk. Values are ``SymbolType`` strings.
DEFAULT_SYMBOL_TYPES: frozenset[str] = frozenset(
    {"function", "method", "class", "interface", "enum", "type_alias"}
)

#: Declaration kinds that own nested declarations. A container is chunked down to the
#: line before its first child so its methods are not embedded twice.
CONTAINER_SYMBOL_TYPES: frozenset[str] = frozenset({"class", "interface", "enum"})

#: Hard floor for `max_chars`; below this a chunk cannot hold a context header plus a
#: single meaningful line.
_MIN_MAX_CHARS = 200

#: Longest docstring summary kept in a context header.
_MAX_HEADER_DOC_CHARS = 160

#: Maximum windows emitted for one symbol-less file, so a stray 5 MB CSV that slipped
#: past discovery cannot flood the vector store.
_MAX_FILE_WINDOWS = 64


@dataclass(slots=True)
class CodeChunk:
    """One embeddable unit of source code.

    A chunk is either a single declaration (``kind="symbol"``) or a window over a file
    that declares nothing the parsers recognised (``kind="file_window"`` — configs,
    barrel modules, plain data files).

    Attributes:
        id: Stable point id (see :func:`chunk_id`); safe to use directly as a Qdrant id.
        file_path: Repository-relative POSIX path of the declaring file.
        qualified_name: Dotted/slashed symbol name, or ``""`` for a file window.
        symbol_type: ``SymbolType`` value (``"function"``, ``"class"``, ...), or
            ``"module"`` for a file window.
        language: Analyzer language value, e.g. ``"typescript"``.
        start_line: 1-based inclusive first line of :attr:`text` in the file.
        end_line: 1-based inclusive last line of :attr:`text` in the file.
        text: The raw source slice, without the context header.
        token_estimate: Approximate token cost of :attr:`embedding_text`.
        kind: ``"symbol"`` or ``"file_window"``.
        context_header: Synthetic preamble prepended at embedding time (may be ``""``).
        metadata: JSON-serialisable extras stored alongside the vector.
    """

    id: str
    file_path: str
    qualified_name: str
    symbol_type: str
    language: str
    start_line: int
    end_line: int
    text: str
    token_estimate: int
    kind: str = "symbol"
    context_header: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def embedding_text(self) -> str:
        """The exact string that should be embedded: context header + source text."""
        if not self.context_header:
            return self.text
        return f"{self.context_header}\n{self.text}"

    @property
    def line_count(self) -> int:
        """Number of source lines covered by this chunk (always at least 1)."""
        return max(1, self.end_line - self.start_line + 1)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable payload for the vector store."""
        return {
            "id": self.id,
            "file_path": self.file_path,
            "qualified_name": self.qualified_name,
            "symbol_type": self.symbol_type,
            "language": self.language,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "text": self.text,
            "token_estimate": self.token_estimate,
            "kind": self.kind,
            "context_header": self.context_header,
            "metadata": dict(self.metadata),
        }


# ---------------------------------------------------------------------------
# Identity and cost helpers
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Estimate the token cost of ``text`` without loading a tokenizer.

    Uses the standard ``len(text) / 4`` heuristic (see :data:`CHARS_PER_TOKEN`): source
    code averages roughly four characters per BPE token. The analyzer must stay free of
    heavyweight tokenizer dependencies, and the number is only ever used for batching and
    budget guards, where a ~20% error is harmless.

    Args:
        text: The text that would be embedded.

    Returns:
        A non-negative token estimate; ``0`` only for empty input, otherwise at least 1.
    """
    if not text:
        return 0
    return max(1, -(-len(text) // CHARS_PER_TOKEN))


def chunk_id(file_path: str, qualified_name: str, start_line: int) -> str:
    """Return a stable, collision-resistant id for one chunk.

    The id is derived from ``"{file_path}::{qualified_name}@{start_line}"``, so re-indexing
    an unchanged symbol produces the same point id and upserts in place instead of
    duplicating the vector.

    Qdrant accepts only an unsigned integer or a UUID string as a point id, so the SHA-1
    digest is truncated to its first 128 bits and formatted as a UUID. SHA-1 is used for
    its speed and compact digest; this is an identity key, never a security boundary.

    Args:
        file_path: Repository-relative POSIX path.
        qualified_name: Symbol's qualified name (``""`` for a file window).
        start_line: 1-based first line of the chunk, which disambiguates the parts of a
            symbol that had to be split.

    Returns:
        A canonical UUID string, e.g. ``"5f2b...-....-....-....-............"``.
    """
    key = f"{file_path}::{qualified_name}@{start_line}"
    digest = hashlib.sha1(key.encode("utf-8", "replace"), usedforsecurity=False).hexdigest()
    return str(uuid.UUID(hex=digest[:32]))


# ---------------------------------------------------------------------------
# Context headers
# ---------------------------------------------------------------------------


def _docstring_summary(docstring: str | None) -> str:
    """Return the first non-empty line of ``docstring``, trimmed for a header."""
    if not docstring:
        return ""
    for raw_line in docstring.strip().splitlines():
        line = raw_line.strip().strip("*").strip()
        if line:
            if len(line) > _MAX_HEADER_DOC_CHARS:
                return line[: _MAX_HEADER_DOC_CHARS - 1].rstrip() + "…"
            return line
    return ""


def _parent_segment(symbol: ParsedSymbol, by_qualified_name: dict[str, ParsedSymbol]) -> str:
    """Render the ``"class Foo"`` segment of a header, or ``""`` when top-level."""
    parent_name = symbol.parent_qualified_name
    if not parent_name:
        return ""
    parent = by_qualified_name.get(parent_name)
    if parent is None:
        return parent_name
    return f"{parent.symbol_type} {parent.name}"


def _symbol_header(
    parsed: ParsedFile,
    symbol: ParsedSymbol,
    by_qualified_name: dict[str, ParsedSymbol],
) -> str:
    """Build the synthetic preamble embedded ahead of a symbol's source.

    Example::

        # python | pyapp/services/draft_service.py | class DraftService | method calculate_draft
        # Return the final price of ``draft``.
    """
    segments = [parsed.language or "unknown", parsed.path]
    parent = _parent_segment(symbol, by_qualified_name)
    if parent:
        segments.append(parent)
    segments.append(f"{symbol.symbol_type} {symbol.name}")
    header = "# " + " | ".join(segments)
    summary = _docstring_summary(symbol.docstring)
    if summary:
        header = f"{header}\n# {summary}"
    return header


def _window_header(parsed: ParsedFile, start_line: int, end_line: int) -> str:
    """Build the preamble for a whole-file window chunk."""
    language = parsed.language or "unknown"
    return f"# {language} | {parsed.path} | file lines {start_line}-{end_line}"


# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------


def _segment_text(lines: Sequence[str]) -> str:
    """Join ``lines`` into chunk text, dropping trailing blank lines."""
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[:end])


def _split_lines(
    lines: Sequence[str],
    first_line: int,
    max_chars: int,
    overlap_lines: int,
) -> list[tuple[int, list[str]]]:
    """Split ``lines`` into ``(start_line, lines)`` segments of at most ``max_chars``.

    Cuts land on the last blank line that fits, so a split function keeps whole logical
    paragraphs together; when a segment contains no blank line at all the cut is made at
    the character budget instead. ``overlap_lines`` re-emits that many trailing lines at
    the head of the next segment, which stops a statement that straddles a boundary from
    disappearing from both vectors.

    Args:
        lines: Source lines of the region being chunked (no trailing newlines).
        first_line: 1-based file line number of ``lines[0]``.
        max_chars: Character budget per segment.
        overlap_lines: Lines of context repeated between adjacent segments.

    Returns:
        A non-empty list of ``(start_line, segment_lines)`` tuples in source order.
    """
    total = len(lines)
    if total == 0:
        return []

    budget = max(_MIN_MAX_CHARS, max_chars)
    overlap = max(0, overlap_lines)
    segments: list[tuple[int, list[str]]] = []
    index = 0

    while index < total:
        end = index
        size = 0
        last_blank = -1
        while end < total:
            line_size = len(lines[end]) + 1
            if end > index and size + line_size > budget:
                break
            size += line_size
            if not lines[end].strip():
                last_blank = end
            end += 1

        # Prefer a blank-line boundary, but never one that would empty the segment.
        if end < total and last_blank > index:
            end = last_blank + 1

        segments.append((first_line + index, list(lines[index:end])))
        if end >= total:
            break
        # `end > index` always holds, so this strictly advances and cannot spin.
        index = max(index + 1, end - overlap)

    return segments


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def _symbol_region(
    symbol: ParsedSymbol,
    children_start: int | None,
    line_count: int,
) -> tuple[int, int]:
    """Return the 1-based inclusive ``(start, end)`` lines to slice for ``symbol``.

    A container (class/interface/enum) that declares nested symbols is cut just before its
    first child: its docstring, decorators and attribute block make a good standalone
    chunk, while its methods already get chunks of their own. Embedding the whole class
    body as well would duplicate every method vector and dilute retrieval.
    """
    start = max(1, symbol.span.start_line)
    end = min(line_count, max(start, symbol.span.end_line))
    if (
        children_start is not None
        and symbol.symbol_type in CONTAINER_SYMBOL_TYPES
        and children_start > start
    ):
        end = min(end, children_start - 1)
    return start, end


def _build_chunk(
    parsed: ParsedFile,
    *,
    qualified_name: str,
    symbol_type: str,
    start_line: int,
    lines: Sequence[str],
    header: str,
    kind: str,
    metadata: dict[str, Any],
) -> CodeChunk | None:
    """Assemble a :class:`CodeChunk`, or ``None`` when the slice carries no content."""
    text = _segment_text(lines)
    if not text.strip():
        return None
    end_line = start_line + max(0, len(text.splitlines()) - 1)
    embedded = f"{header}\n{text}" if header else text
    return CodeChunk(
        id=chunk_id(parsed.path, qualified_name, start_line),
        file_path=parsed.path,
        qualified_name=qualified_name,
        symbol_type=symbol_type,
        language=parsed.language,
        start_line=start_line,
        end_line=end_line,
        text=text,
        token_estimate=estimate_tokens(embedded),
        kind=kind,
        context_header=header,
        metadata=metadata,
    )


def _file_window_chunks(
    parsed: ParsedFile,
    lines: Sequence[str],
    *,
    max_chars: int,
    overlap_lines: int,
    include_context_header: bool,
) -> list[CodeChunk]:
    """Chunk a file that declares nothing the parsers recognised."""
    segments = _split_lines(lines, 1, max_chars, overlap_lines)
    if len(segments) > _MAX_FILE_WINDOWS:
        logger.debug(
            "truncating %s to %d file windows (%d produced)",
            parsed.path,
            _MAX_FILE_WINDOWS,
            len(segments),
        )
        segments = segments[:_MAX_FILE_WINDOWS]

    chunks: list[CodeChunk] = []
    total = len(segments)
    for index, (start_line, segment_lines) in enumerate(segments):
        provisional_end = start_line + max(0, len(segment_lines) - 1)
        header = ""
        if include_context_header:
            header = _window_header(parsed, start_line, provisional_end)
        chunk = _build_chunk(
            parsed,
            qualified_name="",
            symbol_type="module",
            start_line=start_line,
            lines=segment_lines,
            header=header,
            kind="file_window",
            metadata={
                "is_test": parsed.is_test,
                "part": index,
                "part_count": total,
                "file_loc": parsed.loc,
            },
        )
        if chunk is not None:
            chunks.append(chunk)
    return chunks


def chunk_file(
    parsed: ParsedFile,
    source: str | None,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_lines: int = 0,
    include_context_header: bool = True,
    symbol_types: frozenset[str] = DEFAULT_SYMBOL_TYPES,
) -> list[CodeChunk]:
    """Chunk a single parsed file.

    Args:
        parsed: The file's parse result.
        source: The file's decoded text. ``None`` (unreadable / no longer on disk) yields
            an empty list rather than an error.
        max_chars: Character budget for one chunk; oversized symbols are split on blank
            lines. Clamped up to :data:`_MIN_MAX_CHARS`.
        overlap_lines: Lines repeated between adjacent parts of a split symbol.
        include_context_header: Emit the synthetic preamble (see the module docstring).
        symbol_types: Declaration kinds that earn their own chunk.

    Returns:
        Chunks in source order. A file with no chunkable declarations produces
        ``file_window`` chunks instead, so configuration and barrel modules stay
        searchable.
    """
    if source is None:
        logger.debug("no source available for %s; skipping chunking", parsed.path)
        return []

    lines = source.splitlines()
    if not lines:
        return []

    by_qualified_name = {symbol.qualified_name: symbol for symbol in parsed.symbols}
    first_child_line: dict[str, int] = {}
    for symbol in parsed.symbols:
        parent = symbol.parent_qualified_name
        if not parent:
            continue
        start = symbol.span.start_line
        current = first_child_line.get(parent)
        if current is None or start < current:
            first_child_line[parent] = start

    selected = [symbol for symbol in parsed.symbols if symbol.symbol_type in symbol_types]
    selected.sort(key=lambda symbol: (symbol.span.start_line, symbol.qualified_name))

    chunks: list[CodeChunk] = []
    for symbol in selected:
        start, end = _symbol_region(
            symbol, first_child_line.get(symbol.qualified_name), len(lines)
        )
        if end < start:
            continue
        region = lines[start - 1 : end]
        header = _symbol_header(parsed, symbol, by_qualified_name) if include_context_header else ""
        segments = _split_lines(region, start, max_chars, overlap_lines)
        for index, (segment_start, segment_lines) in enumerate(segments):
            chunk = _build_chunk(
                parsed,
                qualified_name=symbol.qualified_name,
                symbol_type=symbol.symbol_type,
                start_line=segment_start,
                lines=segment_lines,
                header=header,
                kind="symbol",
                metadata={
                    "name": symbol.name,
                    "parent": symbol.parent_qualified_name,
                    "signature": symbol.signature,
                    "is_test": bool(symbol.is_test or parsed.is_test),
                    "is_async": symbol.is_async,
                    "is_exported": symbol.is_exported,
                    "decorators": list(symbol.decorators),
                    "part": index,
                    "part_count": len(segments),
                    "symbol_start_line": symbol.span.start_line,
                    "symbol_end_line": symbol.span.end_line,
                },
            )
            if chunk is not None:
                chunks.append(chunk)

    if chunks:
        return chunks

    return _file_window_chunks(
        parsed,
        lines,
        max_chars=max_chars,
        overlap_lines=overlap_lines,
        include_context_header=include_context_header,
    )


def chunk_symbols(
    parsed_files: Iterable[ParsedFile],
    source_lookup: Callable[[str], str | None],
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_lines: int = 0,
    include_context_header: bool = True,
) -> list[CodeChunk]:
    """Turn a repository's parse results into embeddable chunks.

    One chunk per function, method, class, interface, enum or type alias; a symbol whose
    source exceeds ``max_chars`` is split on blank-line boundaries into several parts that
    share a qualified name but have distinct ids. Files that declare nothing chunkable
    (JSON configs, ``__init__.py`` barrels, small modules) contribute ``file_window``
    chunks so they remain retrievable.

    Args:
        parsed_files: Parse results to chunk, in any order.
        source_lookup: Maps a repository-relative POSIX path to that file's decoded text,
            returning ``None`` when it cannot be read. Injected rather than reading from
            disk so callers can serve content out of git, a cache or a test fixture.
        max_chars: Character budget for one chunk (~``max_chars / 4`` tokens).
        overlap_lines: Lines repeated between adjacent parts of a split symbol; ``0``
            keeps the corpus free of duplicate text, a small value (2-3) helps when
            symbols are routinely larger than the budget.
        include_context_header: Emit the synthetic preamble on every chunk. Leave it on
            unless the caller builds its own header — see the module docstring for why it
            matters to retrieval quality.

    Returns:
        Every chunk, grouped by file in the order ``parsed_files`` was iterated and by
        start line within a file. A file whose source cannot be read is skipped with a
        debug log; a failure on one file never aborts the rest.
    """
    chunks: list[CodeChunk] = []
    for parsed in parsed_files:
        try:
            source = source_lookup(parsed.path)
        except Exception:
            logger.warning("source lookup failed for %s; skipping", parsed.path, exc_info=True)
            continue
        try:
            chunks.extend(
                chunk_file(
                    parsed,
                    source,
                    max_chars=max_chars,
                    overlap_lines=overlap_lines,
                    include_context_header=include_context_header,
                )
            )
        except Exception:
            logger.warning("chunking failed for %s; skipping", parsed.path, exc_info=True)
    return chunks
