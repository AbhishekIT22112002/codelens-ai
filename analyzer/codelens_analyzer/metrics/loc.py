from __future__ import annotations

# Physical line counting for the CodeLens analyzer.
#
# Every line of a source file is classified exactly once as CODE, COMMENT or BLANK, so
# that `code + comment + blank == total` always holds and `total` equals
# `len(source.splitlines())`. The classification is produced by a small, per-language
# state machine (`_scan`) rather than by regular expressions, because the interesting
# cases are precisely the ones a regex gets wrong:
#
#   * `url = "http://example.com"`   -> code, not a comment (the `//` is inside a string)
#   * `pattern = /a\/\/b/;`          -> code, not a comment (the `//` is inside a regex)
#   * `"""module docstring"""`       -> comment (a triple-quoted string used as prose)
#   * `text = """not a docstring"""` -> code (the string is an expression operand)
#   * `` `total: ${a // b}` ``       -> code (template interpolation re-enters code mode)
#
# Nothing here parses the file: the scanner is a lexical approximation that is fast,
# never raises, and degrades to "everything is code" for languages it does not know.
# `count_loc` is the only entry point that needs a language; `loc_for_span` slices the
# same cached classification so per-symbol LOC is consistent with per-file LOC.
import logging
from dataclasses import dataclass
from functools import lru_cache

from ..models import LocCounts

logger = logging.getLogger(__name__)

__all__ = [
    "BLANK",
    "CODE",
    "COMMENT",
    "classify_lines",
    "comment_ratio",
    "count_loc",
    "loc_for_span",
]

#: Classification of a line that contains at least one executable/declarative token.
CODE = "code"

#: Classification of a line whose only content is comment or docstring text.
COMMENT = "comment"

#: Classification of a line that is empty or whitespace-only.
BLANK = "blank"

#: How many distinct (source, language) classifications are memoised. Per-symbol metrics
#: call :func:`loc_for_span` once per symbol of the same file, so even a tiny cache turns
#: an O(symbols x file_size) scan into a single pass per file.
_CACHE_SIZE = 8

#: Characters that, when they end the previous logical line, mark a triple-quoted string
#: as the continuation of an expression rather than a block comment. ``:`` is deliberately
#: absent: ``def f():`` is exactly the line a real docstring follows.
_CONTINUATION_CHARS = frozenset("\\=+-*/%,|&<>!~^@")

#: Words that may legally precede a JavaScript regular-expression literal.
_REGEX_KEYWORDS = frozenset(
    {
        "await",
        "case",
        "delete",
        "do",
        "else",
        "in",
        "instanceof",
        "new",
        "of",
        "return",
        "throw",
        "typeof",
        "void",
        "yield",
    }
)

#: Punctuation that may legally precede a JavaScript regular-expression literal.
_REGEX_PREV_CHARS = frozenset("(,=:[!&|?{};+-*%~^<>")

#: Characters that continue an identifier (used to recover the token before a ``/``).
_IDENT_CHARS = frozenset("_$")

_WHITESPACE = " \t\r\f\v"


@dataclass(frozen=True, slots=True)
class _Syntax:
    """Lexical comment/string syntax of one language family.

    Attributes:
        line_markers: Prefixes that start a comment running to end of line.
        block_pairs: ``(open, close)`` delimiters of block comments.
        quotes: Single-character string delimiters.
        triple_quotes: Multi-character string delimiters checked before :attr:`quotes`.
        template_quotes: Delimiters of interpolating strings (JavaScript backticks).
        regex_literals: Whether ``/.../`` regular-expression literals are possible.
        docstrings: Whether a triple-quoted string standing alone counts as a comment.
    """

    line_markers: tuple[str, ...] = ()
    block_pairs: tuple[tuple[str, str], ...] = ()
    quotes: tuple[str, ...] = ()
    triple_quotes: tuple[str, ...] = ()
    template_quotes: tuple[str, ...] = ()
    regex_literals: bool = False
    docstrings: bool = False


_PYTHON_SYNTAX = _Syntax(
    line_markers=("#",),
    quotes=('"', "'"),
    triple_quotes=('"""', "'''"),
    docstrings=True,
)

_C_LIKE_SYNTAX = _Syntax(
    line_markers=("//",),
    block_pairs=(("/*", "*/"),),
    quotes=('"', "'"),
    template_quotes=("`",),
    regex_literals=True,
)

_CSS_SYNTAX = _Syntax(
    line_markers=("//",),
    block_pairs=(("/*", "*/"),),
    quotes=('"', "'"),
)

_HASH_SYNTAX = _Syntax(line_markers=("#",), quotes=('"', "'"))

_SQL_SYNTAX = _Syntax(
    line_markers=("--",),
    block_pairs=(("/*", "*/"),),
    quotes=("'", '"'),
)

_HTML_SYNTAX = _Syntax(block_pairs=(("<!--", "-->"),), quotes=('"', "'"))

#: Best effort for languages with no dedicated entry: `#` and `//` line comments plus
#: C-style block comments, without regex-literal handling.
_GENERIC_SYNTAX = _Syntax(
    line_markers=("#", "//"),
    block_pairs=(("/*", "*/"),),
    quotes=('"', "'"),
)

#: Analyzer language value (``app.models.enums.Language``) -> lexical syntax.
_SYNTAX_BY_LANGUAGE: dict[str, _Syntax] = {
    "python": _PYTHON_SYNTAX,
    "javascript": _C_LIKE_SYNTAX,
    "jsx": _C_LIKE_SYNTAX,
    "typescript": _C_LIKE_SYNTAX,
    "tsx": _C_LIKE_SYNTAX,
    "json": _C_LIKE_SYNTAX,
    "css": _CSS_SYNTAX,
    "shell": _HASH_SYNTAX,
    "yaml": _HASH_SYNTAX,
    "sql": _SQL_SYNTAX,
    "html": _HTML_SYNTAX,
}

#: Convenience spellings accepted anywhere a language value is expected.
_LANGUAGE_ALIASES: dict[str, str] = {
    "py": "python",
    "python3": "python",
    "js": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "node": "javascript",
    "ts": "typescript",
    "mts": "typescript",
    "cts": "typescript",
    "javascriptreact": "jsx",
    "typescriptreact": "tsx",
    "scss": "css",
    "sass": "css",
    "less": "css",
    "sh": "shell",
    "bash": "shell",
    "zsh": "shell",
    "yml": "yaml",
}


def _syntax_for(language: str) -> _Syntax:
    """Return the lexical syntax used to classify ``language`` (never ``None``)."""
    key = (language or "").strip().lower().lstrip(".")
    key = _LANGUAGE_ALIASES.get(key, key)
    return _SYNTAX_BY_LANGUAGE.get(key, _GENERIC_SYNTAX)


def _match_prefix(source: str, index: int, options: tuple[str, ...]) -> str:
    """Return the first option in ``options`` that ``source`` starts with at ``index``."""
    for option in options:
        if option and source.startswith(option, index):
            return option
    return ""


def _is_regex_position(prev_char: str, word: str) -> bool:
    """Heuristically decide whether a ``/`` starts a regex rather than a division.

    A ``/`` that directly follows an identifier or a literal is division, unless that
    identifier is a keyword such as ``return`` or ``typeof``. Otherwise the preceding
    punctuation decides: after ``(``, ``=``, ``,``, ``[``, ``&&`` and friends only a
    regular expression can appear.
    """
    if word:
        return word in _REGEX_KEYWORDS
    return prev_char == "" or prev_char in _REGEX_PREV_CHARS


def _scan(source: str, syntax: _Syntax) -> tuple[str, ...]:
    """Classify every physical line of ``source`` as CODE, COMMENT or BLANK.

    The returned tuple has exactly ``len(source.splitlines())`` entries.
    """
    length = len(source)
    if length == 0:
        return ()

    openers: list[tuple[str, str]] = []
    openers.extend((delim, "triple") for delim in syntax.triple_quotes)
    openers.extend((delim, "template") for delim in syntax.template_quotes)
    openers.extend((delim, "plain") for delim in syntax.quotes)
    openers.sort(key=lambda item: len(item[0]), reverse=True)

    kinds: list[str] = []
    mode = "code"
    block_end = ""
    string_end = ""
    string_is_doc = False
    string_is_template = False
    regex_in_class = False
    escaped_eol = False
    line_code = False
    line_comment = False
    paren_depth = 0
    brace_depth = 0
    template_stack: list[tuple[str, int]] = []
    prev_char = ""
    line_entry_prev = ""
    word: list[str] = []
    index = 0

    while index < length:
        char = source[index]

        if char == "\n":
            kinds.append(CODE if line_code else (COMMENT if line_comment else BLANK))
            line_code = False
            line_comment = False
            line_entry_prev = prev_char
            if mode == "line_comment":
                mode = "code"
            elif mode == "regex":
                # An unterminated regex is a lexing mistake; recover at the line break.
                mode = "code"
            elif (
                mode == "string"
                and not escaped_eol
                and len(string_end) == 1
                and not string_is_template
            ):
                # A single-quoted string never spans lines; recover rather than
                # swallowing the rest of the file after one stray quote.
                mode = "code"
            escaped_eol = False
            index += 1
            continue

        if mode == "line_comment":
            newline = source.find("\n", index)
            index = length if newline < 0 else newline
            continue

        if mode == "block_comment":
            closing = source.find(block_end, index)
            newline = source.find("\n", index)
            if newline >= 0 and (closing < 0 or newline < closing):
                if source[index:newline].strip():
                    line_comment = True
                index = newline
                continue
            if closing < 0:
                if source[index:].strip():
                    line_comment = True
                index = length
                continue
            line_comment = True
            prev_char = block_end[-1]
            mode = "code"
            index = closing + len(block_end)
            continue

        if mode == "string":
            tokens = [string_end, "\\", "\n"]
            if string_is_template:
                tokens.append("${")
            stop = -1
            hit = ""
            for token in tokens:
                position = source.find(token, index)
                if position >= 0 and (stop < 0 or position < stop):
                    stop, hit = position, token
            boundary = length if stop < 0 else stop
            if source[index:boundary].strip():
                if string_is_doc:
                    line_comment = True
                else:
                    line_code = True
            index = boundary
            if stop < 0:
                continue
            if hit == "\n":
                continue
            if hit == "\\":
                following = source[index + 1] if index + 1 < length else ""
                if following == "\n":
                    escaped_eol = True
                    index += 1
                else:
                    if string_is_doc:
                        line_comment = True
                    else:
                        line_code = True
                    index += 2
                continue
            if hit == "${":
                template_stack.append((string_end, brace_depth))
                mode = "code"
                line_code = True
                index += 2
                continue
            if string_is_doc:
                line_comment = True
            else:
                line_code = True
            prev_char = string_end[-1]
            mode = "code"
            index += len(string_end)
            continue

        if mode == "regex":
            if char == "\\":
                line_code = True
                index += 2
                continue
            if char == "[":
                regex_in_class = True
            elif char == "]":
                regex_in_class = False
            elif char == "/" and not regex_in_class:
                line_code = True
                prev_char = "/"
                mode = "code"
                index += 1
                continue
            line_code = True
            index += 1
            continue

        # --- code mode ---------------------------------------------------------
        if char in _WHITESPACE:
            index += 1
            continue

        if index == 0 and source.startswith("#!"):
            line_comment = True
            mode = "line_comment"
            index += 2
            continue

        marker = _match_prefix(source, index, syntax.line_markers)
        if marker:
            line_comment = True
            mode = "line_comment"
            index += len(marker)
            continue

        opened_block = False
        for start, end in syntax.block_pairs:
            if source.startswith(start, index):
                line_comment = True
                mode = "block_comment"
                block_end = end
                index += len(start)
                opened_block = True
                break
        if opened_block:
            continue

        opened_string = False
        for delim, kind in openers:
            if not source.startswith(delim, index):
                continue
            string_end = delim
            string_is_template = kind == "template"
            string_is_doc = (
                syntax.docstrings
                and kind == "triple"
                and not line_code
                and paren_depth == 0
                and line_entry_prev not in _CONTINUATION_CHARS
            )
            if string_is_doc:
                line_comment = True
            else:
                line_code = True
            mode = "string"
            prev_char = delim[-1]
            word.clear()
            index += len(delim)
            opened_string = True
            break
        if opened_string:
            continue

        if syntax.regex_literals and char == "/" and _is_regex_position(prev_char, "".join(word)):
            line_code = True
            regex_in_class = False
            mode = "regex"
            prev_char = "/"
            word.clear()
            index += 1
            continue

        line_code = True
        if char in "([{":
            paren_depth += 1
            if char == "{":
                brace_depth += 1
        elif char in ")]}":
            if char == "}" and template_stack and brace_depth == template_stack[-1][1]:
                string_end, _depth = template_stack.pop()
                string_is_template = True
                string_is_doc = False
                mode = "string"
                prev_char = "}"
                word.clear()
                index += 1
                continue
            paren_depth = max(0, paren_depth - 1)
            if char == "}":
                brace_depth = max(0, brace_depth - 1)

        if char.isalnum() or char in _IDENT_CHARS:
            word.append(char)
        else:
            word.clear()
        prev_char = char
        index += 1

    if not source.endswith("\n"):
        kinds.append(CODE if line_code else (COMMENT if line_comment else BLANK))
    return tuple(kinds)


@lru_cache(maxsize=_CACHE_SIZE)
def _classify_cached(source: str, language: str) -> tuple[str, ...]:
    """Memoised wrapper around :func:`_scan` keyed by the exact source text."""
    try:
        return _scan(source, _syntax_for(language))
    except Exception:  # pragma: no cover - defensive: LOC must never abort a scan
        logger.exception("line classification failed for language %r", language)
        return tuple(CODE if line.strip() else BLANK for line in source.splitlines())


def classify_lines(source: str, language: str = "unknown") -> tuple[str, ...]:
    """Return the per-line classification of ``source``.

    Args:
        source: Full decoded file text.
        language: Analyzer language value (``"python"``, ``"typescript"``, ...). Unknown
            values fall back to a generic ``#`` / ``//`` / ``/* */`` syntax.

    Returns:
        An immutable tuple of :data:`CODE` / :data:`COMMENT` / :data:`BLANK`, one entry per
        physical line. The tuple is cached and shared — never mutate it.
    """
    if not source:
        return ()
    return _classify_cached(source, language or "unknown")


def count_loc(source: str, language: str) -> LocCounts:
    """Count code, comment and blank lines in ``source``.

    Comment handling is language-aware: Python ``#`` comments plus triple-quoted strings
    used as module/class/function documentation or as standalone block comments;
    JavaScript/TypeScript ``//`` and ``/* */`` with a string-, template- and
    regex-literal-aware scanner, so ``"http://example.com"`` is code and
    ``/https?:\\/\\//`` is code too.

    A triple-quoted Python string counts as a comment only when it stands alone: it must
    begin a line, sit outside any bracket, and not continue the previous line's
    expression. ``text = \"\"\"value\"\"\"`` is therefore code.

    Args:
        source: Full decoded file text (``str``, not bytes).
        language: Analyzer language value.

    Returns:
        A :class:`LocCounts` where ``code + comment + blank == total`` and ``total ==
        len(source.splitlines())``.
    """
    kinds = classify_lines(source, language)
    if not kinds:
        return LocCounts(code=0, comment=0, blank=0, total=0)
    code = kinds.count(CODE)
    comment = kinds.count(COMMENT)
    blank = len(kinds) - code - comment
    return LocCounts(code=code, comment=comment, blank=blank, total=len(kinds))


def loc_for_span(
    source: str,
    start_line: int,
    end_line: int,
    *,
    language: str = "unknown",
) -> LocCounts:
    """Count the lines of one 1-based inclusive line range.

    The whole file is classified (and cached) before slicing, so a docstring or block
    comment that opened before ``start_line`` is still recognised — classifying the
    substring on its own would misread it.

    Args:
        source: Full decoded file text, not just the span.
        start_line: 1-based first line of the span (clamped to the file).
        end_line: 1-based last line of the span, inclusive (clamped to the file).
        language: Analyzer language value; keyword-only so the positional signature stays
            ``(source, start_line, end_line)``.

    Returns:
        A :class:`LocCounts` for the span, or an all-zero result when the range is empty
        or lies outside the file.
    """
    kinds = classify_lines(source, language)
    if not kinds:
        return LocCounts(code=0, comment=0, blank=0, total=0)

    first = max(1, int(start_line or 1))
    last = min(len(kinds), int(end_line or first))
    if last < first:
        return LocCounts(code=0, comment=0, blank=0, total=0)

    window = kinds[first - 1 : last]
    code = window.count(CODE)
    comment = window.count(COMMENT)
    blank = len(window) - code - comment
    return LocCounts(code=code, comment=comment, blank=blank, total=len(window))


def comment_ratio(counts: LocCounts) -> float:
    """Return the share of documented lines, ``comment / (code + comment)``.

    Blank lines are excluded from the denominator so that generously spaced code is not
    penalised. The result is always in ``0.0..1.0`` and is ``0.0`` for an empty file; it
    feeds the ``50 * sin(sqrt(2.4 * ratio))`` term of the maintainability index.
    """
    if counts is None:
        return 0.0
    meaningful = int(counts.code) + int(counts.comment)
    if meaningful <= 0:
        return 0.0
    return min(1.0, max(0.0, counts.comment / meaningful))
