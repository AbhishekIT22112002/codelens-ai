"""Tests for the JavaScript / TypeScript / TSX parsers.

The invariant protected here is that *modern* JS and TS declaration styles survive
parsing. The fixture webapp declares almost nothing with a plain ``function`` statement:
its public surface is arrow-function consts, class members, ESM bindings, TypeScript type
declarations and JSX component usage. If any of those stopped being extracted the symbol
table would look plausible while the call graph silently lost most of the frontend, so
qualified names, module specifiers and call edges are asserted exactly against the golden
fixture repository.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from codelens_analyzer.languages import detect_language
from codelens_analyzer.models import ParsedFile, ParsedImport, ParsedSymbol
from codelens_analyzer.parsers import get_parser
from codelens_analyzer.parsers.javascript_parser import JavaScriptParser
from codelens_analyzer.parsers.typescript_parser import TypeScriptParser

DRAFT_CARD = "webapp/src/components/DraftCard.tsx"
DRAFT_LIST = "webapp/src/components/DraftList.tsx"
DRAFT_SERVICE = "webapp/src/services/draftService.ts"
API_CLIENT = "webapp/src/services/apiClient.ts"
SERVER_ROUTES = "webapp/src/server/routes.ts"
CARD_SPEC = "webapp/src/__tests__/DraftCard.test.tsx"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse(source: str, path: str, language: str | None = None) -> ParsedFile:
    """Parse an in-memory JS/TS source string through the parser registry."""
    resolved = language or detect_language(path)
    parser = get_parser(resolved)
    assert parser is not None, f"no parser registered for {resolved!r}"
    return parser.parse(source.encode("utf-8"), path)


def _parse_fixture(read_bytes: Callable[[str], bytes], path: str) -> ParsedFile:
    """Parse a file of the golden fixture repository from its raw bytes."""
    parser = get_parser(detect_language(path))
    assert parser is not None, f"no parser registered for {path}"
    return parser.parse(read_bytes(path), path)


def _symbols(parsed: ParsedFile) -> dict[str, ParsedSymbol]:
    """Symbols keyed by qualified name."""
    return {symbol.qualified_name: symbol for symbol in parsed.symbols}


def _imports(parsed: ParsedFile) -> dict[str, ParsedImport]:
    """Imports keyed by module specifier."""
    return {statement.module: statement for statement in parsed.imports}


def _call_keys(parsed: ParsedFile) -> set[tuple[str, str | None, str | None]]:
    """``(callee, receiver, enclosing_qualified_name)`` for every recorded call."""
    return {(c.callee, c.receiver, c.enclosing_qualified_name) for c in parsed.calls}


# ---------------------------------------------------------------------------
# Language routing (no grammar required)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/util.js", "javascript"),
        ("src/util.mjs", "javascript"),
        ("src/util.cjs", "javascript"),
        ("src/Widget.jsx", "jsx"),
        ("src/util.ts", "typescript"),
        ("src/util.mts", "typescript"),
        ("src/util.cts", "typescript"),
        ("src/Widget.tsx", "tsx"),
    ],
)
def test_detect_language_routes_each_extension(path: str, expected: str) -> None:
    """Extension -> language value; ``.jsx`` is its own value, not plain ``javascript``."""
    assert detect_language(path) == expected


@pytest.mark.parametrize(
    ("language", "parser_class", "grammar"),
    [
        ("javascript", JavaScriptParser, "javascript"),
        ("jsx", JavaScriptParser, "javascript"),
        ("typescript", TypeScriptParser, "typescript"),
        ("tsx", TypeScriptParser, "tsx"),
    ],
)
def test_registry_binds_language_to_parser_and_grammar(
    language: str, parser_class: type, grammar: str
) -> None:
    """``jsx`` reuses the JavaScript grammar; ``tsx`` needs the separate TSX grammar."""
    parser = get_parser(language)
    assert isinstance(parser, parser_class)
    assert parser.language == language
    assert parser.ts_language == grammar


def test_parsed_language_follows_the_file_extension(require_tree_sitter: None) -> None:
    """``ParsedFile.language`` reports the requested Language value, not the grammar."""
    languages = {
        path: _parse("export const value = 1;\n", path).language
        for path in ("src/a.js", "src/a.jsx", "src/a.ts", "src/a.tsx")
    }
    assert languages == {
        "src/a.js": "javascript",
        "src/a.jsx": "jsx",
        "src/a.ts": "typescript",
        "src/a.tsx": "tsx",
    }


# ---------------------------------------------------------------------------
# ESM imports
# ---------------------------------------------------------------------------


def test_draft_list_imports_keep_module_and_names(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`DraftList.tsx` imports React, a sibling component and two service bindings."""
    parsed = _parse_fixture(read_bytes, DRAFT_LIST)
    assert parsed.parse_errors == []
    statements = _imports(parsed)
    assert set(statements) == {"react", "./DraftCard", "../services/draftService"}

    assert statements["react"].names == [("default", "React")]
    assert statements["react"].is_relative is False
    assert statements["react"].line == 3

    sibling = statements["./DraftCard"]
    assert sibling.names == [("DraftCard", None)]
    assert sibling.is_relative is True
    assert sibling.level == 0
    assert sibling.line == 5

    service = statements["../services/draftService"]
    assert service.names == [("draftService", None), ("Draft", None)]
    assert service.level == 1
    assert service.raw == 'import { draftService, type Draft } from "../services/draftService";'


def test_import_type_statement_is_flagged_type_only(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`import type { Draft }` in DraftCard.tsx carries the name and ``is_type_only``."""
    parsed = _parse_fixture(read_bytes, DRAFT_CARD)
    statements = _imports(parsed)
    type_import = statements["../services/draftService"]
    assert type_import.names == [("Draft", None)]
    assert type_import.is_type_only is True
    assert type_import.line == 5
    # A value import in the same file stays a value import.
    assert statements["react"].is_type_only is False


def test_inline_type_specifier_marks_the_whole_import_type_only(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`import { draftService, type Draft }` flags the statement, not the specifier.

    ``ParsedImport`` has no per-name type flag, so one inline ``type`` specifier makes the
    whole statement type-only. Import resolution must therefore not drop type-only
    statements: this one carries the ``draftService`` value binding too.
    """
    parsed = _parse_fixture(read_bytes, DRAFT_LIST)
    mixed = _imports(parsed)["../services/draftService"]
    assert mixed.is_type_only is True
    assert ("draftService", None) in mixed.names


def test_side_effect_and_namespace_imports_are_recorded(require_tree_sitter: None) -> None:
    """A bare `import "./x"` records no names; `import * as ns` records ``("*", ns)``."""
    parsed = _parse(
        'import "./polyfills";\n'
        'import * as helpers from "./helpers";\n'
        'import defaultThing, { named as renamed } from "./thing";\n',
        "src/imports.ts",
    )
    statements = _imports(parsed)
    assert statements["./polyfills"].names == []
    assert statements["./polyfills"].alias is None

    namespace = statements["./helpers"]
    assert namespace.names == [("*", "helpers")]
    assert namespace.alias == "helpers"

    combined = statements["./thing"]
    assert combined.names == [("default", "defaultThing"), ("named", "renamed")]


def test_reexports_are_recorded_as_imports(require_tree_sitter: None) -> None:
    """`export { x } from "m"` and `export * from "m"` are dependencies on ``m``."""
    parsed = _parse(
        'export { formatWeight } from "./format";\nexport * from "./everything";\n',
        "src/barrel.ts",
    )
    statements = _imports(parsed)
    assert set(statements) == {"./format", "./everything"}
    assert statements["./format"].names == [("formatWeight", None)]
    assert statements["./everything"].names == [("*", None)]
    assert statements["./format"].raw == 'export { formatWeight } from "./format";'


def test_dynamic_import_records_the_literal_specifier(require_tree_sitter: None) -> None:
    """`await import("./lazy")` becomes an import with no bound names."""
    parsed = _parse(
        "export async function loadLater() {\n"
        '  const mod = await import("./lazy");\n'
        "  return mod;\n"
        "}\n",
        "src/lazy-loader.ts",
    )
    statements = _imports(parsed)
    assert set(statements) == {"./lazy"}
    assert statements["./lazy"].names == []
    assert statements["./lazy"].is_relative is True
    assert statements["./lazy"].line == 2


# ---------------------------------------------------------------------------
# CommonJS
# ---------------------------------------------------------------------------


def test_require_bindings_become_imports(require_tree_sitter: None) -> None:
    """A whole-module `require` is ``("*", alias)``; destructuring yields name pairs."""
    parsed = _parse(
        'const path = require("path");\n'
        'const { readFile, writeFile: write } = require("fs");\n',
        "src/legacy.js",
    )
    statements = _imports(parsed)
    assert set(statements) == {"path", "fs"}
    assert statements["path"].names == [("*", "path")]
    assert statements["path"].alias == "path"
    assert statements["fs"].names == [("readFile", None), ("writeFile", "write")]
    # `require` itself is a documented built-in: it is an import, never a call.
    assert "require" not in {call.callee for call in parsed.calls}


def test_commonjs_exports_flag_the_declared_symbols(require_tree_sitter: None) -> None:
    """`module.exports = { helper }` and `exports.other = fn` both mark exports."""
    parsed = _parse(
        "function helper(a, b) {\n"
        "  return a + b;\n"
        "}\n"
        "\n"
        "function internal() {\n"
        "  return 0;\n"
        "}\n"
        "\n"
        "module.exports = { helper };\n"
        "exports.other = function other(x) {\n"
        "  return x;\n"
        "};\n",
        "src/legacy.js",
    )
    symbols = _symbols(parsed)
    assert symbols["helper"].is_exported is True
    assert symbols["internal"].is_exported is False
    assert symbols["other"].symbol_type == "function"
    assert symbols["other"].is_exported is True


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("qualified_name", "symbol_type"),
    [
        ("Widget", "function"),
        ("arrow", "function"),
        ("Thing", "class"),
        ("Alias", "type_alias"),
        ("Shape", "interface"),
        ("Color", "enum"),
    ],
)
def test_every_export_form_is_flagged_exported(
    require_tree_sitter: None, qualified_name: str, symbol_type: str
) -> None:
    """Named function, arrow const, class, type alias, interface and enum exports."""
    parsed = _parse(
        "export default function Widget() { return 1; }\n"
        "export const arrow = async (x) => x + 1;\n"
        "export class Thing extends Base {}\n"
        "export type Alias = string;\n"
        "export interface Shape { area(): number; }\n"
        "export enum Color { Red }\n",
        "src/exports.ts",
    )
    symbol = _symbols(parsed)[qualified_name]
    assert symbol.symbol_type == symbol_type
    assert symbol.is_exported is True


def test_exported_arrow_const_keeps_its_async_flag(require_tree_sitter: None) -> None:
    """`export const arrow = async (x) => ...` is an async function symbol."""
    parsed = _parse("export const arrow = async (x) => x + 1;\n", "src/exports.ts")
    arrow = _symbols(parsed)["arrow"]
    assert arrow.symbol_type == "function"
    assert arrow.is_async is True
    assert arrow.parameters == ["x"]
    assert arrow.signature == "const arrow = async (x)"


def test_anonymous_default_export_becomes_a_default_symbol(require_tree_sitter: None) -> None:
    """`export default function () {}` still yields a reachable entry point."""
    parsed = _parse("export default function () { return 1; }\n", "src/anon.ts")
    assert [(s.qualified_name, s.symbol_type, s.is_exported) for s in parsed.symbols] == [
        ("default", "function", True)
    ]


def test_private_class_member_is_not_exported(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`private readonly client` is not part of `DraftService`'s public surface."""
    parsed = _parse_fixture(read_bytes, DRAFT_SERVICE)
    symbols = _symbols(parsed)
    assert symbols["DraftService"].is_exported is True
    assert symbols["DraftService.client"].symbol_type == "property"
    assert symbols["DraftService.client"].is_exported is False
    assert symbols["DraftService.listDrafts"].is_exported is True


# ---------------------------------------------------------------------------
# Symbols in the fixture webapp
# ---------------------------------------------------------------------------


def test_draft_service_module_symbols(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`draftService.ts` yields the interface, its fields, the class and its members."""
    parsed = _parse_fixture(read_bytes, DRAFT_SERVICE)
    assert parsed.parse_errors == []
    assert parsed.language == "typescript"
    assert [s.qualified_name for s in parsed.symbols] == [
        "Draft",
        "Draft.id",
        "Draft.weightKg",
        "Draft.distanceKm",
        "DraftService",
        "DraftService.client",
        "DraftService.constructor",
        "DraftService.listDrafts",
        "DraftService.quote",
        "draftService",
    ]
    symbols = _symbols(parsed)
    assert symbols["DraftService.quote"].parent_qualified_name == "DraftService"
    assert symbols["DraftService.quote"].symbol_type == "method"
    assert symbols["DraftService.quote"].is_async is True
    assert symbols["DraftService.constructor"].is_async is False
    assert symbols["draftService"].symbol_type == "variable"


def test_api_client_records_class_inheritance(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`ApiClient extends BaseClient`, and the abstract base is still a class symbol."""
    parsed = _parse_fixture(read_bytes, API_CLIENT)
    assert [(i.child_qualified_name, i.base_name, i.kind) for i in parsed.inheritance] == [
        ("ApiClient", "BaseClient", "extends")
    ]
    symbols = _symbols(parsed)
    assert symbols["BaseClient"].symbol_type == "class"
    assert symbols["BaseClient"].signature == "abstract class BaseClient"
    assert symbols["ApiClient.request"].is_async is True
    assert symbols["ApiClient.request"].parent_qualified_name == "ApiClient"


def test_routes_module_exports_router_and_mount_function(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`routes.ts` exports exactly the router const and `mountRoutes`."""
    parsed = _parse_fixture(read_bytes, SERVER_ROUTES)
    assert [s.qualified_name for s in parsed.symbols if s.is_exported] == [
        "router",
        "mountRoutes",
    ]
    symbols = _symbols(parsed)
    assert symbols["router"].symbol_type == "variable"
    assert symbols["router"].signature == "const router = express.Router()"
    assert symbols["mountRoutes"].symbol_type == "function"
    assert symbols["mountRoutes"].parameters == ["app: express.Application"]
    assert symbols["mountRoutes"].return_type == "void"
    assert symbols["service"].is_exported is False


def test_react_function_components_are_marked(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """A PascalCase function returning JSX gets the synthetic ``react-component`` marker."""
    card = _symbols(_parse_fixture(read_bytes, DRAFT_CARD))
    listing = _symbols(_parse_fixture(read_bytes, DRAFT_LIST))
    assert card["DraftCard"].decorators == ["react-component"]
    assert listing["DraftList"].decorators == ["react-component"]
    # A camelCase helper in the same module is not a component.
    assert card["formatWeight"].decorators == []
    assert card["DraftCard"].symbol_type == "function"


def test_arrow_const_inside_a_component_is_scoped_to_it(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`const handleClick = () => ...` inside `DraftCard` is `DraftCard.handleClick`."""
    parsed = _parse_fixture(read_bytes, DRAFT_CARD)
    assert [s.qualified_name for s in parsed.symbols] == [
        "DraftCardProps",
        "DraftCardProps.draft",
        "DraftCardProps.onSelect",
        "formatWeight",
        "DraftCard",
        "DraftCard.handleClick",
    ]
    handler = _symbols(parsed)["DraftCard.handleClick"]
    assert handler.symbol_type == "function"
    assert handler.parent_qualified_name == "DraftCard"
    assert handler.is_exported is False
    assert handler.return_type == "void"


@pytest.mark.parametrize(
    ("path", "qualified_name", "signature", "return_type"),
    [
        (
            DRAFT_SERVICE,
            "DraftService.quote",
            "async quote(draft: Draft): Promise<number>",
            "Promise<number>",
        ),
        (
            DRAFT_SERVICE,
            "DraftService.listDrafts",
            "async listDrafts(): Promise<Draft[]>",
            "Promise<Draft[]>",
        ),
        (
            API_CLIENT,
            "BaseClient.request",
            "abstract request<T>(path: string, options: RequestOptions): Promise<T>",
            "Promise<T>",
        ),
        (
            API_CLIENT,
            "BaseClient.baseUrl",
            "protected readonly baseUrl: string",
            "string",
        ),
        (
            DRAFT_CARD,
            "DraftCard",
            "function DraftCard({ draft, onSelect }: DraftCardProps): React.ReactElement",
            "React.ReactElement",
        ),
    ],
)
def test_type_annotations_survive_in_the_signature(
    require_tree_sitter: None,
    read_bytes: Callable[[str], bytes],
    path: str,
    qualified_name: str,
    signature: str,
    return_type: str,
) -> None:
    """Generics, accessibility modifiers and return annotations are kept verbatim."""
    symbol = _symbols(_parse_fixture(read_bytes, path))[qualified_name]
    assert symbol.signature == signature
    assert symbol.return_type == return_type


# ---------------------------------------------------------------------------
# TSX specifics
# ---------------------------------------------------------------------------


def test_jsx_usage_of_another_component_is_a_call(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`DraftList` rendering `<DraftCard ... />` is recorded as a CALLS edge.

    This is what makes frontend impact analysis work: a component's consumers are found
    exactly like a function's callers.
    """
    parsed = _parse_fixture(read_bytes, DRAFT_LIST)
    usages = [call for call in parsed.calls if call.callee == "DraftCard"]
    assert len(usages) == 1
    usage = usages[0]
    assert usage.receiver is None
    assert usage.enclosing_qualified_name == "DraftList"
    assert usage.is_method is False
    assert usage.line == 31
    # Three JSX attributes: key, draft, onSelect.
    assert usage.argument_count == 3


def test_host_elements_are_not_recorded_as_calls(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """Lowercase tags are DOM elements, not repository symbols."""
    card = _parse_fixture(read_bytes, DRAFT_CARD)
    listing = _parse_fixture(read_bytes, DRAFT_LIST)
    callees = {call.callee for call in card.calls} | {call.callee for call in listing.calls}
    assert callees.isdisjoint({"article", "section", "div", "h3", "p"})
    assert callees == {
        "toFixed",
        "onSelect",
        "formatWeight",
        "useState",
        "useEffect",
        "then",
        "listDrafts",
        "setDrafts",
        "map",
        "DraftCard",
    }


def test_namespaced_jsx_tag_keeps_its_receiver(require_tree_sitter: None) -> None:
    """`<Icons.Star />` records callee ``Star`` with receiver ``Icons``."""
    parsed = _parse(
        'import * as Icons from "./icons";\n'
        'import { Panel } from "./panel";\n'
        "\n"
        "export function Page() {\n"
        "  return (\n"
        "    <Panel>\n"
        "      <Icons.Star size={2} />\n"
        '      <div className="x" />\n'
        "    </Panel>\n"
        "  );\n"
        "}\n",
        "src/Page.tsx",
    )
    assert ("Star", "Icons", "Page") in _call_keys(parsed)
    assert ("Panel", None, "Page") in _call_keys(parsed)
    assert "div" not in {call.callee for call in parsed.calls}


def test_method_call_records_receiver_and_enclosing_symbol(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`this.client.request(...)` inside a method keeps both ends of the edge."""
    parsed = _parse_fixture(read_bytes, DRAFT_SERVICE)
    assert ("request", "this.client", "DraftService.listDrafts") in _call_keys(parsed)
    assert ("createClient", None, "DraftService.constructor") in _call_keys(parsed)
    assert ("DraftService", None, None) in _call_keys(parsed)


def test_vitest_spec_is_flagged_as_test_code(
    require_tree_sitter: None, read_bytes: Callable[[str], bytes]
) -> None:
    """`DraftCard.test.tsx` is test code, and its `describe` bodies declare no symbols."""
    parsed = _parse_fixture(read_bytes, CARD_SPEC)
    assert parsed.language == "tsx"
    assert parsed.is_test is True
    assert parsed.symbols == []
    assert set(_imports(parsed)) == {
        "@testing-library/react",
        "vitest",
        "../components/DraftCard",
    }
    assert ("DraftCard", None, None) in _call_keys(parsed)


def test_jest_globals_alone_mark_a_file_as_test_code(require_tree_sitter: None) -> None:
    """Injected globals are enough: no test framework has to be imported."""
    parsed = _parse(
        'describe("thing", () => {\n  it("works", () => {});\n});\n',
        "src/thing.spec.js",
    )
    assert parsed.is_test is True


# ---------------------------------------------------------------------------
# Defensive behaviour — a bad file must never abort a scan
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("src/Broken.tsx", "export function Broken({ a }: Props {\n  return <div>{a}\n"),
        ("src/broken.ts", "export class Oops { method(: void {} }\n"),
        ("src/broken.js", "function f( { return\n"),
    ],
)
def test_broken_source_reports_parse_errors_without_raising(
    require_tree_sitter: None, path: str, source: str
) -> None:
    """A syntactically broken file still yields a ParsedFile carrying the failure."""
    parsed = _parse(source, path)
    assert isinstance(parsed, ParsedFile)
    assert parsed.parse_errors
    assert any("error" in message.lower() for message in parsed.parse_errors)
    assert parsed.path == path
    assert parsed.content_hash


@pytest.mark.parametrize("path", ["src/empty.ts", "src/Empty.tsx", "src/empty.js"])
def test_empty_source_is_safe(require_tree_sitter: None, path: str) -> None:
    """An empty file parses to an empty, error-free ParsedFile."""
    parsed = _parse("", path)
    assert parsed.symbols == []
    assert parsed.imports == []
    assert parsed.calls == []
    assert parsed.parse_errors == []
    assert parsed.size_bytes == 0


def test_windows_paths_are_normalised(require_tree_sitter: None) -> None:
    """A Windows path on the parse call becomes a repo-relative POSIX path."""
    parsed = _parse("export const value = 1;\n", "webapp\\src\\value.ts", language="typescript")
    assert parsed.path == "webapp/src/value.ts"
