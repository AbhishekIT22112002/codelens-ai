from __future__ import annotations

# Cross-language symbol post-processing for the CodeLens analyzer.
#
# Everything here operates on an already produced `ParsedFile` / `ParsedSymbol` — never on
# tree-sitter nodes — so the module is importable without tree-sitter and is shared by the
# indexer, the diff analyser, the risk engine and the graph builder.
#
# Two fingerprints anchor the product's change detection and both are defined here, so that
# every parser and every service computes them identically:
#
#   * `body_fingerprint(source, language)` — comment- and string-insensitive hash of an
#     implementation. Reformatting a function or rewording a log message does not change
#     it; changing control flow does. This is what makes "which symbols really changed in
#     this PR" deterministic.
#   * `signature_fingerprint(symbol)` — hash of the callable's public shape (name, ordered
#     parameter names, arity, return type). A change here is a candidate breaking change.
#
# Nothing in this module raises on malformed input: a symbol with a broken signature or a
# file with undecodable bytes degrades to an empty/best-effort value, because one bad file
# must never abort a repository scan.
import logging
import re
from collections.abc import Iterable, Sequence

from ..languages import is_generated_path, is_test_path, normalize_path
from ..models import ParsedFile, ParsedSymbol, content_hash, node_id

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_SIGNATURE_CHARS",
    "body_fingerprint",
    "is_public_name",
    "language_family",
    "module_path_for",
    "normalize_signature",
    "normalize_symbols",
    "parameter_name",
    "public_api_symbols",
    "qualified_name",
    "signature_fingerprint",
    "strip_comments_and_strings",
    "symbol_lookup_key",
]

#: Hard cap on the length of a normalised signature (matches what the UI can render and
#: keeps the ``symbols.signature`` column small).
MAX_SIGNATURE_CHARS = 300

#: Python source extensions, longest first so ``.pyi`` never matches as ``.py`` + ``i``.
_PYTHON_EXTENSIONS: tuple[str, ...] = (".pyi", ".pyw", ".py")

#: JavaScript/TypeScript source extensions, longest first (``.d.ts`` before ``.ts``).
_JS_EXTENSIONS: tuple[str, ...] = (
    ".d.ts",
    ".d.mts",
    ".d.cts",
    ".tsx",
    ".mts",
    ".cts",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".js",
)

_PYTHON_LANGUAGES: frozenset[str] = frozenset({"python"})
_JS_LANGUAGES: frozenset[str] = frozenset({"javascript", "typescript", "tsx", "jsx"})

_WHITESPACE_RE = re.compile(r"\s+")

#: Characters stripped from the end of a signature (``def f():`` / ``function f() {``).
#: ``>`` is deliberately absent so ``Promise<void>`` survives intact.
_SIGNATURE_TAIL_CHARS = ":;{,"

#: Multi-character suffixes stripped from the end of a signature (arrow-function tails).
_SIGNATURE_TAIL_TOKENS: tuple[str, ...] = ("=>",)

#: TypeScript / Java-style parameter modifiers that are not part of the parameter name.
_PARAM_MODIFIERS: frozenset[str] = frozenset(
    {"readonly", "public", "private", "protected", "static", "override", "declare", "const"}
)

#: A leading parameter decorator such as NestJS ``@Body()`` or ``@Param('id')``.
_PARAM_DECORATOR_RE = re.compile(r"^@[A-Za-z_$][\w$]*\s*(\([^()]*\))?\s*")

#: Valid Python string prefixes (lowercased); anything else before a quote is an identifier.
_PY_STRING_PREFIXES: frozenset[str] = frozenset(
    {"", "r", "b", "u", "f", "rb", "br", "fr", "rf", "bf", "fb"}
)

#: Keywords after which a ``/`` starts a regular-expression literal rather than a division.
_REGEX_KEYWORDS: frozenset[str] = frozenset(
    {
        "return",
        "typeof",
        "instanceof",
        "in",
        "of",
        "new",
        "delete",
        "void",
        "throw",
        "case",
        "do",
        "else",
        "yield",
        "await",
    }
)

#: Characters after which a ``/`` starts a regular-expression literal.
_REGEX_CHARS: frozenset[str] = frozenset("(,=:[!&|?{};+-*%~^<>\n")

#: Guard against pathological template-literal nesting in minified sources.
_MAX_SCANNER_FRAMES = 64


# ---------------------------------------------------------------------------
# Naming helpers
# ---------------------------------------------------------------------------


def language_family(language: str) -> str:
    """Classify an analyzer language value into a syntax family.

    Args:
        language: A ``Language`` value such as ``"python"``, ``"tsx"`` or ``"json"``.

    Returns:
        ``"python"``, ``"js"`` (JavaScript/TypeScript/JSX/TSX) or ``"other"``.
    """
    key = (language or "").strip().lower()
    if key in _PYTHON_LANGUAGES:
        return "python"
    if key in _JS_LANGUAGES:
        return "js"
    return "other"


def qualified_name(parts: Sequence[str]) -> str:
    """Join name components into a dotted qualified name.

    Empty, whitespace-only and ``None`` components are dropped, and components that are
    themselves dotted are flattened, so
    ``qualified_name(["services.draft", "", "DraftService", "calculate"])`` returns
    ``"services.draft.DraftService.calculate"``.

    Args:
        parts: Ordered name components, outermost first.

    Returns:
        The dotted qualified name (``""`` when every component was empty).
    """
    cleaned: list[str] = []
    for part in parts or ():
        if part is None:
            continue
        text = str(part).strip().strip(".")
        if not text:
            continue
        cleaned.extend(segment for segment in text.split(".") if segment)
    return ".".join(cleaned)


def module_path_for(file_path: str) -> str:
    """Return the import-time module identity of a repository file.

    Python files become dotted module paths with ``__init__`` collapsed onto their package
    (``app/services/draft.py`` -> ``app.services.draft``, ``app/__init__.py`` -> ``app``).
    JavaScript/TypeScript files become extension-less POSIX paths
    (``src/user/service.ts`` -> ``src/user/service``), which is the form module specifiers
    resolve to.

    Args:
        file_path: Repository-relative path (POSIX or Windows separators).

    Returns:
        The module path, or ``""`` for an empty input.
    """
    path = normalize_path(file_path)
    if not path:
        return ""

    lowered = path.lower()
    for extension in _PYTHON_EXTENSIONS:
        if lowered.endswith(extension):
            stem = path[: len(path) - len(extension)]
            segments = [part for part in stem.split("/") if part not in ("", ".")]
            if segments and segments[-1] == "__init__":
                segments.pop()
            return ".".join(segments)

    for extension in _JS_EXTENSIONS:
        if lowered.endswith(extension):
            return path[: len(path) - len(extension)]

    head, dot, tail = path.rpartition(".")
    if dot and "/" not in tail:
        return head
    return path


def normalize_signature(text: str) -> str:
    """Collapse a raw declaration into a single-line signature.

    Whitespace runs (including newlines from multi-line parameter lists) become single
    spaces, trailing syntax noise (``:``, ``{``, ``;``, ``,``, ``=>``) is removed and the
    result is capped at :data:`MAX_SIGNATURE_CHARS` characters with an ellipsis.

    Args:
        text: Raw signature text captured by a parser.

    Returns:
        The normalised signature, or ``""`` when ``text`` is empty.
    """
    if not text:
        return ""
    collapsed = _WHITESPACE_RE.sub(" ", str(text)).strip()
    trimming = True
    while trimming and collapsed:
        trimming = False
        if collapsed[-1] in _SIGNATURE_TAIL_CHARS:
            collapsed = collapsed[:-1].rstrip()
            trimming = True
            continue
        for token in _SIGNATURE_TAIL_TOKENS:
            if collapsed.endswith(token):
                collapsed = collapsed[: -len(token)].rstrip()
                trimming = True
                break
    if len(collapsed) > MAX_SIGNATURE_CHARS:
        collapsed = collapsed[: MAX_SIGNATURE_CHARS - 3].rstrip() + "..."
    return collapsed


def is_public_name(name: str, language: str = "") -> bool:
    """True when ``name`` is part of a module's public surface.

    A leading underscore (Python and JS convention) or a leading ``#`` (JavaScript private
    class member) marks a name private; dunder names such as ``__init__`` stay public
    because their signature is part of a class's contract.

    Args:
        name: The bare symbol name.
        language: Optional analyzer language value (accepted for symmetry; the convention
            is identical across the supported languages).

    Returns:
        True when the name is public.
    """
    text = (name or "").strip()
    if not text:
        return False
    if text.startswith("#"):
        return False
    if text.startswith("__") and text.endswith("__"):
        return True
    return not text.startswith("_")


def symbol_lookup_key(file_path: str, qualified_name: str) -> str:
    """Return the canonical ``"{path}::{qualified_name}"`` key for a symbol.

    This is exactly :func:`codelens_analyzer.models.node_id` with the path normalised, so
    keys produced here match the graph node ids used by the API and the frontend.

    Args:
        file_path: Repository-relative path of the declaring file.
        qualified_name: The symbol's qualified name.

    Returns:
        The lookup key / graph node id.
    """
    return node_id(normalize_path(file_path), (qualified_name or "").strip())


# ---------------------------------------------------------------------------
# Comment and string stripping (the body-fingerprint canonicaliser)
# ---------------------------------------------------------------------------


def _python_prefix_is_raw(text: str, quote_index: int) -> bool:
    """True when the quote at ``quote_index`` is preceded by a raw-string prefix."""
    start = quote_index
    while start > 0 and text[start - 1].isalpha():
        start -= 1
    if start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
        return False
    prefix = text[start:quote_index].lower()
    if prefix not in _PY_STRING_PREFIXES:
        return False
    return "r" in prefix


def _scan_python_string(text: str, index: int, raw: bool) -> int:
    """Return the index just past the Python string literal starting at ``index``."""
    length = len(text)
    quote = text[index]
    delimiter = quote * 3 if text.startswith(quote * 3, index) else quote
    triple = len(delimiter) == 3
    cursor = index + len(delimiter)
    while cursor < length:
        char = text[cursor]
        if char == "\\":
            # Raw strings do not process escapes, but a backslash still escapes the quote.
            cursor += 2
            continue
        if text.startswith(delimiter, cursor):
            return cursor + len(delimiter)
        if not triple and char == "\n":
            return cursor
        cursor += 1
    return length


def _strip_python(text: str) -> str:
    """Remove ``#`` comments and string contents from Python source."""
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "#":
            newline = text.find("\n", index)
            if newline == -1:
                break
            out.append("\n")
            index = newline + 1
            continue
        if char in "\"'":
            raw = _python_prefix_is_raw(text, index)
            index = _scan_python_string(text, index, raw)
            out.append('""')
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _scan_quoted(text: str, index: int) -> int:
    """Return the index just past the single/double quoted string starting at ``index``."""
    length = len(text)
    quote = text[index]
    cursor = index + 1
    while cursor < length:
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == quote:
            return cursor + 1
        if char == "\n":
            return cursor
        cursor += 1
    return length


def _scan_regex(text: str, index: int) -> int | None:
    """Return the index just past a JS regex literal at ``index``, or ``None``."""
    length = len(text)
    cursor = index + 1
    in_class = False
    while cursor < length:
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "\n":
            return None
        if in_class:
            if char == "]":
                in_class = False
        elif char == "[":
            in_class = True
        elif char == "/":
            cursor += 1
            while cursor < length and text[cursor].isalpha():
                cursor += 1
            return cursor
        cursor += 1
    return None


def _regex_allowed(last_char: str, last_word: str) -> bool:
    """True when a ``/`` in this position starts a regex rather than a division."""
    if not last_char:
        return True
    if last_word and last_word in _REGEX_KEYWORDS:
        return True
    return last_char in _REGEX_CHARS


def _strip_c_like(text: str, *, hash_comments: bool = False) -> str:
    """Remove comments and string contents from C-family source.

    Template literals keep their ``${...}`` substitutions (those are logic) while their
    literal text is dropped, and regular-expression literals are preserved verbatim so a
    changed pattern still changes the fingerprint.
    """
    out: list[str] = []
    index = 0
    length = len(text)
    last_char = ""
    last_word = ""
    # Frames model nesting: ("code", brace_depth, entered_from_template) or ("template",).
    frames: list[tuple[str, int, bool]] = [("code", 0, False)]

    def emit(chunk: str) -> None:
        nonlocal last_char, last_word
        if not chunk:
            return
        out.append(chunk)
        last_char = chunk[-1]
        if last_char.isalnum() or last_char in "_$":
            last_word += chunk
        else:
            last_word = ""

    while index < length:
        char = text[index]

        if frames[-1][0] == "template":
            if char == "\\":
                index += 2
                continue
            if char == "`":
                frames.pop()
                emit("`")
                index += 1
                continue
            if char == "$" and index + 1 < length and text[index + 1] == "{":
                if len(frames) < _MAX_SCANNER_FRAMES:
                    frames.append(("code", 0, True))
                emit("${")
                index += 2
                continue
            index += 1
            continue

        if char == "/" and index + 1 < length:
            following = text[index + 1]
            if following == "/":
                newline = text.find("\n", index)
                if newline == -1:
                    break
                emit("\n")
                index = newline + 1
                continue
            if following == "*":
                closing = text.find("*/", index + 2)
                emit(" ")
                index = length if closing == -1 else closing + 2
                continue
            if _regex_allowed(last_char, last_word):
                end = _scan_regex(text, index)
                if end is not None:
                    emit(text[index:end])
                    last_word = ""
                    index = end
                    continue

        if hash_comments and char == "#":
            newline = text.find("\n", index)
            if newline == -1:
                break
            emit("\n")
            index = newline + 1
            continue

        if char in "\"'":
            index = _scan_quoted(text, index)
            emit('""')
            continue

        if char == "`":
            if len(frames) < _MAX_SCANNER_FRAMES:
                frames.append(("template", 0, False))
            emit("`")
            index += 1
            continue

        if char == "{":
            kind, depth, from_template = frames[-1]
            frames[-1] = (kind, depth + 1, from_template)
            emit("{")
            index += 1
            continue

        if char == "}":
            kind, depth, from_template = frames[-1]
            if depth == 0 and from_template and len(frames) > 1:
                frames.pop()
            else:
                frames[-1] = (kind, max(0, depth - 1), from_template)
            emit("}")
            index += 1
            continue

        emit(char)
        index += 1

    return "".join(out)


def strip_comments_and_strings(source: str, language: str) -> str:
    """Remove comments and string-literal contents from ``source``.

    String literals collapse to ``""`` so that reworded messages do not read as logic
    changes, while template-literal substitutions and regex literals survive because they
    carry behaviour.

    Args:
        source: Source text (``bytes`` are decoded defensively).
        language: Analyzer language value; unknown languages use a permissive C-style
            scanner that also treats ``#`` as a line comment.

    Returns:
        The stripped source. Never raises — a scanner failure returns the input unchanged.
    """
    if not source:
        return ""
    if isinstance(source, bytes | bytearray | memoryview):
        text = bytes(source).decode("utf-8", "replace")
    else:
        text = str(source)
    try:
        family = language_family(language)
        if family == "python":
            return _strip_python(text)
        if family == "js":
            return _strip_c_like(text)
        return _strip_c_like(text, hash_comments=True)
    except Exception:  # pragma: no cover - defensive: never lose a file to a scanner bug
        logger.exception("comment/string stripping failed for language=%r", language)
        return text


def body_fingerprint(source: str, language: str) -> str:
    """Return the canonical implementation fingerprint of ``source``.

    The text is stripped of comments and string-literal contents, every whitespace run is
    collapsed to a single space and the result is hashed with SHA-256. Reformatting,
    re-indenting, re-commenting or rewording a message therefore produces the same
    fingerprint, while any control-flow or identifier change produces a new one.

    Args:
        source: The symbol body (or whole file) to fingerprint.
        language: Analyzer language value driving the comment syntax.

    Returns:
        A 64-character lowercase SHA-256 hex digest. Empty input hashes the empty string,
        so the value is always usable as a database column value.
    """
    stripped = strip_comments_and_strings(source, language)
    canonical = _WHITESPACE_RE.sub(" ", stripped).strip()
    return content_hash(canonical.encode("utf-8"))


# ---------------------------------------------------------------------------
# Signature fingerprinting
# ---------------------------------------------------------------------------


def _split_top_level(text: str, separator: str) -> tuple[str, str] | None:
    """Split ``text`` at the first ``separator`` that is outside brackets and quotes."""
    depth = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in "\"'`":
            quote = char
            index += 1
            while index < length:
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == quote:
                    index += 1
                    break
                index += 1
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        elif char == separator and depth == 0:
            if separator == "=":
                nxt = text[index + 1] if index + 1 < length else ""
                prev = text[index - 1] if index else ""
                if nxt in "=>" or prev in "=!<>+-*/%&|^:":
                    index += 1
                    continue
            return text[:index], text[index + 1 :]
        index += 1
    return None


def parameter_name(parameter: str) -> str:
    """Extract the bare binding name from a declared parameter.

    Defaults, type annotations, TypeScript modifiers (``readonly``, ``public`` ...) and
    parameter decorators (``@Body()``) are removed; Python ``*args`` / ``**kwargs`` markers
    and JavaScript rest (``...args``) are preserved because they change the call contract.

    Args:
        parameter: A single declared parameter, e.g. ``"amount: float = 0.0"``.

    Returns:
        The parameter name (``"amount"``), or ``""`` when nothing name-like is present.
    """
    text = str(parameter or "").strip()
    if not text:
        return ""

    while True:
        stripped = _PARAM_DECORATOR_RE.sub("", text)
        if stripped == text:
            break
        text = stripped.strip()

    default_split = _split_top_level(text, "=")
    if default_split is not None:
        text = default_split[0].strip()

    annotation_split = _split_top_level(text, ":")
    if annotation_split is not None:
        text = annotation_split[0].strip()

    changed = True
    while changed:
        changed = False
        for modifier in _PARAM_MODIFIERS:
            if text.lower().startswith(modifier) and text[len(modifier) : len(modifier) + 1] in (
                " ",
                "\t",
            ):
                text = text[len(modifier) :].strip()
                changed = True

    text = text.rstrip("?").strip()
    return _WHITESPACE_RE.sub(" ", text)


def signature_fingerprint(symbol: ParsedSymbol) -> str:
    """Return the fingerprint of a symbol's *public shape*.

    The hash covers the symbol name, the ordered parameter **names** (defaults and type
    annotations excluded), the arity and the return type. Renaming a parameter, reordering
    parameters, adding or removing one, or changing the return type all produce a new
    fingerprint — which is exactly the breaking-change signal the risk engine consumes.
    Reformatting or changing a default value does not.

    Args:
        symbol: The parsed symbol to fingerprint.

    Returns:
        A 64-character lowercase SHA-256 hex digest.
    """
    parameters = list(symbol.parameters or ())
    names = [parameter_name(parameter) for parameter in parameters]
    return_type = _WHITESPACE_RE.sub(" ", str(symbol.return_type or "")).strip()
    payload = "\x01".join(
        [
            (symbol.name or "").strip(),
            "\x02".join(names),
            str(len(parameters)),
            return_type,
        ]
    )
    return content_hash(payload.encode("utf-8"))


# ---------------------------------------------------------------------------
# File-level post-processing
# ---------------------------------------------------------------------------


def normalize_symbols(parsed: ParsedFile) -> list[ParsedSymbol]:
    """Clean up, de-duplicate and order the symbols of a parsed file, in place.

    Applied to every parser's output before persistence so the ``symbols`` table is
    consistent regardless of which language produced the rows:

    * signatures and decorators are whitespace-collapsed and length-capped,
    * a missing ``qualified_name`` is rebuilt from ``parent_qualified_name`` + ``name``,
    * every symbol declared in a test file is flagged ``is_test``,
    * duplicates (same qualified name, type and start line) are dropped,
    * the list is ordered by position in the file.

    Args:
        parsed: The file to normalise. ``parsed.symbols`` is replaced with the result.

    Returns:
        The normalised symbol list (the same objects, mutated).
    """
    normalized: list[ParsedSymbol] = []
    seen: set[tuple[str, str, int]] = set()

    for symbol in parsed.symbols or ():
        if symbol is None:
            continue
        name = (symbol.name or "").strip()
        if not name:
            continue
        symbol.name = name

        if not (symbol.qualified_name or "").strip():
            symbol.qualified_name = qualified_name([symbol.parent_qualified_name, name])
        else:
            symbol.qualified_name = symbol.qualified_name.strip()

        if symbol.signature:
            symbol.signature = normalize_signature(symbol.signature) or None
        if symbol.decorators:
            symbol.decorators = [
                normalize_signature(decorator)
                for decorator in symbol.decorators
                if decorator and str(decorator).strip()
            ]
        if symbol.parameters:
            symbol.parameters = [
                _WHITESPACE_RE.sub(" ", str(parameter)).strip()
                for parameter in symbol.parameters
                if parameter is not None
            ]
        if symbol.return_type:
            symbol.return_type = _WHITESPACE_RE.sub(" ", symbol.return_type).strip() or None
        if symbol.docstring:
            symbol.docstring = symbol.docstring.strip() or None

        if parsed.is_test:
            symbol.is_test = True

        key = (symbol.qualified_name, symbol.symbol_type or "", symbol.span.start_line)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(symbol)

    normalized.sort(key=lambda item: (item.span.start_line, item.span.start_byte, item.name))
    parsed.symbols = normalized
    return normalized


def _has_public_owner(symbol_qualified_name: str, language: str) -> bool:
    """True when every component of a qualified name is public."""
    text = (symbol_qualified_name or "").replace("/", ".")
    for part in text.split("."):
        if part and not is_public_name(part, language):
            return False
    return True


def public_api_symbols(files: Iterable[ParsedFile]) -> list[tuple[str, ParsedSymbol]]:
    """Return every symbol that forms part of the repository's public API.

    A symbol qualifies when its file is neither test nor generated code, the parser marked
    it exported, and neither it nor any of its owners is private by naming convention
    (``_helper``, ``#field``). Deleting or re-signing one of these is what the risk engine
    reports as a breaking change.

    Args:
        files: Parsed files to scan (``None`` entries are tolerated).

    Returns:
        ``[(file_path, symbol), ...]`` ordered by path then source position.
    """
    results: list[tuple[str, ParsedSymbol]] = []
    for parsed in files or ():
        if parsed is None:
            continue
        path = normalize_path(parsed.path)
        if not path or parsed.is_test or is_test_path(path) or is_generated_path(path):
            continue
        language = parsed.language or ""
        for symbol in parsed.symbols or ():
            if symbol is None or symbol.is_test or not symbol.is_exported:
                continue
            if not is_public_name(symbol.name, language):
                continue
            if not _has_public_owner(symbol.qualified_name, language):
                continue
            results.append((path, symbol))
    results.sort(key=lambda item: (item[0], item[1].span.start_line, item[1].qualified_name))
    return results
