export const meta = {
  name: 'codelens-analyzer-engine',
  description: 'CodeLens AI phase 2: tree-sitter parsers, extractors, resolvers, dependency graph, git, metrics, static analysis',
  phases: [
    { title: 'Parser core' },
    { title: 'Language + graph' },
    { title: 'Support engines' },
  ],
}

const ROOT = 'C:/Users/abhis/Desktop/project/codeLens'
const PKG = ROOT + '/analyzer/codelens_analyzer'

const PREAMBLE = `You are building the **code-intelligence engine** of CodeLens AI — a GitHub App that
analyses Pull Requests for bugs, dependency risk and missing tests. This engine is the
product's moat: deterministic static analysis first, AI second.

Repository root: ${ROOT}
Analyzer package: ${PKG}   (importable as \`codelens_analyzer\`, standalone, must NOT import
anything from the backend \`app.*\` package)

BEFORE WRITING ANY CODE you MUST read:
  1. ${ROOT}/docs/engineering/build-contract.md  — NORMATIVE (see especially section 10).
  2. ${PKG}/models.py      — the dataclasses you must produce/consume. Field names are fixed.
  3. ${PKG}/languages.py   — language detection helpers already written.

HARD RULES
- Write ONLY the files assigned to you. Other agents are writing sibling modules right now.
- COMPLETE, WORKING code. No TODOs, no placeholder bodies, no \`pass\` stubs.
- Python must run on **3.11 and 3.12**. No PEP 695 syntax, no \`typing.override\`.
  \`from __future__ import annotations\` as the first statement of every module.
- Full type hints, docstrings on public API, line length <= 100.
- NEVER execute analysed repository code. Parse only.
- Be defensive: a malformed/unsupported source file must produce a ParsedFile with
  \`parse_errors\` populated, never an exception that aborts a whole repository scan.
- Every module gets a \`logger = logging.getLogger(__name__)\` (stdlib logging here — the
  analyzer is standalone and must not depend on structlog).

SHARED PARSER API (already defined by the parser-core agent in ${PKG}/parsers/base.py —
code against it exactly):

    TS_LANGUAGE_NAMES: dict[str, str]          # "python"->"python", "javascript"->"javascript",
                                               # "jsx"->"javascript", "typescript"->"typescript",
                                               # "tsx"->"tsx"
    def get_ts_language(name: str) -> Any | None      # cached tree_sitter.Language, version-compat
    def get_ts_parser(name: str) -> Any | None        # cached tree_sitter.Parser
    def node_text(node, source: bytes) -> str
    def node_span(node) -> SourceSpan                 # from codelens_analyzer.models
    def walk(node, *, skip_types: frozenset[str] | None = None) -> Iterator[Any]
    def named_children(node) -> list[Any]
    def children_of_type(node, *types: str) -> list[Any]
    def first_child_of_type(node, *types: str) -> Any | None
    def field(node, name: str) -> Any | None          # node.child_by_field_name
    def ancestors(node) -> Iterator[Any]
    def run_query(language_name: str, query_source: str, root) -> list[tuple[str, Any]]

    @dataclass class ParseOutput:
        file: ParsedFile
        tree: Any | None          # tree_sitter.Tree, may be None if tree-sitter unavailable
        source: bytes
        language: str

    class LanguageParser(ABC):
        language: str                       # class attribute, e.g. "python"
        ts_language: str                    # tree-sitter grammar name
        def parse(self, source: bytes, path: str) -> ParsedFile          # concrete, calls parse_detailed
        def parse_detailed(self, source: bytes, path: str) -> ParseOutput  # concrete: builds tree, calls _extract
        @abstractmethod
        def _extract(self, tree, source: bytes, path: str) -> ParsedFile

Return a plain-text list of absolute file paths you created plus notes for downstream agents.`

phase('Parser core')

const parserCore = await agent(`${PREAMBLE}

YOUR ASSIGNMENT: the tree-sitter foundation. Everything else in this phase depends on you,
so implement the SHARED PARSER API above exactly as specified.

Create:
- ${PKG}/parsers/__init__.py     (re-export LanguageParser, ParseOutput, get_parser,
                                  SUPPORTED_LANGUAGES, and the node helpers)
- ${PKG}/parsers/base.py
- ${PKG}/parsers/registry.py

base.py requirements:
- tree-sitter version-compat shim. The installed version is tree-sitter==0.23.2 and I have
  EMPIRICALLY VERIFIED the following API in this exact environment — treat these as facts,
  and add the older fallbacks only inside try/except for forward/backward safety:

      import tree_sitter_python as tsp            # .language()
      import tree_sitter_javascript as tsj        # .language()
      import tree_sitter_typescript as tst        # .language_typescript() and .language_tsx()
                                                  #  <-- NOTE: no plain .language() on tst
      from tree_sitter import Language, Parser, Query
      L = Language(tsp.language())                # WORKS (single-arg form)
      p = Parser(L)                               # WORKS (constructor takes the language)
      tree = p.parse(b"...")
      root = tree.root_node
      root.has_error                              # a bool PROPERTY, not a method
      node.text                                   # BYTES, not str
      node.child_by_field_name("name")            # returns Node | None
      q = Query(L, "(function_definition name: (identifier) @fn)")
      q.captures(root)   # returns dict[str, list[Node]]   <-- 0.23 shape
      #  tree_sitter.QueryCursor does NOT exist in 0.23.2 -- do not import it at module
      #  level; guard any use behind a try/ImportError.
      tree.walk()                                 # TreeCursor available

  Fallbacks to keep inside try/except: \`Language(mod.language(), "python")\` (two-arg),
  \`p = Parser(); p.language = L\`, \`p.set_language(L)\`, and a \`q.captures()\` result that
  is a \`list[tuple[Node, str]]\` (older shape) — normalise both to
  \`list[tuple[capture_name, node]]\`.
  Do NOT rely on \`tree_sitter.__version__\` — it is not present in 0.23.2.
  Cache with functools.lru_cache. If a grammar package is not importable, log a warning
  ONCE and return None — callers must degrade, not crash.
- \`node_span(node) -> SourceSpan\` converts tree-sitter 0-based rows to 1-based
  start_line/end_line (this 1-based convention is used everywhere downstream: DB,
  GitHub comments, Monaco).
- \`walk\` is an iterative pre-order traversal using a TreeCursor when available, falling
  back to an explicit stack; \`skip_types\` prunes whole subtrees (used to avoid descending
  into nested function bodies).
- \`run_query\` compiles and caches queries per (language, query_source); handle both the
  0.23 \`QueryCursor\`/\`query.captures()\` shapes — in 0.23 \`captures()\` returns
  \`dict[str, list[Node]]\`, in older versions \`list[tuple[Node, str]]\`. Normalise to
  \`list[tuple[capture_name, node]]\`.
- \`LanguageParser.parse_detailed\` must: guard \`len(source) > MAX_SOURCE_BYTES\`
  (2 MiB, module constant) by returning an empty ParsedFile with a parse_errors note;
  decode defensively (utf-8 with errors="replace"); compute content_hash via
  \`codelens_analyzer.models.content_hash\`; compute loc as the number of non-empty lines;
  set \`is_test\` from \`languages.is_test_path\`; wrap \`_extract\` in try/except so an
  extraction bug degrades to a partial ParsedFile with the traceback summary appended to
  parse_errors; and record a parse_errors entry when \`tree.root_node.has_error\` is true
  (include the first 5 ERROR node positions).
- Add \`def has_tree_sitter() -> bool\` and \`def missing_grammars() -> list[str]\`.

registry.py requirements:
- \`SUPPORTED_LANGUAGES: frozenset[str]\` = {"python","javascript","typescript","tsx","jsx"}
- \`get_parser(language: str) -> LanguageParser | None\` — lazily imports and caches the
  concrete parser classes (PythonParser, JavaScriptParser, TypeScriptParser) so that a
  missing grammar for one language never breaks the others. "jsx" maps to
  JavaScriptParser, "tsx" maps to TypeScriptParser(tsx=True).
- \`parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile | None\`
  convenience that detects the language when not given.
- \`register_parser(language, cls)\` for extensibility.`,
  { label: 'parsers/base', phase: 'Parser core' })

phase('Language + graph')

const pyParser = agent(`${PREAMBLE}

The parser core is written. Here is what it produced (for reference):
${String(parserCore).slice(0, 4000)}

YOUR ASSIGNMENT: the Python language parser. Create ONLY:
- ${PKG}/parsers/python_parser.py    (class PythonParser(LanguageParser), language="python")

It must produce a fully populated ParsedFile from a tree-sitter Python tree:

SYMBOLS (ParsedSymbol) — extract:
- module-level and nested \`function_definition\` -> symbol_type "function"; when the
  enclosing scope is a class -> "method".
- \`class_definition\` -> "class".
- \`decorated_definition\` — unwrap to the inner def/class, and record decorator source
  strings (without the leading @) in \`decorators\`.
- assignments at module or class level -> "constant" if the name is UPPER_SNAKE, else
  "variable". Include \`x: int = 5\` annotated assignments. Skip assignments inside
  function bodies.
- \`TypeAlias\` / \`X = TypeVar(...)\` -> "type_alias".
- classes inheriting from \`Enum\`/\`IntEnum\`/\`StrEnum\` -> "enum".
- \`@property\` decorated methods -> "property".

For every symbol set: name, qualified_name, span, language="python", signature,
parent_qualified_name, docstring, decorators, parameters, return_type, is_exported,
is_async, is_test, body_fingerprint.
- \`qualified_name\` = dotted path within the file, e.g. "MyClass.my_method",
  "outer.inner". Module prefix is NOT included (the resolver adds file context).
- \`signature\` = the source text of the def line(s) up to and including the return
  annotation, whitespace-normalised to a single line, e.g.
  "def calculate_draft(vessel: Vessel, season: str = 'summer') -> float".
- \`parameters\` = list of parameter source strings in order, EXCLUDING self/cls for
  methods but including *args/**kwargs, defaults and annotations.
- \`return_type\` = text of the \`return_type\` field if present.
- \`docstring\` = the first string literal in the body, dedented, max 1000 chars.
- \`is_exported\` = not name.startswith("_") — unless the module defines \`__all__\`, in
  which case membership in \`__all__\` wins.
- \`is_async\` = the def is an \`async def\`.
- \`is_test\` = file is a test path (already on ParsedFile) AND (name startswith "test_"
  or the class name startswith "Test"), or the symbol is decorated with pytest markers.
- \`body_fingerprint\` = sha256 hex (use models.content_hash) of the symbol's body source
  with all whitespace runs collapsed and comments+docstring stripped. This is what lets
  the diff engine tell "signature changed" from "body changed" from "formatting only".

IMPORTS (ParsedImport) — handle \`import a.b.c\`, \`import a.b as c\`,
\`from .x import y as z\`, \`from ..pkg import (a, b)\`, \`from x import *\`.
Set module, names [(imported_name, alias|None)], alias, is_relative, level (number of
leading dots), line, raw (source text), is_type_only=True when the import is inside an
\`if TYPE_CHECKING:\` block.

CALLS (ParsedCall) — every \`call\` node. Set:
- \`callee\`: the rightmost identifier of the function expression
  (\`self.svc.calculate(x)\` -> "calculate"; \`mod.fn()\` -> "fn"; \`fn()\` -> "fn").
- \`receiver\`: the dotted prefix ("self.svc", "mod") or None.
- \`enclosing_qualified_name\`: the qualified_name of the innermost enclosing function/
  method/class, or None for module level.
- \`line\`, \`argument_count\`, \`is_method\` (True when receiver is not None).
Also treat class instantiation \`Foo()\` as a call (callee "Foo").
Skip calls to builtins listed in a module-level \`PYTHON_BUILTINS\` frozenset (print, len,
range, isinstance, ...) to keep the graph signal-dense — but keep the set small and
documented.

INHERITANCE (ParsedInheritance) — for each class, one entry per base in the argument list
(skip keyword args like metaclass=). kind="extends"; for bases named \`Protocol\`,
\`ABC\` or ending in "Interface"/"Protocol", use kind="implements".

Performance: single traversal where practical; build a scope stack rather than re-walking
ancestors per node. A 3000-line file must parse in well under 200 ms.`,
  { label: 'parsers/python', phase: 'Language + graph' })

const jsParser = agent(`${PREAMBLE}

The parser core is written. Here is what it produced (for reference):
${String(parserCore).slice(0, 4000)}

YOUR ASSIGNMENT: the JavaScript and TypeScript parsers. Create ONLY:
- ${PKG}/parsers/javascript_parser.py   (class JavaScriptParser(LanguageParser),
                                          language="javascript", ts_language="javascript")
- ${PKG}/parsers/typescript_parser.py   (class TypeScriptParser(JavaScriptParser),
                                          __init__(self, tsx: bool = False),
                                          language "typescript" / "tsx",
                                          ts_language "typescript" / "tsx")

TypeScriptParser subclasses JavaScriptParser and ADDS the TS-only node kinds; it must not
duplicate the shared logic.

SYMBOLS — JavaScript:
- \`function_declaration\`, \`generator_function_declaration\` -> "function"
- \`class_declaration\` -> "class"; \`method_definition\` -> "method"; get/set accessors
  -> "property"
- \`lexical_declaration\`/\`variable_declaration\` whose initialiser is an
  \`arrow_function\` or \`function_expression\` -> "function" (this is the dominant style
  in modern JS/TS — do not miss it)
- other top-level const/let/var -> "constant" if UPPER_SNAKE or a frozen literal, else
  "variable"
- \`export_statement\` wrappers: unwrap, and mark the inner symbol \`is_exported=True\`;
  handle \`export default\`, \`export const\`, \`export { a, b as c }\` (re-exports set
  is_exported on the already-collected symbol), \`export * from\`
- React components: a function/arrow whose name is PascalCase and which returns JSX
  -> keep symbol_type "function" but add "react-component" to \`decorators\` so the UI can
  badge it. Detect JSX by the presence of a jsx_element/jsx_self_closing_element node in
  the body.
- class field arrow functions -> "method"

SYMBOLS — TypeScript additions:
- \`interface_declaration\` -> "interface"
- \`type_alias_declaration\` -> "type_alias"
- \`enum_declaration\` -> "enum"
- \`abstract_class_declaration\` -> "class"
- \`ambient_declaration\` / \`declare\` -> still emit, mark is_exported appropriately
- decorators (\`@Injectable()\`, \`@Controller('/x')\`, \`@Get(':id')\`) recorded in
  \`decorators\` — NestJS endpoint detection depends on this
- parameter properties in constructors (\`constructor(private readonly svc: Svc)\`) emit
  "property" symbols on the class
- generics in signature text must be preserved

For every symbol: name, qualified_name (dotted within file, e.g. "UserService.findAll"),
span, signature (normalised single line, including generics and return type),
parent_qualified_name, docstring (leading JSDoc \`/** ... */\` comment, cleaned of
leading \`*\`), decorators, parameters, return_type, is_exported, is_async, is_test,
body_fingerprint (same normalisation rule as the Python parser: whitespace collapsed,
comments stripped, sha256 via models.content_hash).

IMPORTS:
- \`import x from "m"\` -> names [("default","x")]
- \`import { a, b as c } from "m"\` -> names [("a",None),("b","c")]
- \`import * as ns from "m"\` -> names [("*","ns")]
- \`import "m"\` side-effect import -> names []
- \`import type { T } from "m"\` and \`import { type T }\` -> is_type_only=True
- \`export { a } from "m"\` and \`export * from "m"\` -> record as an import with
  raw prefixed "export"
- CommonJS \`const x = require("m")\` and \`const { a } = require("m")\`
- dynamic \`import("m")\` when the argument is a string literal
- \`is_relative\` = module starts with "." ; \`level\` = count of leading "../" (0 for "./")

CALLS: every \`call_expression\` and \`new_expression\`. Same field semantics as the Python
parser (callee = rightmost identifier, receiver = dotted/member prefix,
enclosing_qualified_name, line, argument_count, is_method). Include
\`this.method()\`, \`obj?.method?.()\` (optional chaining), and tagged templates. Skip a
small documented \`JS_BUILTINS\` set (console.*, JSON.*, Math.*, Object.*, Array.*,
Promise.*, setTimeout, require).

INHERITANCE: \`class A extends B\` -> kind "extends";
\`class A implements I1, I2\` (TS) -> one "implements" entry per interface;
\`interface A extends B, C\` -> "extends" entries.

JSX/TSX: parse .jsx and .tsx correctly. JSX element usage of a PascalCase component
(\`<UserCard />\`) must be emitted as a ParsedCall with callee "UserCard",
is_method=False — this is how the frontend-impact feature finds React consumers of a
changed component. Document that clearly in a comment.`,
  { label: 'parsers/js-ts', phase: 'Language + graph' })

const graph = agent(`${PREAMBLE}

YOUR ASSIGNMENT: the dependency graph engine — the core intelligence layer. Create ONLY:
- ${PKG}/graph/__init__.py
- ${PKG}/graph/model.py
- ${PKG}/graph/builder.py
- ${PKG}/graph/traversal.py
- ${PKG}/graph/cycle_detection.py
- ${PKG}/graph/metrics.py

model.py:
- \`@dataclass(slots=True) class GraphNode\`: id, kind ("symbol"|"file"|"external"),
  name, qualified_name, file_path, symbol_type, language, is_test, is_exported,
  loc, complexity, line (start_line), attrs: dict.
- \`@dataclass(slots=True) class GraphEdge\`: id, source, target, type, confidence,
  line, resolved, attrs: dict.
- \`class DependencyGraph\` wrapping a \`networkx.MultiDiGraph\`. Public API:
  add_node(GraphNode), add_edge(GraphEdge), get_node(id), has_node(id), nodes(),
  edges(), out_edges(id, types=None), in_edges(id, types=None),
  successors(id, types=None), predecessors(id, types=None),
  node_count, edge_count, subgraph(node_ids) -> DependencyGraph,
  filter_edges(types) -> DependencyGraph,
  to_dict() / from_dict() (JSON-round-trippable),
  \`__contains__\`, \`__len__\`.
  Edge direction convention — DOCUMENT IT PROMINENTLY AT THE TOP OF THE FILE:
  an edge goes **from the dependent to the dependency** (caller -> callee,
  importer -> imported, subclass -> superclass). Therefore "who is affected if I change
  X" = the **predecessors** of X (reverse traversal), and "what does X rely on" =
  successors. Every downstream module and the backend API depend on this convention.
- Node ids use \`codelens_analyzer.models.node_id\` / \`file_node_id\`.

builder.py:
- \`build_graph(files: list[ParsedFile], resolutions: dict[str, Resolution] | None = None,
   *, include_file_nodes: bool = True) -> DependencyGraph\`
  where \`resolutions\` is keyed by a call/import key produced by the resolver.
- Adds a node per symbol and (optionally) per file; DEFINES edges file -> symbol;
  CALLS edges from the enclosing symbol node to the resolved target symbol node;
  IMPORTS edges file -> imported file (and symbol-level when the imported name resolves
  to a symbol); EXTENDS/IMPLEMENTS from ParsedInheritance; EXPOSES from endpoint symbols
  to their handler; USES for unresolved-but-named references.
- Unresolved targets: create an "external" node id \`external::<module_or_name>\` and set
  edge.resolved=False, confidence from the resolution. Never drop the edge — the backend
  stores unresolved edges with \`target_name\`.
- Deduplicate identical (source,target,type) edges, keeping the max confidence and the
  first line.
- Also expose \`build_graph_from_records(nodes: list[dict], edges: list[dict])\` so the
  backend can rebuild a graph straight from database rows without re-parsing. This is
  important — the API uses it.

traversal.py:
- \`@dataclass(slots=True) class TraversalHit\`: node_id, node, depth, path (list[str]),
  edge_types (list[str]).
- \`bfs_dependents(graph, roots, max_depth=5, types=None, limit=2000) -> list[TraversalHit]\`
  (reverse direction — predecessors), \`bfs_dependencies(...)\` (forward).
  Both: multi-root, visited-set, deterministic ordering (sort by depth then node id),
  respect \`limit\` and report truncation via a returned flag —
  actually return \`TraversalResult(hits, truncated, max_depth_reached)\`.
- \`shortest_path(graph, src, dst)\`, \`all_simple_paths(graph, src, dst, cutoff)\`,
  \`impacted_subgraph(graph, roots, max_depth)\` -> DependencyGraph,
  \`reachable_files(graph, roots, direction)\` -> set[str],
  \`transitive_closure_size(graph, root, direction, max_depth)\`.

cycle_detection.py:
- \`find_cycles(graph, *, limit=50, max_length=12, types=("calls","imports"))
   -> list[list[str]]\` using networkx.simple_cycles on the filtered subgraph, with a
  guard against combinatorial explosion (bounded generator consumption).
- \`find_import_cycles(graph)\` operating on file nodes only — the practically useful one.
- \`nodes_in_cycles(graph)\` -> set[str]; \`cycle_report(graph)\` -> a summary dataclass.

metrics.py:
- \`fan_in_out(graph) -> dict[str, tuple[int,int]]\`
- \`instability(fan_in, fan_out) -> float\`  (fan_out / (fan_in + fan_out), 0 when both 0)
- \`centrality(graph, *, kind="betweenness", k=None) -> dict[str, float]\` — use an
  approximate betweenness (k-sample) when the graph exceeds 2000 nodes, and always fall
  back to degree centrality on error/timeout.
- \`pagerank(graph)\`, \`hub_nodes(graph, top=20)\`,
  \`graph_stats(graph) -> dict\` (nodes, edges, by type, density, avg degree, components,
  max depth estimate, cycle count).
- \`coupling_between_files(graph) -> dict[tuple[str,str], int]\`.`,
  { label: 'graph', phase: 'Language + graph' })

const resolver = agent(`${PREAMBLE}

YOUR ASSIGNMENT: symbol/import/call resolution — turning textual references into graph
edges. This is the hardest correctness problem in the analyzer; precision matters more
than recall, and every resolution carries a confidence score.

Create ONLY:
- ${PKG}/resolver/__init__.py
- ${PKG}/resolver/symbol_index.py
- ${PKG}/resolver/import_resolver.py
- ${PKG}/resolver/call_resolver.py

symbol_index.py:
- \`class SymbolIndex\` built from \`list[ParsedFile]\`. Indices:
    by_file: dict[str, list[ParsedSymbol]]
    by_qualified: dict[tuple[str, str], ParsedSymbol]      # (file_path, qualified_name)
    by_name: dict[str, list[tuple[str, ParsedSymbol]]]     # bare name -> [(file, symbol)]
    exported_by_file: dict[str, dict[str, ParsedSymbol]]   # file -> exported name -> symbol
    classes_by_name, functions_by_name
- Methods: \`lookup(file_path, qualified_name)\`, \`lookup_exported(file_path, name)\`,
  \`candidates(name) -> list[tuple[str, ParsedSymbol]]\`,
  \`unique_candidate(name) -> tuple[str, ParsedSymbol] | None\`,
  \`methods_of(file_path, class_name)\`, \`stats()\`.

import_resolver.py:
- \`class ImportResolver(files: Iterable[str], *, roots: Sequence[str] | None = None,
   tsconfig_paths: dict[str, list[str]] | None = None,
   package_roots: Sequence[str] | None = None)\`
  where \`files\` is every repo-relative path in the repository.
- \`resolve(imp: ParsedImport, from_path: str, language: str) -> Resolution | None\`
  returning \`Resolution(target_qualified_name="", target_path=<repo-relative file>,
  confidence, strategy)\`.
- Python strategy: relative imports resolved against the importing file's package
  directory honouring \`level\`; absolute imports tried against every detected source root
  (repo root, \`src/\`, \`backend/\`, \`app/\`, any directory containing \`__init__.py\`
  chains, plus directories named in \`pyproject.toml\`/\`setup.cfg\` packages if present);
  try \`<mod>.py\` then \`<mod>/__init__.py\`. Stdlib and third-party modules resolve to
  None with strategy "external" — detect stdlib via \`sys.stdlib_module_names\`.
- JS/TS strategy: relative specifiers resolved with the full extension-resolution ladder
  (.ts, .tsx, .js, .jsx, .mjs, .cjs, then /index.<ext>), honouring an existing extension
  and stripping a trailing \`.js\` when a \`.ts\` sibling exists (TS ESM convention);
  bare specifiers checked against tsconfig \`paths\` and \`baseUrl\` aliases and common
  conventions (\`@/\` -> src/), otherwise external (node_modules).
- \`load_tsconfig_paths(root: Path) -> dict\` reading tsconfig.json / jsconfig.json,
  tolerating JSON with comments and trailing commas (write a small tolerant reader —
  do NOT add a json5 dependency).
- \`build_file_import_graph(files: list[ParsedFile], resolver) -> dict[str, set[str]]\`.
- Cache resolutions; the resolver is called tens of thousands of times.

call_resolver.py:
- \`class CallResolver(index: SymbolIndex, import_resolver: ImportResolver,
   files: dict[str, ParsedFile])\`
- \`resolve(call: ParsedCall, from_path: str, language: str) -> Resolution\`
  (return \`Resolution.unresolved(strategy=...)\` rather than None — that classmethod
  already exists in models.py). NOTE: \`models.Resolution\` documents a strategy
  vocabulary ("exact", "import_alias", "relative_import", "same_file", "unique_name",
  "heuristic", "unresolved"). Use THOSE names where they map cleanly and add your extra
  ones alongside; keep every strategy string in a module-level
  \`STRATEGY_CONFIDENCE: dict[str, float]\` table so the values are auditable.
  Ordered strategies, each with a fixed confidence (document the table in a docstring):
    1.0  "local"          — a symbol with that qualified_name in the same file, in scope
                            (enclosing class first, then module level)
    0.95 "imported-name"  — the callee was imported by name from a file we resolved, and
                            that file exports it
    0.9  "self-method"    — receiver is \`self\`/\`this\` and the enclosing class defines
                            the method (walk EXTENDS chain within the repo)
    0.85 "module-attr"    — receiver matches an imported module alias and the target file
                            exports the callee
    0.8  "instantiation"  — callee is a known class name resolved as above
    0.6  "unique-global"  — exactly one symbol with that bare name exists in the whole
                            repository
    0.35 "ambiguous"      — several candidates: pick none, but return the candidate list
                            in \`Resolution.strategy\` metadata; the graph records the edge
                            as unresolved with target_name set
    None "external"       — resolves to an import we classified as external
- Track a simple per-file local-variable -> class-name map from assignments like
  \`svc = UserService()\` / \`const svc = new UserService()\` so that \`svc.method()\`
  resolves to \`UserService.method\` at confidence 0.75, strategy "inferred-receiver".
  Keep it strictly intra-file — no cross-file type inference.
- \`resolve_all(files) -> tuple[dict[str, Resolution], ResolverStats]\` where the dict key
  is \`f"{from_path}::{enclosing or '<module>'}::{callee}::{line}"\`, and ResolverStats
  reports counts per strategy plus the overall resolution rate. Log the rate — it is a
  key quality metric for the whole product.`,
  { label: 'resolver', phase: 'Language + graph' })

phase('Support engines')

const extractors = agent(`${PREAMBLE}

YOUR ASSIGNMENT: cross-language post-processing extractors. These operate on an already
parsed \`ParsedFile\` (never on tree-sitter nodes), so you do not depend on the parser
agents' internals.

Create ONLY:
- ${PKG}/extractors/__init__.py
- ${PKG}/extractors/symbols.py
- ${PKG}/extractors/imports.py
- ${PKG}/extractors/calls.py
- ${PKG}/extractors/endpoints.py
- ${PKG}/extractors/tests.py

symbols.py:
- \`qualified_name(parts: Sequence[str]) -> str\` (dot join, filtering empties)
- \`module_path_for(file_path: str) -> str\` (repo path -> dotted module for Python,
  posix path without extension for JS/TS)
- \`normalize_signature(text: str) -> str\` (collapse whitespace, strip trailing colon/
  brace, cap at 300 chars)
- \`body_fingerprint(source: str, language: str) -> str\` — the canonical implementation:
  strip line/block comments for the language, strip string-literal contents (replace with
  \`""\`) so message tweaks do not read as logic changes, collapse all whitespace runs to a
  single space, lowercase nothing, then sha256 hex. Parsers may call this.
- \`signature_fingerprint(symbol: ParsedSymbol) -> str\` — hash of (name, ordered parameter
  names WITHOUT defaults, arity, return_type). Used to detect breaking changes.
- \`public_api_symbols(files) -> list[tuple[str, ParsedSymbol]]\`
- \`symbol_lookup_key(file_path, qualified_name) -> str\`

imports.py:
- \`ImportSpec\` dataclass (module, imported_name, alias, is_relative, level, line,
  is_type_only, raw, from_path)
- \`expand_imports(parsed: ParsedFile) -> list[ImportSpec]\` — one ImportSpec per imported
  *name* (so \`from a import b, c\` yields two), plus one for bare/namespace imports.
- \`imported_name_map(parsed) -> dict[str, ImportSpec]\` mapping the local binding name
  (alias or imported name) to its spec — the call resolver relies on this.
- \`external_dependencies(files) -> dict[str, int]\` — package name -> import count, with
  Python top-level module names and JS bare specifiers normalised (\`@scope/pkg/sub\` ->
  \`@scope/pkg\`, \`lodash/get\` -> \`lodash\`).

calls.py:
- \`call_key(from_path, call) -> str\` matching EXACTLY the resolver's key format:
  \`f"{from_path}::{call.enclosing_qualified_name or '<module>'}::{call.callee}::{call.line}"\`
- \`group_calls_by_enclosing(parsed) -> dict[str | None, list[ParsedCall]]\`
- \`call_counts(files) -> collections.Counter\`
- \`filter_noise(calls, *, language) -> list[ParsedCall]\` (drop 1-char callees, obvious
  builtins already filtered by parsers, and self-recursive noise)

endpoints.py — \`detect_endpoints(parsed: ParsedFile) -> list[ParsedEndpoint]\`.
Detect these frameworks from decorators/calls already captured on the ParsedFile:
- FastAPI/Starlette: decorators \`@app.get("/x")\`, \`@router.post("/x", ...)\`,
  \`@api_router.delete(...)\` — method from the decorator attribute, path from the first
  string argument. Also \`APIRouter(prefix="/y")\` at module level contributes a prefix
  (best-effort, record the prefix in the path when detectable).
- Flask: \`@app.route("/x", methods=["POST"])\` and \`@bp.route(...)\` — emit one endpoint
  per method, defaulting to GET.
- Django: \`path("x/", view)\` / \`re_path(...)\` calls inside a file whose path ends in
  \`urls.py\` — handler is the referenced view name.
- Express: \`app.get("/x", handler)\`, \`router.post(...)\`, \`app.use("/x", router)\`.
- NestJS: class decorator \`@Controller('users')\` combined with method decorators
  \`@Get(':id')\`, \`@Post()\`, \`@Put\`, \`@Patch\`, \`@Delete\` — join controller prefix
  and method path.
- Next.js app router: a file named \`route.ts\`/\`route.js\` under \`app/\` exporting
  \`GET\`/\`POST\`/... functions; path derived from the directory, with \`[id]\` segments
  rewritten to \`{id}\`.
Normalise: method uppercase, path with a single leading slash, no trailing slash (except
"/"), framework lowercase string. Set handler_qualified_name to the owning symbol.
Also provide \`normalize_path(p) -> str\` and \`endpoint_key(method, path) -> str\`.

tests.py:
- \`detect_test_symbols(parsed) -> list[ParsedSymbol]\`
- \`link_tests_to_targets(files: list[ParsedFile], index_lookup: Callable[[str],
   list[str]] | None = None) -> list[TestLink]\` producing TESTS links using, in order:
    1. imports: a test file importing symbol S and calling S -> confidence 0.9
    2. naming: \`test_calculate_draft\` -> \`calculate_draft\`; \`TestUserService\` ->
       \`UserService\`; \`user.service.spec.ts\` -> \`user.service.ts\` -> 0.8
    3. path mirroring: \`tests/services/test_draft.py\` <-> \`services/draft.py\`,
       \`__tests__/UserCard.test.tsx\` <-> \`UserCard.tsx\` -> 0.7
    4. direct calls from a test symbol to any repo symbol -> 0.85
- \`coverage_by_symbol(files, links) -> dict[str, list[TestLink]]\`
- \`untested_symbols(files, links, *, only_exported=True) -> list[tuple[str, ParsedSymbol]]\`
- \`test_framework_of(parsed) -> str | None\` (pytest, unittest, jest, vitest, mocha)`,
  { label: 'extractors', phase: 'Support engines' })

const gitEngine = agent(`${PREAMBLE}

YOUR ASSIGNMENT: the Git engine. Create ONLY:
- ${PKG}/git/__init__.py
- ${PKG}/git/repo.py
- ${PKG}/git/diff.py
- ${PKG}/git/history.py

Use GitPython (\`git\` package, pinned 3.1.43). Every subprocess/git call gets a timeout.
Never run repository hooks or build scripts: pass \`-c core.hooksPath=/dev/null\` and use
\`--no-verify\` style safety where applicable; clones must use \`--no-checkout\` +
explicit checkout or \`--filter=blob:none\` where helpful.

repo.py — \`class GitRepo\`:
- \`GitRepo.clone(url, dest: Path, *, token: str | None = None, depth: int | None = 1,
   branch: str | None = None, timeout: int = 300) -> GitRepo\`
  Token injection must build \`https://x-access-token:<token>@github.com/...\` and the
  token must NEVER appear in logs or exception messages — scrub it in a
  \`_scrub(msg)\` helper used on every raised error.
- \`GitRepo.open(path) -> GitRepo\`, \`.path\`, \`.head_sha\`, \`.current_branch\`
- \`.fetch_sha(sha, *, depth=None, timeout=...)\` — fetch a specific commit that a shallow
  clone lacks (\`git fetch origin <sha>\`), with a fallback to unshallowing.
- \`.ensure_commits(*shas)\` — make sure every sha is present, deepening as needed; this is
  what makes PR base/head diffs work on shallow clones.
- \`.checkout(sha, *, force=True)\`, \`.merge_base(a, b) -> str\`
- \`.list_files(sha=None) -> list[str]\` via \`git ls-tree -r --name-only\`
- \`.file_content(path, sha=None) -> bytes | None\` via \`git show\`
- \`.file_size(path, sha=None) -> int\`
- \`.commit_meta(sha) -> CommitMeta\` dataclass (sha, author_name, author_email,
  authored_at, committed_at, message, parents, is_merge)
- \`.remote_url\`, \`.total_commits()\`, \`.repo_size_bytes()\`
- \`.cleanup()\` and context-manager support; a module-level
  \`temporary_clone(url, **kw)\` contextmanager that always removes the directory
  (Windows-safe rmtree with an onerror chmod handler).

diff.py:
- \`diff(repo: GitRepo, base_sha: str, head_sha: str, *, merge_base: bool = True,
   max_files: int = 3000) -> DiffResult\`
  Use \`git diff --numstat --find-renames\` plus \`git diff --unified=0\` per file to get
  precise changed line numbers. When \`merge_base\` is True, diff against
  \`merge_base(base, head)\` — this is what GitHub shows for a PR and is essential for
  correctness when the base branch has advanced.
- \`parse_unified_patch(patch: str) -> tuple[set[int], set[int]]\` returning
  (added_lines_in_new_file, removed_lines_in_old_file) parsed from \`@@ -a,b +c,d @@\`
  hunk headers. Write this as a pure function and make it robust to \`\\ No newline\`,
  binary markers, and mode-change-only entries.
- \`changed_line_ranges(file_diff) -> list[tuple[int,int]]\` (contiguous run compression)
- \`symbols_touched(file_diff, symbols: list[ParsedSymbol]) -> list[ParsedSymbol]\`
  — a symbol is touched when its \`[start_line, end_line]\` intersects the added lines
  (for the head version) — document the old/new line-space subtlety clearly.
- \`classify_change(old: ParsedSymbol | None, new: ParsedSymbol | None) -> SymbolChange\`
  where \`@dataclass SymbolChange\` has: qualified_name, file_path, change_kind
  ("added"|"removed"|"signature_changed"|"body_changed"|"moved"|"unchanged"),
  old_signature, new_signature, added_parameters, removed_parameters,
  reordered_parameters (bool), return_type_changed (bool), is_breaking (bool),
  visibility_changed (bool).
  \`is_breaking\` = removed of an exported symbol, OR a required parameter added, OR a
  parameter removed/reordered, OR return type narrowed/changed, OR an exported symbol
  became private. THIS FUNCTION IS THE HEART OF THE PRODUCT'S SIGNATURE-CHANGE FINDING —
  make it precise and unit-testable, and give it a thorough docstring.
- \`diff_symbols(old_files: dict[str, ParsedFile], new_files: dict[str, ParsedFile],
   diff_result) -> list[SymbolChange]\` handling renames via FileDiff.old_path.

history.py (all functions take a GitRepo and are bounded by \`since_days\`/\`max_commits\`):
- \`file_churn(repo, *, since_days=90, max_commits=5000) -> dict[str, ChurnStats]\`
  ChurnStats(commits, insertions, deletions, authors: set[str], last_modified,
  first_seen). Implemented with ONE \`git log --numstat\` pass, not per-file calls.
- \`co_change(repo, *, since_days=180, min_support=3, max_commits=3000)
   -> list[CoChangePair]\` (path_a, path_b, together, support, confidence, lift)
  computed from commit file-sets; cap the pair explosion by ignoring commits touching
  more than 50 files.
- \`author_stats(repo, path=None, since_days=365) -> AuthorStats\`
  (authors, top_author, bus_factor, ownership: dict[str,float])
- \`commit_features(repo, sha) -> dict\` — the per-commit feature dict the ML package
  consumes (lines_added, lines_removed, files_changed, hour_of_day, is_weekend,
  entropy of the change distribution, author experience count, is_merge, message_length,
  looks_like_fix: bool).
- \`recent_fix_commits(repo, since_days=365) -> list[str]\` matching
  /\\b(fix|bug|hotfix|patch|revert|regression|broken)\\b/i.
- \`defect_density(repo, since_days=365) -> dict[str, int]\` — per-file count of fix
  commits touching it.
All history functions must gracefully return empty results on a shallow clone (detect
\`repo.is_shallow\`) and log a warning rather than raising.`,
  { label: 'git-engine', phase: 'Support engines' })

const metricsEngine = agent(`${PREAMBLE}

YOUR ASSIGNMENT: the metrics engine. Create ONLY:
- ${PKG}/metrics/__init__.py
- ${PKG}/metrics/loc.py
- ${PKG}/metrics/complexity.py
- ${PKG}/metrics/coupling.py
- ${PKG}/metrics/hotspots.py

loc.py:
- \`count_loc(source: str, language: str) -> LocCounts\` (from models). Correct
  comment handling per language: Python \`#\` and triple-quoted module/expression strings
  used as block comments; JS/TS \`//\` and \`/* */\` with a simple state machine that is
  string-literal aware (do not count \`"http://x"\` as a comment).
- \`loc_for_span(source: str, start_line: int, end_line: int) -> LocCounts\`
- \`comment_ratio(counts) -> float\`

complexity.py — operates on tree-sitter nodes, importing helpers from
\`codelens_analyzer.parsers.base\` (\`walk\`, \`node_text\`, \`named_children\`, \`field\`):
- \`DECISION_NODE_TYPES: dict[str, frozenset[str]]\` per language (python / javascript /
  typescript+tsx share the JS set): if_statement, elif_clause, while_statement,
  for_statement, for_in_statement, except_clause/catch_clause, case/switch_case,
  conditional_expression/ternary, boolean_operator/binary_expression with &&/||,
  assert_statement, comprehension \`if\` clauses, \`with\` is NOT a decision point.
- \`cyclomatic_complexity(node, language) -> int\` = 1 + decision points inside the node,
  NOT descending into nested function definitions (they get their own score).
- \`cognitive_complexity(node, language) -> int\` implementing the Sonar rules:
  +1 per break in linear flow, +nesting for nested structures, +1 per sequence of binary
  logical operators, no increment for the \`else\` of an if/else chain beyond +1,
  recursion +1. Document the deviations you make.
- \`max_nesting_depth(node, language) -> int\`
- \`count_parameters(symbol: ParsedSymbol) -> int\`
- \`halstead_volume(node, source, language) -> float\` (operators/operands approximation)
- \`maintainability_index(volume, cyclomatic, loc, comment_ratio) -> float\` — the
  standard 0..100 clamped SEI variant; document the formula.
- \`compute_symbol_metrics(output: "ParseOutput") -> dict[str, SymbolMetrics]\`
  keyed by **graph node id** (\`codelens_analyzer.models.node_id(file_path,
  qualified_name)\`), because \`RepositoryAnalysis.metrics\` is keyed that way and the
  facade merges per-file results without re-keying.
  Match tree nodes to symbols by \`start_byte\`; fall back to
  line-span containment. Fills cyclomatic, cognitive, loc, parameter_count,
  max_nesting_depth, maintainability_index; leaves fan_in/fan_out at 0 (the graph fills
  those). Must return an empty dict, not raise, when \`output.tree\` is None.
- \`complexity_grade(score: int) -> str\` -> "A".."F" with documented bands.

coupling.py:
- \`@dataclass CouplingMetrics\`: afferent (Ca), efferent (Ce), instability, abstractness,
  distance_from_main_sequence, fan_in, fan_out.
- \`coupling_metrics(graph) -> dict[str, CouplingMetrics]\` for symbol nodes,
  \`file_coupling(graph) -> dict[str, CouplingMetrics]\` aggregated per file.
- \`abstractness(file_symbols) -> float\` (abstract classes+interfaces / total types).
- \`god_objects(graph, *, min_fan_in=20) -> list[str]\`,
  \`unstable_dependencies(metrics) -> list[tuple[str,str]]\` (stable depending on unstable).

hotspots.py:
- \`@dataclass HotspotScore\`: path, score (0..100), complexity_component, churn_component,
  centrality_component, defect_component, rank, reasons: list[str].
- \`hotspot_score(*, complexity, churn, fan_in, defects, max_complexity, max_churn,
   max_fan_in, max_defects, weights=DEFAULT_HOTSPOT_WEIGHTS) -> float\`
  Min-max normalise each component to 0..1, apply weights
  (complexity .3, churn .3, centrality .25, defects .15), scale to 0..100.
  Use log1p normalisation for churn and fan_in so a single outlier does not flatten the
  distribution — document that choice.
- \`rank_hotspots(files_metrics, churn, coupling, defects, *, top=50) -> list[HotspotScore]\`
  populating human-readable \`reasons\` like "complexity 84 (top 5%)",
  "changed 31 times in 90 days", "27 dependents".
- \`hotspot_matrix(...)\` returning the (churn, complexity) scatter data the dashboard plots.`,
  { label: 'metrics-engine', phase: 'Support engines' })

const staticAnalysis = agent(`${PREAMBLE}

YOUR ASSIGNMENT: the static-analysis orchestration layer plus repository safety limits.
CodeLens does not reimplement linters; it normalises and correlates them.

Create ONLY:
- ${PKG}/static_analysis/__init__.py
- ${PKG}/static_analysis/base.py
- ${PKG}/static_analysis/normalizer.py
- ${PKG}/static_analysis/ruff_tool.py
- ${PKG}/static_analysis/mypy_tool.py
- ${PKG}/static_analysis/semgrep_tool.py
- ${PKG}/static_analysis/eslint_tool.py
- ${PKG}/static_analysis/npm_audit_tool.py
- ${PKG}/static_analysis/pip_audit_tool.py
- ${PKG}/static_analysis/runner.py
- ${PKG}/security/__init__.py
- ${PKG}/security/limits.py
- ${PKG}/security/redaction.py

base.py:
- \`@dataclass(slots=True) class ToolFinding\`: tool, rule_id, severity ("info".."critical"),
  category (a FindingCategory VALUE string from contract section 2), path, line, end_line,
  column, message, url, fingerprint, raw: dict.
- \`class StaticTool(ABC)\`: class attrs \`name\`, \`languages: frozenset[str]\`,
  \`binary: str\`, \`default_timeout: int\`;
  \`is_available(self) -> bool\` (cached shutil.which / \`python -m <tool> --version\`),
  \`version(self) -> str | None\`,
  \`build_command(self, root, paths) -> list[str]\` (abstract),
  \`parse_output(self, stdout, stderr, returncode, root) -> list[ToolFinding]\` (abstract),
  \`run(self, root: Path, paths: Sequence[str] | None = None, *, timeout=None)
   -> ToolRun\` (concrete) where \`@dataclass ToolRun\` = (tool, findings, available,
  duration_ms, returncode, error, skipped_reason, files_scanned).
- \`run\` must: refuse to run if unavailable; cap the argv length by batching paths
  (Windows/Linux safe, 200 paths per batch); execute with
  \`subprocess.run(..., cwd=root, timeout=..., capture_output=True, text=False,
  env=SAFE_ENV, shell=False)\`; SAFE_ENV strips the inherited env down to PATH, HOME,
  SYSTEMROOT, LANG and sets \`NO_COLOR=1\`, \`CI=1\`, \`NODE_OPTIONS=""\`,
  \`PYTHONDONTWRITEBYTECODE=1\`; kill the process group on timeout; never raise.
- CRITICAL SAFETY: none of these tools may install packages or execute project code.
  Document per tool exactly which flags enforce that.

Per-tool specifics (all emit JSON and are parsed structurally, never by regex on prose):
- ruff_tool.py: \`ruff check --output-format json --no-cache --force-exclude <paths>\`.
  Map ruff rule prefixes to categories (S->security, E/W/F->lint, ANN/TCH->type_error,
  C90->complexity, PERF->performance, D->documentation). Severity: F/E9/S -> high,
  S1xx by rule table, else low/medium.
- mypy_tool.py: \`python -m mypy --output json --no-error-summary --no-incremental
  --ignore-missing-imports --follow-imports=silent --no-site-packages <paths>\`;
  \`--no-site-packages\` and \`--ignore-missing-imports\` are what keep it from needing the
  project's dependencies installed. category type_error, severity medium (high for
  \`error\` with codes like \`arg-type\`, \`call-arg\`, \`attr-defined\`).
- semgrep_tool.py: \`semgrep scan --json --quiet --metrics=off --disable-version-check
  --timeout <n> --config p/ci <paths>\` with an offline fallback to
  \`--config auto\` disabled: if no network, use \`--config\` pointing at a bundled minimal
  ruleset directory if present, else mark skipped_reason="no ruleset". Map semgrep
  severity ERROR/WARNING/INFO -> high/medium/low, and metadata.category/cwe -> security.
- eslint_tool.py: \`npx --no-install eslint --format json --no-eslintrc? \` — actually use
  \`npx --no-install eslint -f json <paths>\`; \`--no-install\` is mandatory (never fetch).
  If the repo has no eslint config or no node_modules, mark skipped. severity 2->high,
  1->medium.
- npm_audit_tool.py: \`npm audit --json --package-lock-only --audit-level=low\` run only
  when a package-lock.json/npm-shrinkwrap.json exists; \`--package-lock-only\` guarantees
  no install. Parse the v7+ \`vulnerabilities\` object; category vulnerable_dependency;
  path = the lockfile; include CVE/GHSA ids and the fix availability in \`raw\`.
- pip_audit_tool.py: \`python -m pip_audit --format json --progress-spinner off
  --requirement <req file>\` for each requirements*.txt, or \`--strict\` off; never
  \`--fix\`. Also support pyproject/poetry.lock detection by falling back to skipped.
  Requires network for the advisory DB — on failure mark skipped_reason="offline".

normalizer.py:
- \`SEVERITY_MAP\`, \`RULE_CATEGORY_MAP\`, \`to_severity(tool, raw) -> str\`,
  \`to_category(tool, rule_id, raw) -> str\`, \`finding_fingerprint(f) -> str\`
  (sha256 of tool+rule+path+normalised message, line-insensitive so a shifted line does
  not create a duplicate), \`dedupe(findings) -> list[ToolFinding]\`,
  \`filter_to_changed_lines(findings, changed: dict[str, set[int]], *, context=3)\`
  — THE most important function here: PR comments must only surface issues on lines the
  PR actually touched (plus a small context window).

runner.py:
- \`ALL_TOOLS: tuple[type[StaticTool], ...]\`, \`available_tools() -> list[StaticTool]\`
- \`run_tools(root, paths=None, *, languages=None, tools=None, timeout=None,
   max_workers=4) -> StaticAnalysisResult\` running independent tools in a
  ThreadPoolExecutor, respecting a global deadline, returning
  \`@dataclass StaticAnalysisResult\` (findings, runs: list[ToolRun], skipped: dict[str,str],
  duration_ms, tools_run: list[str]).
- Select tools by the languages actually present in \`paths\`.

security/limits.py:
- \`@dataclass RepoLimits\`: max_repo_size_mb=500, max_file_size_kb=1024,
  max_files=20000, max_path_depth=25, max_total_loc=3_000_000,
  max_symlink_follow=0, allowed_languages=None.
- \`check_repo_size(root, limits) -> None\` raising \`RepoTooLargeError\`.
- \`class SafeWalk\`: an os.scandir-based walker that skips
  \`languages.DEFAULT_IGNORE_DIRS\`, NEVER follows symlinks (guard against symlink escape
  by resolving and asserting the real path stays under root — zip/archive-bomb and
  path-traversal protection), enforces per-file size and total-count limits, and yields
  \`DiscoveredFile\` objects (from models) with content_hash computed by streaming.
- \`is_safe_path(root, candidate) -> bool\`, \`total_size(root) -> int\`,
  \`detect_archive_bomb(root) -> bool\` (absurd compression-ratio / file-count heuristics).
- Exceptions: \`SecurityLimitError\`, \`RepoTooLargeError\`, \`TooManyFilesError\`,
  \`UnsafePathError\`.

security/redaction.py:
- \`SECRET_PATTERNS\` for GitHub tokens (ghp_/gho_/ghu_/ghs_/ghr_/github_pat_), AWS access
  keys and secrets, private key PEM blocks, JWTs, Slack tokens, generic
  \`api[_-]?key\\s*[:=]\\s*['"]?[A-Za-z0-9_\\-]{16,}\`, connection strings with passwords,
  and \`x-access-token:<...>@\` URLs.
- \`redact_secrets(text: str) -> str\` replacing matches with \`***REDACTED***\`.
- \`redact_mapping(d: dict) -> dict\` (recursive, key-name aware: password, token, secret,
  authorization, private_key).
- \`contains_secret(text) -> bool\`.
This module is applied to every LLM prompt and every log line — make it fast (precompiled
patterns, single pass where possible) and conservative.`,
  { label: 'static-analysis+security', phase: 'Support engines' })

const facade = agent(`${PREAMBLE}

YOUR ASSIGNMENT: the analyzer's public facade, embeddings/chunking, and the analyzer test
suite. You run LAST in this phase, so first LIST the directory
${PKG} recursively and READ the modules the other agents just wrote, so your facade and
tests match their real signatures. If a signature differs from this brief, follow the
real code and note the discrepancy in your report.

Create ONLY:
- ${PKG}/api.py            (the orchestration facade)
- ${PKG}/__init__.py       (REWRITE: re-export models, languages, and the facade)
- ${PKG}/embeddings/__init__.py
- ${PKG}/embeddings/chunking.py
- ${ROOT}/analyzer/tests/__init__.py
- ${ROOT}/analyzer/tests/conftest.py
- ${ROOT}/analyzer/tests/fixtures/  (small sample repo files you create: a Python package
  with services/models/api + tests, and a TS/React app with services/components + specs —
  these are the golden inputs for the tests; keep each file small but realistic and make
  sure they contain a class hierarchy, cross-file imports, an import cycle, a FastAPI
  router, an Express router, and a React component used by another component)
- ${ROOT}/analyzer/tests/test_languages.py
- ${ROOT}/analyzer/tests/test_python_parser.py
- ${ROOT}/analyzer/tests/test_js_ts_parser.py
- ${ROOT}/analyzer/tests/test_resolver.py
- ${ROOT}/analyzer/tests/test_graph.py
- ${ROOT}/analyzer/tests/test_metrics.py
- ${ROOT}/analyzer/tests/test_endpoints.py
- ${ROOT}/analyzer/tests/test_tests_extractor.py
- ${ROOT}/analyzer/tests/test_diff.py
- ${ROOT}/analyzer/tests/test_static_analysis.py
- ${ROOT}/analyzer/tests/test_security_limits.py
- ${ROOT}/analyzer/tests/test_api_facade.py

api.py must provide:
- \`parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile\`
- \`parse_file(path: Path, root: Path) -> ParsedFile | None\`
- \`analyze_repository(root: Path, *, paths: list[str] | None = None,
   limits: RepoLimits | None = None, compute_metrics: bool = True,
   detect_endpoints: bool = True, link_tests: bool = True,
   max_workers: int = 4, progress: Callable[[str, int, int], None] | None = None)
   -> RepositoryAnalysis\`
  Pipeline: SafeWalk discovery -> parallel parse (ThreadPoolExecutor; tree-sitter releases
  the GIL for parsing, and per-file work is independent) -> symbol index ->
  import resolution -> call resolution -> graph build -> metrics (symbol metrics +
  graph fan-in/out merged into SymbolMetrics) -> endpoints -> test links -> cycles ->
  stats. Populate RepositoryAnalysis fully, including \`errors\` and \`stats\` (IndexStats).
  Call \`progress(stage, done, total)\` between stages if given. Never raise on a single
  bad file.
- \`analyze_changed(root, base_files: dict[str, ParsedFile], diff_result, *, ...)
   -> tuple[dict[str, ParsedFile], list[SymbolChange]]\` — the incremental path: re-parse
  only changed files, reuse the rest.
- \`graph_from_analysis(analysis) -> DependencyGraph\` passthrough helper.

embeddings/chunking.py (chunking only — vector storage lives in the backend):
- \`@dataclass(slots=True) class CodeChunk\`: id, file_path, qualified_name, symbol_type,
  language, start_line, end_line, text, token_estimate, kind ("symbol"|"file_window"),
  context_header, metadata: dict.
- \`chunk_symbols(parsed_files, source_lookup: Callable[[str], str | None], *,
   max_chars=2400, overlap_lines=0, include_context_header=True) -> list[CodeChunk]\`
  One chunk per function/method/class; split oversized symbols on blank-line boundaries;
  emit \`file_window\` chunks for files with no symbols (configs, small modules).
  \`context_header\` is a short synthetic preamble the embedder benefits from, e.g.
  \`"# python | services/draft.py | class DraftService | method calculate_draft"\` plus the
  docstring's first line — document why (it materially improves retrieval).
- \`estimate_tokens(text) -> int\` (chars/4 heuristic, documented).
- \`chunk_id(file_path, qualified_name, start_line) -> str\` — a stable sha1-based id used
  as the Qdrant point id.

Tests: use pytest. They must pass with NO network. Where a static-analysis binary is
absent, assert the tool reports \`available=False\`/skipped rather than failing. Aim for
real assertions on the fixture repo: exact symbol counts, specific qualified names,
resolved edge counts, a detected import cycle, detected FastAPI + Express endpoints,
a test link, a breaking signature change from \`classify_change\`, complexity values on a
known function, and SafeWalk refusing a symlink escape. Include at least one test that
asserts the resolver's overall resolution rate on the fixture repo exceeds a threshold
(e.g. > 0.7) — that is the engine's headline quality metric.`,
  { label: 'facade+tests', phase: 'Support engines' })

const wave = await parallel([
  () => pyParser, () => jsParser, () => graph, () => resolver,
])
const wave2 = await parallel([
  () => extractors, () => gitEngine, () => metricsEngine, () => staticAnalysis,
])
const last = await facade

log('Analyzer engine complete')
return { parserCore: String(parserCore).slice(0, 500), wave: wave.length, wave2: wave2.length, facade: String(last).slice(0, 2000) }
