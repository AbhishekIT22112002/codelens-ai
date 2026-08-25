"""Tests for :class:`codelens_analyzer.parsers.python_parser.PythonParser`.

Exact counts are asserted against the golden fixture repository: if the extractor starts
dropping (or inventing) declarations, these fail loudly rather than degrading quietly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from codelens_analyzer.models import ParsedFile
from codelens_analyzer.parsers import get_parser
from codelens_analyzer.parsers.base import MAX_SOURCE_BYTES

pytestmark = pytest.mark.usefixtures("require_tree_sitter")


def _parse(source: str, path: str = "pkg/module.py") -> ParsedFile:
    """Parse an in-memory Python source string."""
    parser = get_parser("python")
    assert parser is not None
    return parser.parse(source.encode("utf-8"), path)


def _types(parsed: ParsedFile, symbol_type: str) -> list[str]:
    """Qualified names of every symbol of ``symbol_type``, in declaration order."""
    return [s.qualified_name for s in parsed.symbols if s.symbol_type == symbol_type]


# ---------------------------------------------------------------------------
# Fixture-repository counts
# ---------------------------------------------------------------------------


def test_base_module_symbols(sample_repo: Path) -> None:
    """`pyapp/models/base.py` yields exactly two classes and five methods."""
    parsed = _parse(
        (sample_repo / "pyapp/models/base.py").read_text(encoding="utf-8"),
        "pyapp/models/base.py",
    )
    assert parsed.parse_errors == []
    assert parsed.language == "python"
    assert parsed.is_test is False
    assert _types(parsed, "class") == ["Record", "BaseModel"]
    assert _types(parsed, "method") == [
        "Record.__init__",
        "Record.to_dict",
        "BaseModel.__init__",
        "BaseModel.validate",
        "BaseModel.summary",
    ]
    assert _types(parsed, "variable") == ["BaseModel.table_name"]
    assert len(parsed.symbols) == 8


def test_symbol_details_are_populated(sample_repo: Path) -> None:
    """Signature, parameters, return type, docstring and span are all extracted."""
    parsed = _parse(
        (sample_repo / "pyapp/models/base.py").read_text(encoding="utf-8"),
        "pyapp/models/base.py",
    )
    by_name = {s.qualified_name: s for s in parsed.symbols}

    to_dict = by_name["Record.to_dict"]
    assert to_dict.name == "to_dict"
    assert to_dict.parent_qualified_name == "Record"
    assert to_dict.return_type == "dict[str, str]"
    assert to_dict.docstring == "Return a plain-dict representation of the record."
    assert to_dict.span.start_line == 13
    assert to_dict.span.end_line == 15
    assert to_dict.is_async is False
    assert to_dict.body_fingerprint

    init = by_name["Record.__init__"]
    assert init.parameters == ["id: str", 'created_at: str = ""']
    # Dunder methods are not part of a module's importable surface.
    assert init.is_exported is False


def test_class_hierarchy_is_extracted(sample_repo: Path) -> None:
    """`Draft` extends `BaseModel` and `PriorityDraft` extends `Draft`."""
    parsed = _parse(
        (sample_repo / "pyapp/models/draft.py").read_text(encoding="utf-8"),
        "pyapp/models/draft.py",
    )
    edges = {(i.child_qualified_name, i.base_name, i.kind) for i in parsed.inheritance}
    assert edges == {("Draft", "BaseModel", "extends"), ("PriorityDraft", "Draft", "extends")}
    assert _types(parsed, "class") == ["Draft", "PriorityDraft"]
    assert _types(parsed, "function") == ["make_draft"]
    assert len(parsed.symbols) == 9


def test_imports_are_extracted(sample_repo: Path) -> None:
    """Absolute `from x import a, b` imports keep their module and imported names."""
    parsed = _parse(
        (sample_repo / "pyapp/services/draft_service.py").read_text(encoding="utf-8"),
        "pyapp/services/draft_service.py",
    )
    modules = {i.module: i for i in parsed.imports}
    assert set(modules) == {"__future__", "pyapp.models.draft", "pyapp.services.notifier"}

    draft_import = modules["pyapp.models.draft"]
    assert [name for name, _alias in draft_import.names] == ["Draft", "PriorityDraft", "make_draft"]
    assert draft_import.is_relative is False
    assert draft_import.level == 0
    assert draft_import.line == 11


def test_calls_carry_receiver_and_enclosing_symbol(sample_repo: Path) -> None:
    """A method call records its receiver and the symbol it was made from."""
    parsed = _parse(
        (sample_repo / "pyapp/services/draft_service.py").read_text(encoding="utf-8"),
        "pyapp/services/draft_service.py",
    )
    calls = {(c.callee, c.receiver, c.enclosing_qualified_name) for c in parsed.calls}
    assert ("calculate_draft", "self", "DraftService.quote") in calls
    assert ("make_draft", None, "DraftService.quote") in calls
    assert ("validate", "draft", "DraftService.calculate_draft") in calls
    assert ("Notifier", None, "DraftService.__init__") in calls

    quote_calls = [c for c in parsed.calls if c.enclosing_qualified_name == "DraftService.quote"]
    assert {c.callee for c in quote_calls} == {"make_draft", "calculate_draft", "notify"}


def test_decorated_route_handlers_keep_their_decorators(sample_repo: Path) -> None:
    """FastAPI route decorators survive verbatim so the endpoint extractor can read them."""
    parsed = _parse(
        (sample_repo / "pyapp/api/routes.py").read_text(encoding="utf-8"),
        "pyapp/api/routes.py",
    )
    by_name = {s.qualified_name: s for s in parsed.symbols}
    assert by_name["health"].decorators == ['router.get("/health")']
    assert by_name["create_quote"].decorators == ['router.post("/quote")']
    assert by_name["delete_draft"].decorators == ['router.delete("/{draft_id}")']


def test_test_module_symbols_are_flagged(sample_repo: Path) -> None:
    """Every symbol in a `test_*.py` module is marked as test code."""
    parsed = _parse(
        (sample_repo / "tests/test_draft_service.py").read_text(encoding="utf-8"),
        "tests/test_draft_service.py",
    )
    assert parsed.is_test is True
    assert all(symbol.is_test for symbol in parsed.symbols)
    assert _types(parsed, "function") == [
        "service",
        "test_calculate_draft",
        "test_calculate_draft_rejects_invalid",
        "test_base_rate",
    ]


# ---------------------------------------------------------------------------
# Language features
# ---------------------------------------------------------------------------


def test_async_functions_and_nested_scopes() -> None:
    """`async def` is flagged and nested functions get a dotted qualified name."""
    parsed = _parse(
        "import asyncio\n"
        "\n"
        "\n"
        "async def fetch(url: str) -> bytes:\n"
        '    """Fetch a URL."""\n'
        "    async def inner() -> bytes:\n"
        "        return b''\n"
        "\n"
        "    return await inner()\n"
    )
    by_name = {s.qualified_name: s for s in parsed.symbols}
    assert by_name["fetch"].is_async is True
    assert "fetch.inner" in by_name
    assert by_name["fetch.inner"].is_async is True


def test_relative_imports_record_their_level() -> None:
    """`from ..models import x` records `is_relative` and the dot count."""
    parsed = _parse(
        "from . import sibling\nfrom ..models.base import Record\nfrom .local import helper\n",
        "pkg/sub/module.py",
    )
    levels = {(i.module, i.level, i.is_relative) for i in parsed.imports}
    assert ("", 1, True) in levels
    assert ("models.base", 2, True) in levels
    assert ("local", 1, True) in levels


def test_aliased_imports_keep_the_alias() -> None:
    """`import x as y` and `from m import a as b` both keep the alias."""
    parsed = _parse("import numpy as np\nfrom os import path as p\n")
    plain = next(i for i in parsed.imports if i.module == "numpy")
    assert plain.alias == "np"
    from_import = next(i for i in parsed.imports if i.module == "os")
    assert ("path", "p") in from_import.names


def test_properties_and_constants_are_typed() -> None:
    """`@property` yields a property symbol and UPPER_SNAKE module names are constants."""
    parsed = _parse(
        "MAX_RETRIES = 3\n"
        "default_timeout = 5\n"
        "\n"
        "\n"
        "class Widget:\n"
        '    """A widget."""\n'
        "\n"
        "    @property\n"
        "    def size(self) -> int:\n"
        '        """Size."""\n'
        "        return 1\n"
    )
    by_name = {s.qualified_name: s.symbol_type for s in parsed.symbols}
    assert by_name["MAX_RETRIES"] == "constant"
    assert by_name["default_timeout"] == "variable"
    assert by_name["Widget.size"] == "property"


def test_body_fingerprint_tracks_the_body_only() -> None:
    """Two functions with identical bodies share a fingerprint; a changed body does not."""
    same = _parse(
        "def a(x):\n    return x + 1\n\n\n"
        "def b(x):\n    return x + 1\n\n\n"
        "def c(x):\n    return x + 2\n"
    )
    by_name = {s.qualified_name: s.body_fingerprint for s in same.symbols}
    assert by_name["a"] == by_name["b"]
    assert by_name["a"] != by_name["c"]


# ---------------------------------------------------------------------------
# Defensive behaviour — a bad file must never abort a scan
# ---------------------------------------------------------------------------


def test_syntax_error_is_reported_not_raised() -> None:
    """A broken file still yields a ParsedFile, with the failure in `parse_errors`."""
    parsed = _parse("def broken(:\n    pass\n", "pkg/broken.py")
    assert isinstance(parsed, ParsedFile)
    assert parsed.parse_errors
    assert any("error" in message.lower() for message in parsed.parse_errors)
    assert parsed.path == "pkg/broken.py"
    assert parsed.content_hash


def test_empty_and_whitespace_files_are_safe() -> None:
    """Empty input parses to an empty, error-free ParsedFile."""
    for source in ("", "\n\n\n", "# just a comment\n"):
        parsed = _parse(source, "pkg/empty.py")
        assert parsed.symbols == []
        assert parsed.size_bytes == len(source.encode("utf-8"))


def test_invalid_utf8_is_replaced_not_raised() -> None:
    """A latin-1 byte in an otherwise valid file does not raise."""
    parser = get_parser("python")
    assert parser is not None
    parsed = parser.parse(b"# caf\xe9\ndef greet():\n    return 1\n", "pkg/latin.py")
    assert [s.qualified_name for s in parsed.symbols] == ["greet"]


def test_oversized_file_is_skipped_with_an_error() -> None:
    """A file past the parse ceiling is skipped, not parsed."""
    parser = get_parser("python")
    assert parser is not None
    huge = b"x = 1\n" * ((MAX_SOURCE_BYTES // 6) + 10)
    parsed = parser.parse(huge, "pkg/huge.py")
    assert parsed.symbols == []
    assert any("exceeds" in message for message in parsed.parse_errors)


def test_windows_paths_are_normalised() -> None:
    """A Windows path on the parse call becomes a repo-relative POSIX path."""
    parsed = _parse("def f():\n    return 1\n", r"pkg\sub\module.py")
    assert parsed.path == "pkg/sub/module.py"
