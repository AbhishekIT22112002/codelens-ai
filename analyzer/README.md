# codelens-analyzer

The code intelligence engine behind **CodeLens AI**. It turns a checked-out repository
into a structured code model: symbols, imports, calls, inheritance, HTTP endpoints, a
dependency graph, and complexity/coupling metrics.

The package is deliberately **standalone**: it never imports the CodeLens backend
(`app.*`), so it can be installed and used from any Python program, a notebook, or a CI
job.

## What it does

| Stage | Module | Output |
|---|---|---|
| File discovery & classification | `languages` | `DiscoveredFile` (language, test/generated/vendored flags) |
| Parsing (tree-sitter) | `parsers/` | `ParsedFile` with `ParsedSymbol`, `ParsedImport`, `ParsedCall`, `ParsedInheritance`, `ParsedEndpoint` |
| Normalisation | `extractors/` | qualified names, import specs, call sites, endpoints, test links |
| Resolution | `resolver/` | `Resolution` — call/import target + confidence |
| Graph | `graph/` | `DependencyGraph` (networkx `MultiDiGraph`), cycles, fan-in/fan-out |
| Git | `git/` | `DiffResult`, file churn, co-change, author stats |
| Metrics | `metrics/` | `LocCounts`, `SymbolMetrics`, hotspot scores |
| Static analysis | `static_analysis/` | normalised `ToolFinding`s from ruff, mypy, semgrep, eslint, npm/pip audit |

Supported languages for AST parsing: **Python, JavaScript, JSX, TypeScript, TSX**
(`PARSEABLE_LANGUAGES`). Other recognised languages (JSON, YAML, Markdown, HTML, CSS,
shell, SQL) are indexed as files but not parsed.

**The analyzer never executes repository code.** It only parses it, and shells out to
static-analysis binaries with timeouts and no network access.

## Install

```bash
cd analyzer
pip install -e ".[dev]"
```

Requires Python >= 3.11. Tree-sitter grammars ship as wheels, so no compiler is needed.

## Standalone usage

```python
from pathlib import Path

from codelens_analyzer import analyze_repository, detect_language, parse_source, should_index

# 1. Classify a path without touching the filesystem
detect_language("services/draft.py")        # -> "python"
detect_language("web/App.tsx")              # -> "tsx"
should_index("node_modules/left-pad/index.js")  # -> False

# 2. Parse a single buffer
parsed = parse_source(Path("services/draft.py").read_bytes(), "services/draft.py")
for symbol in parsed.symbols:
    print(symbol.symbol_type, symbol.qualified_name, symbol.span.start_line)

# 3. Analyse a whole working tree
analysis = analyze_repository(Path("/path/to/repo"))
print(analysis.stats.files_parsed, analysis.stats.symbols, analysis.stats.relationships)
print(analysis.cycles[:3])

# 4. Ask what a change would affect
from codelens_analyzer.graph.traversal import bfs_dependents

for hit in bfs_dependents(analysis.graph, "services/draft.py::calculate_draft", max_depth=3):
    print(hit.depth, hit.node_id)
```

## Node identity

Graph nodes, API responses and the frontend all use the same identity format:

```
services/draft.py::DraftService.calculate    # symbol node
file::services/draft.py                      # file node
```

Build them with `node_id(file_path, qualified_name)` and `file_node_id(path)` — never by
string concatenation. Paths are always repository-relative POSIX paths.

## Development

```bash
ruff check .
ruff format --check .
pytest
```
