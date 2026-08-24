from __future__ import annotations

# Two-commit diffing and symbol-level change classification.
#
# Three layers live here, from mechanical to semantic:
#
#   1. `parse_unified_patch` — a pure function turning a unified patch into the exact set
#      of line numbers that were added (new-file line space) and removed (old-file line
#      space). Robust against `\ No newline at end of file`, binary markers, combined
#      (merge) hunks and mode-change-only entries.
#   2. `diff` — the whole picture for a pair of commits: per-file change type, rename
#      tracking, add/delete counts and precise changed lines. When `merge_base=True` the
#      comparison is made against `merge-base(base, head)`, which is what GitHub shows for
#      a pull request; diffing `base..head` directly would blame the PR for every commit
#      the base branch gained in the meantime.
#   3. `classify_change` / `diff_symbols` — the product's signature-change engine. Given
#      the parsed symbols of both revisions it decides whether a declaration was added,
#      removed, moved, had its body rewritten or had its *contract* changed, and whether
#      that contract change is breaking for callers.
#
# Nothing here executes repository code; all of it is either pure or a `git` read.
import logging
import re
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..models import DiffResult, FileDiff, ParsedFile, ParsedSymbol
from .repo import (
    GitError,
    GitRepo,
    MergeBaseNotFound,
    unquote_git_path,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CHANGE_KINDS",
    "MAX_PATCH_BYTES",
    "ParameterInfo",
    "SymbolChange",
    "changed_line_ranges",
    "classify_change",
    "compute_diff_base",
    "diff",
    "diff_symbols",
    "parse_parameters",
    "parse_patch",
    "parse_unified_patch",
    "symbols_touched",
]

#: Every value :attr:`SymbolChange.change_kind` can take.
CHANGE_KINDS: frozenset[str] = frozenset(
    {"added", "removed", "signature_changed", "body_changed", "moved", "unchanged"}
)

#: Per-file cap on the patch text stored in :attr:`FileDiff.patch` (256 KiB). Line numbers
#: are parsed *before* truncation, so a truncated patch never costs accuracy.
MAX_PATCH_BYTES = 256 * 1024

#: Marker appended to a patch that hit :data:`MAX_PATCH_BYTES`.
_TRUNCATION_MARKER = "\n... patch truncated by CodeLens ...\n"

#: Languages whose parameter syntax uses ``<>`` for generics and ``?`` for optionality.
_TS_LIKE = frozenset({"typescript", "tsx", "javascript", "jsx"})

#: git ``--name-status`` letter -> ``app.models.enums.ChangeType`` value.
_STATUS_TO_CHANGE_TYPE: dict[str, str] = {
    "A": "added",
    "C": "added",  # copy: the new path did not exist before, so it reads as an addition
    "D": "deleted",
    "M": "modified",
    "R": "renamed",
    "T": "modified",  # type change (file <-> symlink)
    "U": "modified",  # unmerged
    "X": "modified",
    "B": "modified",
}

_HUNK_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@"
)

_DIFF_HEADER_PREFIX = "diff --git "

_DECORATOR_RE = re.compile(r"^@[A-Za-z_$][\w$.]*(?:\([^()]*\))?\s*")

#: TypeScript parameter-property modifiers that precede the real parameter name.
_TS_PARAM_MODIFIERS = frozenset(
    {"public", "private", "protected", "readonly", "override", "static", "declare"}
)

#: Python signature markers that separate parameter kinds rather than naming one.
_PARAM_MARKERS = frozenset({"*", "/"})

#: Implicit receivers that callers never pass, so they must not influence a diff.
_RECEIVERS = frozenset({"self", "cls"})

_OPENERS = "([{"
_CLOSERS = ")]}"


# ===========================================================================
# 1. Pure patch parsing
# ===========================================================================


def parse_unified_patch(patch: str) -> tuple[set[int], set[int]]:
    """Extract the changed line numbers from a unified diff.

    Each hunk header ``@@ -a,b +c,d @@`` declares how many lines the hunk consumes on each
    side, and those counts — not the line prefixes — bound the hunk body. Trusting the
    counts is what makes this function safe against content that *looks* like diff
    metadata: a removed line whose text is ``-- x`` renders as ``--- x`` and a removed
    ``@@ foo`` renders as ``-@@ foo``.

    Handled edge cases:

    * ``\\ No newline at end of file`` — ignored, consumes no line on either side.
    * Binary files (``Binary files a/x and b/x differ``, ``GIT binary patch``) — no hunk
      headers, so the result is two empty sets.
    * Mode-change-only and pure-rename entries — likewise empty.
    * Combined merge hunks (``@@@ -1,2 -1,2 +1,3 @@@``) — deliberately skipped; their line
      space is ambiguous across parents.
    * Truncated or malformed patches — parsing resynchronises at the next valid hunk
      header instead of raising.

    Args:
        patch: Unified diff text. May contain the ``diff --git`` / ``index`` / ``---`` /
            ``+++`` preamble, one file or many.

    Returns:
        ``(added_lines, removed_lines)`` where ``added_lines`` are 1-based line numbers in
        the **new** file and ``removed_lines`` are 1-based line numbers in the **old**
        file. The two sets live in different coordinate systems and must never be mixed.
    """
    added: set[int] = set()
    removed: set[int] = set()
    if not patch:
        return added, removed

    lines = patch.split("\n")
    index = 0
    total = len(lines)

    while index < total:
        header = _HUNK_RE.match(lines[index])
        if header is None:
            index += 1
            continue

        old_no = int(header.group("old_start"))
        old_left = int(header.group("old_count") or "1")
        new_no = int(header.group("new_start"))
        new_left = int(header.group("new_count") or "1")
        index += 1

        while index < total and (old_left > 0 or new_left > 0):
            body = lines[index]
            if _HUNK_RE.match(body):
                break  # the declared counts were wrong; resync on this header
            index += 1

            if body.startswith("\\"):
                continue  # "\ No newline at end of file"
            if not body:
                # Some producers emit a bare empty line for an unchanged empty line.
                if old_left > 0:
                    old_no += 1
                    old_left -= 1
                if new_left > 0:
                    new_no += 1
                    new_left -= 1
                continue

            marker = body[0]
            if marker == "+":
                if new_left > 0:
                    added.add(new_no)
                    new_no += 1
                    new_left -= 1
            elif marker == "-":
                if old_left > 0:
                    removed.add(old_no)
                    old_no += 1
                    old_left -= 1
            elif marker == " ":
                if old_left > 0:
                    old_no += 1
                    old_left -= 1
                if new_left > 0:
                    new_no += 1
                    new_left -= 1
            else:
                # Not part of the hunk (next file's header, "Binary files ...", trailer).
                index -= 1
                break

    return added, removed


#: Name used by the build contract (``git/diff.py: parse_patch(patch) -> (added, removed)``).
parse_patch = parse_unified_patch


def changed_line_ranges(file_diff: FileDiff, *, side: str = "new") -> list[tuple[int, int]]:
    """Compress a file's changed lines into contiguous inclusive ranges.

    ``{4, 5, 6, 10, 11, 40}`` becomes ``[(4, 6), (10, 11), (40, 40)]`` — the shape GitHub's
    review API and the frontend's code viewer both want, and far cheaper to intersect
    against symbol spans than a raw set.

    Args:
        file_diff: The per-file diff to read.
        side: ``"new"`` (default) compresses :attr:`FileDiff.added_lines`, which are
            numbered in the **head** revision; ``"old"`` compresses
            :attr:`FileDiff.removed_lines`, numbered in the **base** revision.

    Returns:
        Ascending, non-overlapping ``(start, end)`` pairs.

    Raises:
        ValueError: ``side`` is neither ``"new"`` nor ``"old"``.
    """
    if side == "new":
        numbers = file_diff.added_lines
    elif side == "old":
        numbers = file_diff.removed_lines
    else:
        raise ValueError(f"side must be 'new' or 'old', got {side!r}")
    return _compress_ranges(numbers)


def _compress_ranges(numbers: Iterable[int]) -> list[tuple[int, int]]:
    """Compress an iterable of line numbers into sorted contiguous ranges."""
    ordered = sorted({int(n) for n in numbers if n > 0})
    if not ordered:
        return []
    ranges: list[tuple[int, int]] = []
    start = previous = ordered[0]
    for value in ordered[1:]:
        if value == previous + 1:
            previous = value
            continue
        ranges.append((start, previous))
        start = previous = value
    ranges.append((start, previous))
    return ranges


def symbols_touched(
    file_diff: FileDiff,
    symbols: Sequence[ParsedSymbol],
    *,
    side: str = "new",
) -> list[ParsedSymbol]:
    """Return the symbols whose source span overlaps the diff's changed lines.

    **Line-space subtlety — read this before choosing arguments.** A diff describes two
    different files. ``FileDiff.added_lines`` are numbered in the *head* revision;
    ``FileDiff.removed_lines`` are numbered in the *base* revision. A symbol's
    ``span.start_line``/``span.end_line`` are numbered in whichever revision the file was
    parsed from. Mixing the two silently produces plausible-looking nonsense: a function
    at head lines 40–60 will "match" removals at base lines 40–60 that actually belong to
    a completely different declaration.

    So:

    * To find what a pull request *changed*, parse the **head** blob and call this with
      ``side="new"`` (the default).
    * To find what a pull request *broke* — the declarations that existed before and were
      edited or deleted — parse the **base** blob and call this with ``side="old"``.

    A symbol counts as touched when any changed line ``L`` satisfies
    ``start_line <= L <= end_line``. Decorator lines above a Python ``def`` are inside the
    span produced by the parsers, so ``@deprecated`` being added marks the function.

    Args:
        file_diff: The per-file diff for this file.
        symbols: Symbols parsed from the revision matching ``side``.
        side: ``"new"`` or ``"old"``; see above.

    Returns:
        The touched symbols, in the order they were supplied.

    Raises:
        ValueError: ``side`` is neither ``"new"`` nor ``"old"``.
    """
    ranges = changed_line_ranges(file_diff, side=side)
    if not ranges or not symbols:
        return []

    starts = [start for start, _ in ranges]
    ends = [end for _, end in ranges]
    touched: list[ParsedSymbol] = []
    for symbol in symbols:
        span = symbol.span
        if span is None:
            continue
        low = min(span.start_line, span.end_line)
        high = max(span.start_line, span.end_line)
        # Right-most range whose start is <= high; it is the only candidate that can
        # overlap, because ranges are sorted and disjoint.
        position = bisect_right(starts, high) - 1
        if position >= 0 and ends[position] >= low:
            touched.append(symbol)
    return touched


# ===========================================================================
# 2. Parameter analysis
# ===========================================================================


@dataclass(slots=True, frozen=True)
class ParameterInfo:
    """One parsed entry of :attr:`ParsedSymbol.parameters`.

    The parsers hand us parameters as raw source text (``"limit: int = 10"``,
    ``"**kwargs"``, ``"private readonly repo: Repo"``, ``"{ a, b }: Props"``). This is the
    structured view the change classifier compares.
    """

    name: str
    raw: str
    position: int
    type_annotation: str | None = None
    has_default: bool = False
    is_variadic: bool = False
    is_optional: bool = False
    is_receiver: bool = False
    is_marker: bool = False

    @property
    def is_required(self) -> bool:
        """True when a caller must supply this argument."""
        return not (self.is_optional or self.is_variadic or self.is_marker or self.is_receiver)


def parse_parameters(symbol: ParsedSymbol | None) -> list[ParameterInfo]:
    """Parse a symbol's raw parameter strings into :class:`ParameterInfo` records.

    Returns an empty list for ``None`` and for symbols without parameters (classes,
    variables). Never raises: an unparseable entry degrades to a parameter named after its
    own normalised text.
    """
    if symbol is None or not symbol.parameters:
        return []
    language = (symbol.language or "").lower()
    result: list[ParameterInfo] = []
    for position, raw in enumerate(symbol.parameters):
        try:
            result.append(_parse_parameter(str(raw), position, language))
        except Exception:  # pragma: no cover - defensive: never break a scan on a param
            text = " ".join(str(raw).split())
            result.append(ParameterInfo(name=text, raw=str(raw), position=position))
    return result


def _parse_parameter(raw: str, position: int, language: str) -> ParameterInfo:
    """Parse one raw parameter string."""
    text = " ".join(raw.split())
    if not text:
        return ParameterInfo(name="", raw=raw, position=position)

    track_angle = language in _TS_LIKE
    colon, equals = _scan_separators(text, track_angle=track_angle)

    has_annotation = colon >= 0 and (equals < 0 or colon < equals)
    cut = colon if has_annotation else (equals if equals >= 0 else len(text))
    name_part = text[:cut].strip()

    annotation: str | None = None
    if has_annotation:
        annotation_end = equals if equals > colon else len(text)
        annotation = text[colon + 1 : annotation_end].strip() or None

    has_default = equals >= 0

    # Strip decorators (`@Inject(TOKEN) repo: Repo`) and TS parameter-property modifiers.
    while name_part.startswith("@"):
        match = _DECORATOR_RE.match(name_part)
        if match is None:
            break
        name_part = name_part[match.end() :].lstrip()
    tokens = name_part.split()
    while len(tokens) > 1 and tokens[0].lower() in _TS_PARAM_MODIFIERS:
        tokens.pop(0)
    name_part = " ".join(tokens)

    if name_part in _PARAM_MARKERS:
        return ParameterInfo(
            name=name_part, raw=raw, position=position, is_marker=True, is_optional=True
        )

    is_variadic = False
    core = name_part
    if core.startswith("**"):
        is_variadic, core = True, core[2:]
    elif core.startswith("..."):
        is_variadic, core = True, core[3:]
    elif core.startswith("*"):
        core = core[1:]
        is_variadic = bool(core)

    optional_marker = False
    if core.endswith("?"):
        optional_marker, core = True, core[:-1]

    core = core.strip()
    name = core or text
    is_receiver = position == 0 and name in _RECEIVERS and language == "python"

    return ParameterInfo(
        name=name,
        raw=raw,
        position=position,
        type_annotation=_normalize_type(annotation),
        has_default=has_default,
        is_variadic=is_variadic,
        is_optional=has_default or optional_marker or is_variadic,
        is_receiver=is_receiver,
    )


def _scan_separators(text: str, *, track_angle: bool) -> tuple[int, int]:
    """Locate the first top-level ``:`` and ``=`` in a parameter declaration.

    "Top level" means outside brackets, quotes and (for TypeScript) generic ``<>``. The
    scan skips ``=>``, ``==``, ``<=``, ``>=`` and ``!=`` so an arrow-function type or a
    comparison inside a default value is not mistaken for the default-value separator.

    Returns:
        ``(colon_index, equals_index)``; ``-1`` when the separator is absent.
    """
    colon = -1
    equals = -1
    depth = 0
    angle = 0
    quote: str | None = None
    index = 0
    length = len(text)

    while index < length:
        char = text[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "\"'`":
            quote = char
            index += 1
            continue
        if char in _OPENERS:
            depth += 1
            index += 1
            continue
        if char in _CLOSERS:
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and angle == 0:
            if char == ":" and colon < 0 and not text.startswith("::", index):
                colon = index
                index += 1
                continue
            if char == "=":
                following = text[index + 1] if index + 1 < length else ""
                previous = text[index - 1] if index else ""
                if following in ("=", ">") or previous in "=!<>":
                    index += 2 if following in ("=", ">") else 1
                    continue
                if equals < 0:
                    equals = index
                index += 1
                continue
        if track_angle:
            if char == "<":
                angle += 1
                index += 1
                continue
            if char == ">":
                angle = max(0, angle - 1)
                index += 1
                continue
        index += 1

    return colon, equals


def _normalize_type(raw: str | None) -> str | None:
    """Normalise a type annotation for comparison (whitespace, quotes, ``typing.``)."""
    if raw is None:
        return None
    text = " ".join(str(raw).split())
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    text = re.sub(r"\btyping\.", "", text)
    text = text.rstrip(",")
    return text or None


def _normalize_signature(raw: str | None) -> str | None:
    """Collapse whitespace in a signature so reformatting is not a semantic change."""
    if raw is None:
        return None
    return " ".join(str(raw).split()) or None


def _split_top_level(text: str, separator: str) -> list[str]:
    """Split ``text`` on ``separator`` occurrences outside brackets and quotes."""
    parts: list[str] = []
    buffer: list[str] = []
    depth = 0
    quote: str | None = None
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if quote is not None:
            buffer.append(char)
            if char == "\\" and index + 1 < length:
                buffer.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "\"'`":
            quote = char
            buffer.append(char)
            index += 1
            continue
        if char in _OPENERS or char == "<":
            depth += 1
        elif char in _CLOSERS or char == ">":
            depth = max(0, depth - 1)
        if depth == 0 and char == separator:
            parts.append("".join(buffer).strip())
            buffer = []
            index += 1
            continue
        buffer.append(char)
        index += 1
    parts.append("".join(buffer).strip())
    return [part for part in parts if part]


def _union_members(type_text: str | None) -> frozenset[str]:
    """Return the alternatives of a union type.

    ``"int | None"``, ``"Optional[int]"`` and ``"Union[int, None]"`` all yield
    ``{"int", "None"}``; a non-union type yields a one-element set.
    """
    text = _normalize_type(type_text)
    if not text:
        return frozenset()
    optional = re.fullmatch(r"Optional\[(.+)\]", text)
    if optional:
        return _union_members(optional.group(1)) | {"None"}
    union = re.fullmatch(r"Union\[(.+)\]", text)
    if union:
        members: set[str] = set()
        for part in _split_top_level(union.group(1), ","):
            members |= _union_members(part)
        return frozenset(members)
    if "|" in text:
        members = set()
        for part in _split_top_level(text, "|"):
            members |= _union_members(part)
        if len(members) > 1:
            return frozenset(members)
    return frozenset({text})


def _return_type_is_breaking(old: str | None, new: str | None) -> bool:
    """Decide whether a return-type change breaks callers.

    Callers *consume* a return value, so the safe direction is narrowing: promising
    ``int`` where you used to promise ``int | None`` cannot break code that already
    handled both. Widening is the dangerous direction — every caller now has to handle a
    case that previously could not occur.

    Rules:

    * Either side unannotated: not breaking (adding or dropping an annotation changes no
      runtime contract, and we have no type information to reason with).
    * Identical after normalisation: not breaking.
    * The new type is a subset of the old union (``int | None`` -> ``int``): a pure
      narrowing, not breaking.
    * Anything else: breaking.
    """
    old_text = _normalize_type(old)
    new_text = _normalize_type(new)
    if not old_text or not new_text or old_text == new_text:
        return False
    old_members = _union_members(old_text)
    new_members = _union_members(new_text)
    if new_members and old_members and new_members <= old_members:
        return False
    return True


# ===========================================================================
# 3. Symbol change classification
# ===========================================================================


@dataclass(slots=True)
class SymbolChange:
    """How one declaration differs between two revisions.

    ``change_kind`` is one of :data:`CHANGE_KINDS`. ``added_parameters`` /
    ``removed_parameters`` hold parameter *names* (implicit receivers ``self``/``cls`` and
    the bare ``*`` / ``/`` markers are excluded, because callers never pass them).
    """

    qualified_name: str
    file_path: str
    change_kind: str
    old_signature: str | None = None
    new_signature: str | None = None
    added_parameters: list[str] = field(default_factory=list)
    removed_parameters: list[str] = field(default_factory=list)
    reordered_parameters: bool = False
    return_type_changed: bool = False
    is_breaking: bool = False
    visibility_changed: bool = False

    @property
    def node_id(self) -> str:
        """Graph node id of the changed symbol (``"{file_path}::{qualified_name}"``)."""
        return f"{self.file_path}::{self.qualified_name}"

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable view, suitable for a ``findings.evidence`` entry."""
        return {
            "qualified_name": self.qualified_name,
            "file_path": self.file_path,
            "change_kind": self.change_kind,
            "old_signature": self.old_signature,
            "new_signature": self.new_signature,
            "added_parameters": list(self.added_parameters),
            "removed_parameters": list(self.removed_parameters),
            "reordered_parameters": self.reordered_parameters,
            "return_type_changed": self.return_type_changed,
            "is_breaking": self.is_breaking,
            "visibility_changed": self.visibility_changed,
        }


def classify_change(
    old: ParsedSymbol | None,
    new: ParsedSymbol | None,
    *,
    file_path: str | None = None,
) -> SymbolChange:
    """Classify how a single declaration changed between two revisions.

    This is the deterministic core of CodeLens's breaking-change detection: everything the
    risk engine reports as a signature change, and every "this will break N callers"
    finding, starts here. It is a pure function of two :class:`ParsedSymbol` values, which
    makes it exhaustively unit-testable without a repository.

    **change_kind**, in precedence order:

    ``added``
        Only ``new`` is present.
    ``removed``
        Only ``old`` is present.
    ``signature_changed``
        The caller-visible contract moved: a parameter was added, removed or reordered, a
        parameter's declared type changed, the return type changed, the ``async``-ness
        changed, export visibility changed, or the rendered signature text differs after
        whitespace normalisation.
    ``body_changed``
        Same contract, different :attr:`ParsedSymbol.body_fingerprint`.
    ``moved``
        Same contract and same body, but the declaration lives in a different file or
        under a different parent. Pure line-number shifts (something above it grew) are
        deliberately *not* a move — they are the most common no-op in any diff.
    ``unchanged``
        Nothing observable differs.

    **is_breaking** is set when the change can break an existing caller, and only for
    symbols that are exported in at least one of the two revisions (a rename inside a
    private helper breaks nobody). The conditions, per the build contract:

    * an **exported symbol was removed**;
    * a **required parameter was added** — including a parameter that existed but lost its
      default value, which is the same thing from a caller's point of view;
    * a **parameter was removed or reordered**;
    * the **return type changed** in a way that is not a pure narrowing (see
      :func:`_return_type_is_breaking`);
    * an **exported symbol became private**.

    Deliberately *not* breaking, though still reported as ``signature_changed``: adding an
    optional parameter, adding or dropping a type annotation, changing a parameter's
    declared type, and a sync/async transition. These are recorded so the risk engine and
    the LLM reviewer can weigh them, but they are not asserted as breakage.

    Args:
        old: The declaration as it exists in the base revision, or ``None`` if new.
        new: The declaration as it exists in the head revision, or ``None`` if deleted.
        file_path: Repository-relative path recorded on the result. Defaults to the head
            file path when :func:`diff_symbols` calls this, and to ``""`` otherwise.

    Returns:
        A fully populated :class:`SymbolChange`.

    Raises:
        ValueError: Both ``old`` and ``new`` are ``None``.
    """
    if old is None and new is None:
        raise ValueError("classify_change requires at least one of old/new")

    reference = new if new is not None else old
    if reference is None:  # pragma: no cover - unreachable, satisfies the type narrowing
        raise ValueError("classify_change requires at least one of old/new")
    qualified_name = reference.qualified_name or reference.name
    path = file_path if file_path is not None else ""

    old_signature = _normalize_signature(old.signature) if old is not None else None
    new_signature = _normalize_signature(new.signature) if new is not None else None

    if old is None:
        return SymbolChange(
            qualified_name=qualified_name,
            file_path=path,
            change_kind="added",
            new_signature=new_signature,
            added_parameters=[p.name for p in parse_parameters(new) if _is_comparable(p)],
            is_breaking=False,
        )

    if new is None:
        return SymbolChange(
            qualified_name=qualified_name,
            file_path=path,
            change_kind="removed",
            old_signature=old_signature,
            removed_parameters=[p.name for p in parse_parameters(old) if _is_comparable(p)],
            is_breaking=bool(old.is_exported),
        )

    old_params = [p for p in parse_parameters(old) if _is_comparable(p)]
    new_params = [p for p in parse_parameters(new) if _is_comparable(p)]
    old_by_name = {p.name: p for p in old_params}
    new_by_name = {p.name: p for p in new_params}

    added_parameters = [p.name for p in new_params if p.name not in old_by_name]
    removed_parameters = [p.name for p in old_params if p.name not in new_by_name]

    common_old = [p.name for p in old_params if p.name in new_by_name]
    common_new = [p.name for p in new_params if p.name in old_by_name]
    reordered = common_old != common_new

    newly_required = any(
        p.is_required
        and (p.name not in old_by_name or not old_by_name[p.name].is_required)
        for p in new_params
    )

    return_type_changed = _normalize_type(old.return_type) != _normalize_type(new.return_type)
    return_breaking = _return_type_is_breaking(old.return_type, new.return_type)

    visibility_changed = bool(old.is_exported) != bool(new.is_exported)
    became_private = bool(old.is_exported) and not bool(new.is_exported)

    parameter_types_changed = any(
        old_by_name[name].type_annotation != new_by_name[name].type_annotation
        for name in common_new
    )

    contract_changed = bool(
        added_parameters
        or removed_parameters
        or reordered
        or return_type_changed
        or visibility_changed
        or parameter_types_changed
        or bool(old.is_async) != bool(new.is_async)
        or (
            old_signature is not None
            and new_signature is not None
            and old_signature != new_signature
        )
    )

    exported = bool(old.is_exported) or bool(new.is_exported)
    is_breaking = exported and bool(
        newly_required or removed_parameters or reordered or return_breaking or became_private
    )

    if contract_changed:
        change_kind = "signature_changed"
    elif _body_changed(old, new):
        change_kind = "body_changed"
    elif _relocated(old, new):
        change_kind = "moved"
    else:
        change_kind = "unchanged"

    return SymbolChange(
        qualified_name=qualified_name,
        file_path=path,
        change_kind=change_kind,
        old_signature=old_signature,
        new_signature=new_signature,
        added_parameters=added_parameters,
        removed_parameters=removed_parameters,
        reordered_parameters=reordered,
        return_type_changed=return_type_changed,
        is_breaking=is_breaking,
        visibility_changed=visibility_changed,
    )


def _is_comparable(parameter: ParameterInfo) -> bool:
    """True when a parameter is part of the caller-visible contract."""
    return bool(parameter.name) and not parameter.is_marker and not parameter.is_receiver


def _body_changed(old: ParsedSymbol, new: ParsedSymbol) -> bool:
    """True when both revisions carry a body fingerprint and they differ."""
    return (
        old.body_fingerprint is not None
        and new.body_fingerprint is not None
        and old.body_fingerprint != new.body_fingerprint
    )


def _relocated(old: ParsedSymbol, new: ParsedSymbol) -> bool:
    """True when a declaration changed owner (different parent scope)."""
    return (old.parent_qualified_name or "") != (new.parent_qualified_name or "")


# ===========================================================================
# 4. git diff
# ===========================================================================


def compute_diff_base(
    repo: GitRepo,
    base_sha: str,
    head_sha: str,
    *,
    merge_base: bool = True,
    timeout: int | None = None,
) -> str:
    """Return the revision a pull-request diff should be taken *from*.

    With ``merge_base=True`` (the default) this is ``git merge-base base head`` — the
    commit the branch was cut from — which is exactly what GitHub renders as "Files
    changed". Falls back to ``base_sha`` when the two histories are unrelated or the merge
    base cannot be computed, logging a warning.
    """
    if not merge_base:
        return base_sha
    try:
        resolved = repo.merge_base(base_sha, head_sha, timeout=timeout)
    except (MergeBaseNotFound, GitError) as exc:
        logger.warning(
            "no merge base for %s..%s (%s); diffing against the base commit directly",
            base_sha[:12],
            head_sha[:12],
            exc,
        )
        return base_sha
    if resolved != base_sha:
        logger.debug(
            "using merge base %s instead of base %s", resolved[:12], base_sha[:12]
        )
    return resolved


def diff(
    repo: GitRepo,
    base_sha: str,
    head_sha: str,
    *,
    merge_base: bool = True,
    max_files: int = 3000,
    timeout: int | None = None,
    max_patch_bytes: int = MAX_PATCH_BYTES,
    find_renames: bool = True,
) -> DiffResult:
    """Compute the complete diff between two commits.

    Three git reads are performed, all with rename detection enabled so their entries line
    up: ``--numstat`` for add/delete counts and binary detection, ``--name-status`` for the
    change type and the pre-rename path, and one bulk ``--unified=0`` patch that is split
    per file to recover the exact changed line numbers. ``--unified=0`` is what makes those
    numbers *precise*: with the default three lines of context, unchanged neighbours are
    indistinguishable from real edits when you only look at hunk headers.

    Args:
        repo: Repository containing both commits (they are fetched if missing).
        base_sha: The pull request's base commit.
        head_sha: The pull request's head commit.
        merge_base: Diff against ``merge-base(base, head)`` instead of ``base`` itself.
            Keep this on for pull requests; turn it off to compare two arbitrary commits.
        max_files: Cap on the number of :class:`FileDiff` entries returned. The
            ``additions``/``deletions`` totals still cover *every* changed file.
        timeout: Per-command timeout override.
        max_patch_bytes: Per-file cap on stored patch text; line numbers are parsed first.
        find_renames: Enable git's rename detection.

    Returns:
        A :class:`DiffResult`. **Its** ``base_sha`` **is the effective left-hand side** —
        the merge base when ``merge_base`` is on — because every ``removed_lines`` number
        is expressed in that revision's line space. Use :func:`compute_diff_base` if you
        need the same value before calling this.
    """
    repo.ensure_commits(base_sha, head_sha)
    left = compute_diff_base(repo, base_sha, head_sha, merge_base=merge_base, timeout=timeout)

    rename_flag = ["--find-renames"] if find_renames else ["--no-renames"]
    result = DiffResult(base_sha=left, head_sha=head_sha)

    entries = _numstat_entries(repo, left, head_sha, rename_flag, timeout)
    statuses = _name_status(repo, left, head_sha, rename_flag, timeout)

    result.additions = sum(entry["additions"] for entry in entries)
    result.deletions = sum(entry["deletions"] for entry in entries)

    if len(entries) > max_files:
        logger.warning(
            "diff %s..%s touches %d files; truncating to %d",
            left[:12],
            head_sha[:12],
            len(entries),
            max_files,
        )
        entries = entries[:max_files]

    file_diffs: list[FileDiff] = []
    for entry in entries:
        path = entry["new_path"]
        status, status_old = statuses.get(path, ("M", None))
        change_type = _STATUS_TO_CHANGE_TYPE.get(status[:1].upper(), "modified")
        # `old_path` is meaningful only when the post-image path differs from the
        # pre-image one: renames, and copies (which git reports as a new file).
        old_path = entry["old_path"] or status_old
        if change_type not in ("renamed", "added") or old_path == path:
            old_path = None
        file_diffs.append(
            FileDiff(
                path=path,
                change_type=change_type,
                old_path=old_path,
                additions=entry["additions"],
                deletions=entry["deletions"],
                is_binary=entry["is_binary"],
            )
        )

    patches = _collect_patches(repo, left, head_sha, rename_flag, file_diffs, timeout)
    for file_diff in file_diffs:
        patch = patches.get(file_diff.path, "")
        if not patch:
            continue
        added, removed = parse_unified_patch(patch)
        file_diff.added_lines = added
        file_diff.removed_lines = removed
        if not file_diff.additions and added:
            file_diff.additions = len(added)
        if not file_diff.deletions and removed:
            file_diff.deletions = len(removed)
        file_diff.patch = _truncate_patch(patch, max_patch_bytes)

    result.files = file_diffs
    logger.info(
        "diff %s..%s: %d files, +%d/-%d",
        left[:12],
        head_sha[:12],
        len(result.files),
        result.additions,
        result.deletions,
    )
    return result


def _truncate_patch(patch: str, max_bytes: int) -> str:
    """Trim a patch to ``max_bytes`` (UTF-8) and mark it as truncated."""
    if max_bytes <= 0:
        return ""
    encoded = patch.encode("utf-8", "replace")
    if len(encoded) <= max_bytes:
        return patch
    clipped = encoded[:max_bytes].decode("utf-8", "ignore")
    return clipped + _TRUNCATION_MARKER


def _numstat_entries(
    repo: GitRepo,
    left: str,
    head: str,
    rename_flag: Sequence[str],
    timeout: int | None,
) -> list[dict[str, Any]]:
    """Parse ``git diff --numstat -z`` into ordered per-file records."""
    output = repo._run(  # noqa: SLF001 - GitRepo._run is the module's own command channel
        "diff",
        "--numstat",
        "-z",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        *rename_flag,
        left,
        head,
        "--",
        check=False,
        timeout=timeout,
    )
    if not output.ok:
        logger.warning("numstat diff failed: %s", output.stderr)
        return []

    tokens = output.stdout.decode("utf-8", "replace").split("\0")
    entries: list[dict[str, Any]] = []
    index = 0
    total = len(tokens)
    while index < total:
        token = tokens[index]
        if not token:
            index += 1
            continue
        fields = token.split("\t")
        if len(fields) < 3:
            index += 1
            continue
        added_text, deleted_text = fields[0], fields[1]
        inline_path = "\t".join(fields[2:])
        if inline_path == "":
            # Rename/copy form: `<add>\t<del>\t\0<old>\0<new>\0`
            old_path = _clean_path(tokens[index + 1]) if index + 1 < total else None
            new_path = _clean_path(tokens[index + 2]) if index + 2 < total else None
            index += 3
        else:
            old_path = None
            new_path = _clean_path(inline_path)
            index += 1
        if not new_path:
            continue
        is_binary = added_text == "-" or deleted_text == "-"
        entries.append(
            {
                "additions": _safe_int(added_text),
                "deletions": _safe_int(deleted_text),
                "old_path": old_path,
                "new_path": new_path,
                "is_binary": is_binary,
            }
        )
    return entries


def _name_status(
    repo: GitRepo,
    left: str,
    head: str,
    rename_flag: Sequence[str],
    timeout: int | None,
) -> dict[str, tuple[str, str | None]]:
    """Map each post-image path to its ``(status_letter, pre-rename path)``."""
    output = repo._run(  # noqa: SLF001 - GitRepo._run is the module's own command channel
        "diff",
        "--name-status",
        "-z",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        *rename_flag,
        left,
        head,
        "--",
        check=False,
        timeout=timeout,
    )
    if not output.ok:
        logger.warning("name-status diff failed: %s", output.stderr)
        return {}

    tokens = output.stdout.decode("utf-8", "replace").split("\0")
    statuses: dict[str, tuple[str, str | None]] = {}
    index = 0
    total = len(tokens)
    while index < total:
        status = tokens[index].strip()
        index += 1
        if not status:
            continue
        letter = status[0].upper()
        if letter in ("R", "C"):
            if index + 1 >= total:
                break
            old_path = _clean_path(tokens[index])
            new_path = _clean_path(tokens[index + 1])
            index += 2
            if new_path:
                statuses[new_path] = (status, old_path)
        else:
            if index >= total:
                break
            path = _clean_path(tokens[index])
            index += 1
            if path:
                statuses[path] = (status, None)
    return statuses


def _collect_patches(
    repo: GitRepo,
    left: str,
    head: str,
    rename_flag: Sequence[str],
    file_diffs: Sequence[FileDiff],
    timeout: int | None,
) -> dict[str, str]:
    """Return ``path -> unified=0 patch`` for every entry in ``file_diffs``.

    One bulk ``git diff --unified=0`` is issued and split on ``diff --git`` boundaries;
    each chunk is matched to a file by the paths on its ``---``/``+++`` lines, falling back
    to the emission order (git produces the same diffcore ordering for every output
    format). Any file the bulk pass could not account for — typically because its header
    used an exotic quoting form — is re-fetched with a single-file diff.
    """
    if not file_diffs:
        return {}

    output = repo._run(  # noqa: SLF001 - GitRepo._run is the module's own command channel
        "diff",
        "--unified=0",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        *rename_flag,
        left,
        head,
        "--",
        check=False,
        timeout=timeout,
    )
    patches: dict[str, str] = {}
    known = {fd.path for fd in file_diffs}
    if output.ok:
        chunks = _split_combined_patch(output.stdout.decode("utf-8", "replace"))
        for position, (old_path, new_path, text) in enumerate(chunks):
            key = new_path if new_path in known else None
            if key is None and old_path in known:
                key = old_path
            if key is None and position < len(file_diffs):
                key = file_diffs[position].path
            if key is not None and key in known:
                patches.setdefault(key, text)
    else:
        logger.warning("bulk unified diff failed: %s", output.stderr)

    for file_diff in file_diffs:
        if file_diff.path in patches or file_diff.is_binary:
            continue
        text = _single_file_patch(repo, left, head, rename_flag, file_diff, timeout)
        if text:
            patches[file_diff.path] = text
    return patches


def _single_file_patch(
    repo: GitRepo,
    left: str,
    head: str,
    rename_flag: Sequence[str],
    file_diff: FileDiff,
    timeout: int | None,
) -> str:
    """Fallback: ``git diff --unified=0`` restricted to one file (both sides of a rename)."""
    paths = [file_diff.path]
    if file_diff.old_path and file_diff.old_path != file_diff.path:
        paths.append(file_diff.old_path)
    output = repo._run(  # noqa: SLF001 - GitRepo._run is the module's own command channel
        "diff",
        "--unified=0",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        *rename_flag,
        left,
        head,
        "--",
        *paths,
        check=False,
        timeout=timeout,
    )
    if not output.ok:
        logger.debug("per-file diff failed for %s: %s", file_diff.path, output.stderr)
        return ""
    return output.stdout.decode("utf-8", "replace")


def _split_combined_patch(patch: str) -> list[tuple[str | None, str | None, str]]:
    """Split a multi-file patch into ``(old_path, new_path, text)`` chunks."""
    if not patch:
        return []
    chunks: list[tuple[str | None, str | None, str]] = []
    current: list[str] = []
    for line in patch.split("\n"):
        if line.startswith(_DIFF_HEADER_PREFIX) and current:
            chunks.append(_finish_chunk(current))
            current = [line]
        else:
            current.append(line)
    if current and any(part.strip() for part in current):
        chunks.append(_finish_chunk(current))
    return chunks


def _finish_chunk(lines: list[str]) -> tuple[str | None, str | None, str]:
    """Extract the pre/post paths from one file's patch chunk."""
    old_path: str | None = None
    new_path: str | None = None
    for line in lines:
        if line.startswith("@@"):
            break
        if line.startswith("--- "):
            old_path = _strip_diff_side(line[4:])
        elif line.startswith("+++ "):
            new_path = _strip_diff_side(line[4:])
        elif line.startswith("rename from "):
            old_path = _clean_path(line[len("rename from ") :])
        elif line.startswith("rename to "):
            new_path = _clean_path(line[len("rename to ") :])
    return old_path, new_path, "\n".join(lines)


def _strip_diff_side(text: str) -> str | None:
    """Turn a ``---``/``+++`` header value into a repository-relative path."""
    value = unquote_git_path(text.strip())
    if not value or value == "/dev/null":
        return None
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return _clean_path(value)


def _clean_path(text: str) -> str:
    """Unquote and normalise a path emitted by git."""
    value = unquote_git_path(text.strip())
    value = value.replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _safe_int(text: str) -> int:
    """Parse a numstat count, mapping the binary marker ``-`` to 0."""
    try:
        return int(text)
    except (TypeError, ValueError):
        return 0


# ===========================================================================
# 5. Symbol-level diffing
# ===========================================================================


def diff_symbols(
    old_files: dict[str, ParsedFile],
    new_files: dict[str, ParsedFile],
    diff_result: DiffResult,
    *,
    include_unchanged: bool = False,
    detect_moves: bool = True,
) -> list[SymbolChange]:
    """Classify every declaration touched by a diff.

    Files are looked up by their *own* revision's path: a renamed file is read from
    ``old_files[file_diff.old_path]`` and ``new_files[file_diff.path]``, so a rename plus
    an edit is reported as edits rather than as a wholesale delete-and-add.

    Symbols are paired by ``qualified_name``. When a name is declared more than once in a
    file (TypeScript overloads, conditionally defined functions) the declarations are
    paired in source order and any surplus becomes an addition or a removal.

    With ``detect_moves`` on, a symbol that disappears from one file and reappears in
    another *with an identical body fingerprint* is collapsed into a single ``moved``
    entry instead of a ``removed`` + ``added`` pair. This is what keeps a file split from
    producing a page of false "breaking change: X was removed" findings.

    Args:
        old_files: Base-revision parses, keyed by repository-relative path.
        new_files: Head-revision parses, keyed by repository-relative path.
        diff_result: The diff whose files should be inspected.
        include_unchanged: Keep ``unchanged`` entries in the result (off by default).
        detect_moves: Collapse cross-file removed/added pairs into ``moved``.

    Returns:
        One :class:`SymbolChange` per affected declaration. Files that are binary, were not
        parsed, or have no symbols contribute nothing.
    """
    records: list[_ChangeRecord] = []

    for file_diff in diff_result.files:
        if file_diff.is_binary:
            continue
        change_type = file_diff.change_type
        old_key = file_diff.old_path or file_diff.path
        new_key = file_diff.path

        old_parsed = None if change_type == "added" else old_files.get(old_key)
        new_parsed = None if change_type == "deleted" else new_files.get(new_key)
        if old_parsed is None and new_parsed is None:
            continue

        target_path = new_key if new_parsed is not None else old_key
        old_index = _index_symbols(old_parsed)
        new_index = _index_symbols(new_parsed)

        for name in _ordered_names(old_index, new_index):
            olds = old_index.get(name, [])
            news = new_index.get(name, [])
            for position in range(max(len(olds), len(news))):
                old_symbol = olds[position] if position < len(olds) else None
                new_symbol = news[position] if position < len(news) else None
                change = classify_change(old_symbol, new_symbol, file_path=target_path)
                records.append(
                    _ChangeRecord(
                        change=change,
                        old_symbol=old_symbol,
                        new_symbol=new_symbol,
                        old_path=old_key,
                        new_path=new_key,
                    )
                )

    if detect_moves:
        _collapse_moves(records)

    changes = [record.change for record in records if record.change is not None]
    if not include_unchanged:
        changes = [change for change in changes if change.change_kind != "unchanged"]
    return changes


@dataclass(slots=True)
class _ChangeRecord:
    """Internal pairing of a :class:`SymbolChange` with the symbols it came from."""

    change: SymbolChange | None
    old_symbol: ParsedSymbol | None
    new_symbol: ParsedSymbol | None
    old_path: str
    new_path: str


def _index_symbols(parsed: ParsedFile | None) -> dict[str, list[ParsedSymbol]]:
    """Group a file's symbols by qualified name, preserving source order."""
    index: dict[str, list[ParsedSymbol]] = {}
    if parsed is None:
        return index
    for symbol in parsed.symbols:
        key = symbol.qualified_name or symbol.name
        if not key:
            continue
        index.setdefault(key, []).append(symbol)
    return index


def _ordered_names(
    old_index: dict[str, list[ParsedSymbol]],
    new_index: dict[str, list[ParsedSymbol]],
) -> list[str]:
    """Union of both indexes' keys, new-revision order first (stable and deterministic)."""
    names = list(new_index)
    names.extend(name for name in old_index if name not in new_index)
    return names


def _collapse_moves(records: list[_ChangeRecord]) -> None:
    """Merge cross-file ``removed``/``added`` pairs of the same body into ``moved``.

    Matching requires an identical non-empty ``body_fingerprint`` *and* an identical
    qualified name, so two unrelated one-line wrappers cannot be paired by accident. The
    removal record is dropped and the addition is rewritten in place.
    """
    removed_by_key: dict[tuple[str, str], list[int]] = {}
    for position, record in enumerate(records):
        change = record.change
        if change is None or change.change_kind != "removed":
            continue
        symbol = record.old_symbol
        if symbol is None or not symbol.body_fingerprint:
            continue
        key = (change.qualified_name, symbol.body_fingerprint)
        removed_by_key.setdefault(key, []).append(position)

    if not removed_by_key:
        return

    for record in records:
        change = record.change
        if change is None or change.change_kind != "added":
            continue
        symbol = record.new_symbol
        if symbol is None or not symbol.body_fingerprint:
            continue
        key = (change.qualified_name, symbol.body_fingerprint)
        candidates = removed_by_key.get(key)
        if not candidates:
            continue
        source_position = candidates.pop(0)
        source = records[source_position]
        if source.old_path == record.new_path:
            candidates.insert(0, source_position)
            continue
        merged = classify_change(source.old_symbol, symbol, file_path=record.new_path)
        if merged.change_kind in ("unchanged", "body_changed"):
            merged.change_kind = "moved"
        merged.is_breaking = merged.is_breaking and merged.change_kind == "signature_changed"
        record.change = merged
        records[source_position].change = None
        logger.debug(
            "collapsed move of %s: %s -> %s",
            merged.qualified_name,
            source.old_path,
            record.new_path,
        )
