export const meta = {
  name: 'analyzer-completion',
  description: 'Finish the remaining ~20% of the CodeLens analyzer: git/history, static-analysis tools, the api.py facade, and the 9 missing test modules',
  phases: [
    { title: 'Engine gaps' },
    { title: 'Runner + tests' },
    { title: 'Static-analysis tests' },
    { title: 'Verify + repair' },
  ],
}

const ROOT = 'C:/Users/abhis/Desktop/project/codeLens'
const PKG = ROOT + '/analyzer/codelens_analyzer'
const TESTS = ROOT + '/analyzer/tests'
const PY = ROOT + '/.venv/Scripts/python.exe'

const PREAMBLE = `You are finishing the **code-intelligence engine** of CodeLens AI — a GitHub App that
analyses Pull Requests for bugs, dependency risk and missing tests. This engine is the
product's moat: deterministic static analysis first, AI second.

Repository root: ${ROOT}
Analyzer package: ${PKG}   (importable as \`codelens_analyzer\`, standalone, must NOT import
anything from the backend \`app.*\` package)

**THE ANALYZER IS ~80% BUILT ALREADY.** 38 modules exist and its test suite is green
(122 passed, 6 skipped). You are filling specific, named gaps. This changes how you work:

BEFORE WRITING ANY CODE you MUST:
  1. Read ${ROOT}/docs/engineering/build-contract.md — NORMATIVE (especially section 10).
  2. Read ${PKG}/models.py — the dataclasses you must produce/consume. Field names are FIXED.
  3. Read ${PKG}/languages.py — language detection helpers, already written.
  4. Read every existing module you will import from, and **code against its REAL
     signatures**, not against this brief. Where this brief and the real code disagree,
     THE REAL CODE WINS — follow it and note the discrepancy in your report.

HARD RULES
- Write ONLY the files assigned to you. Other agents are writing sibling modules right now.
  Do NOT edit, reformat or "improve" any existing file that is not on your list.
- COMPLETE, WORKING code. No TODOs, no placeholder bodies, no \`pass\` stubs.
- Python must run on **3.11 and 3.12**. No PEP 695 syntax, no \`typing.override\`.
  \`from __future__ import annotations\` as the first statement of every module.
- Full type hints, docstrings on public API, line length <= 100.
- NEVER execute analysed repository code. Parse only. No network at analysis time.
- Be defensive: a malformed or unsupported input must degrade gracefully, never abort a
  whole repository scan.
- Every module gets \`logger = logging.getLogger(__name__)\` (stdlib logging — the analyzer
  is standalone and must not depend on structlog).
- Match the house style of the existing modules exactly: module docstring explaining the
  *why*, \`# ---- section ----\` banners, \`@dataclass(slots=True)\`, sorted \`__all__\`
  (ruff RUF022 is enforced), keyword-only optional args.

VERIFY YOUR OWN WORK before reporting. The Python 3.11 venv with every pinned dependency is
at ${ROOT}/.venv — use \`${PY}\` (tree-sitter has no 3.14 wheels, and 3.14 is the default
\`python\` on this machine, so ALWAYS use that explicit interpreter). At minimum run:
    cd ${ROOT}/analyzer && ${PY} -c "import <your_module>"
and for anything with logic, exercise it on the fixture repo at ${TESTS}/fixtures/sample_repo.

Return a plain-text list of the absolute file paths you created, what you verified and how,
plus any notes downstream agents need (real signatures, discrepancies, gotchas).`

// ===========================================================================
// PHASE 1 — the four independent engine gaps
// ===========================================================================
phase('Engine gaps')

const history = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the Git history engine. Create ONLY:
- ${PKG}/git/history.py
- ${PKG}/git/__init__.py   (currently MISSING — create it, re-exporting the real public
  names from repo.py, diff.py and history.py, with a sorted \`__all__\`)

READ FIRST: ${PKG}/git/repo.py and ${PKG}/git/diff.py — both are already written and
complete. Use the REAL \`GitRepo\` API (its actual method names, its \`is_shallow\`
detection, its timeout and token-scrubbing conventions, its subprocess helper if it has
one). Reuse its helpers rather than re-rolling raw subprocess calls.

history.py — all functions take a \`GitRepo\` and are bounded by \`since_days\`/\`max_commits\`:
- \`file_churn(repo, *, since_days=90, max_commits=5000) -> dict[str, ChurnStats]\`
  \`ChurnStats(commits, insertions, deletions, authors: set[str], last_modified, first_seen)\`.
  Implemented with ONE \`git log --numstat\` pass, not per-file calls. Handle renames in
  numstat's \`{old => new}\` and NUL-separated forms, and binary files (\`-\\t-\`).
- \`co_change(repo, *, since_days=180, min_support=3, max_commits=3000) -> list[CoChangePair]\`
  \`CoChangePair(path_a, path_b, together, support, confidence, lift)\` computed from commit
  file-sets. Cap the pair explosion by ignoring commits touching more than 50 files.
  Order each pair deterministically (path_a < path_b) so results are stable.
- \`author_stats(repo, path=None, since_days=365) -> AuthorStats\`
  \`(authors, top_author, bus_factor, ownership: dict[str, float])\`. Define bus_factor
  precisely in the docstring (smallest number of authors covering >50% of commits).
- \`commit_features(repo, sha) -> dict\` — the per-commit feature dict the \`ml\` package
  consumes: lines_added, lines_removed, files_changed, hour_of_day, is_weekend, entropy of
  the change distribution (Shannon over per-file line shares), author experience count,
  is_merge, message_length, looks_like_fix. **Read ${ROOT}/ml/codelens_ml first and emit
  EXACTLY the key names its feature extractor expects** — note them in your report.
- \`recent_fix_commits(repo, since_days=365) -> list[str]\` matching
  /\\b(fix|bug|hotfix|patch|revert|regression|broken)\\b/i on the subject line.
- \`defect_density(repo, since_days=365) -> dict[str, int]\` — per-file count of fix commits
  touching it.

Every history function must gracefully return an empty result on a shallow clone (check
\`repo.is_shallow\`) and log a warning rather than raising. Parse \`git log\` with an
explicit \`--pretty=format:\` using \`\\x1f\` field / \`\\x1e\` record separators so commit
messages containing newlines or tabs cannot corrupt the parse — this is a real bug class.
Pass \`-c core.hooksPath=/dev/null\` style safety and a timeout on every call.

VERIFY by running your functions against the real CodeLens git repository itself
(${ROOT} is a git repo with 3+ commits) and against a shallow clone if you can make one.
Print the outputs and sanity-check them.`, { label: 'git-history', phase: 'Engine gaps' })

const linters = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: three static-analysis tool adapters. Create ONLY:
- ${PKG}/static_analysis/ruff_tool.py
- ${PKG}/static_analysis/mypy_tool.py
- ${PKG}/static_analysis/eslint_tool.py

CodeLens does not reimplement linters; it normalises and correlates them.

READ FIRST, CAREFULLY — these are already written and are your contract:
- ${PKG}/static_analysis/base.py — the \`StaticTool\` ABC plus \`ToolFinding\`, \`ToolRun\`,
  \`SAFE_ENV\`/\`build_safe_env\`, \`relative_path\`, \`parse_json_bytes\`,
  \`iter_json_objects\`, and the class attributes/hooks you must fill in
  (\`name\`, \`languages\`, \`binary\`, \`default_timeout\`, \`accepts_paths\`, \`executable\`,
  \`precheck\`, \`select_paths\`, \`matches_paths\`, \`env_for\`, \`build_command\`,
  \`parse_output\`, \`classify_failure\`). Note it has MORE hooks than a plain
  build_command/parse_output pair — use them; that is where "should this tool even run
  here" logic belongs.
- ${PKG}/static_analysis/normalizer.py — \`to_severity(tool, raw)\`, \`to_category(tool,
  rule_id, raw)\`, \`SEVERITY_MAP\`, \`RULE_CATEGORY_MAP\`, \`finding_fingerprint\`.
  **Your tool names must be exactly the keys already present in SEVERITY_MAP and
  RULE_CATEGORY_MAP** — read them and match. Do NOT duplicate mapping logic that
  normalizer.py already owns; call into it.

Each adapter emits JSON and is parsed STRUCTURALLY, never by regex on prose. Handle the
"tool ran, found nothing" exit code, the "tool ran, found issues" exit code, and the
"tool itself failed" case distinctly (that is what \`classify_failure\` is for).

- ruff_tool.py: \`ruff check --output-format json --no-cache --force-exclude <paths>\`.
  Exit 1 = findings (success), exit 2 = ruff error. Each JSON item has code, message,
  filename, location{row,column}, end_location, url, fix. Map via normalizer; put \`fix\`
  availability and \`noqa_row\` in \`raw\`.
- mypy_tool.py: \`python -m mypy --output json --no-error-summary --no-incremental
  --ignore-missing-imports --follow-imports=silent --no-site-packages <paths>\`.
  \`--no-site-packages\` + \`--ignore-missing-imports\` are what keep it from needing the
  analysed project's dependencies installed — document that. Output is JSON Lines (one
  object per line: file, line, column, message, hint, code, severity) so use
  \`iter_json_objects\`. severity "error" -> medium, high for codes
  arg-type/call-arg/attr-defined/return-value/assignment; "note" -> info.
  Also set \`MYPY_CACHE_DIR\` to a temp dir in \`env_for\` so it never writes into the
  analysed repo.
- eslint_tool.py: \`npx --no-install eslint -f json <paths>\`. \`--no-install\` is
  MANDATORY — it must never fetch anything. \`precheck\` must return a skip reason when the
  repo has no eslint config (eslint.config.*, .eslintrc*, or an \`eslintConfig\` key in
  package.json) or no \`node_modules\`. Output is an array of file results each with a
  \`messages\` array (ruleId, severity, message, line, column, endLine, endColumn,
  messageId, fix); severity 2 -> high, 1 -> medium; a message with \`fatal: true\` is a
  parse error, not a lint finding — surface it as severity high, category "lint", and note
  it in \`raw\`. Also carry \`suppressedMessages\` count in raw if present.

CRITICAL SAFETY: none of these tools may install packages or execute project code. Document
in each module's docstring exactly which flags enforce that.

VERIFY: ruff and mypy ARE installed in ${ROOT}/.venv. Actually run each adapter against
${TESTS}/fixtures/sample_repo and against ${PKG}, print the ToolRun, and confirm findings
are populated with sane severities/categories. eslint will be unavailable — confirm it
reports \`available=False\` or a skipped_reason instead of raising.`, { label: 'lint-tools', phase: 'Engine gaps' })

const secTools = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: three security / dependency static-analysis adapters. Create ONLY:
- ${PKG}/static_analysis/semgrep_tool.py
- ${PKG}/static_analysis/npm_audit_tool.py
- ${PKG}/static_analysis/pip_audit_tool.py

READ FIRST, CAREFULLY — these are already written and are your contract:
- ${PKG}/static_analysis/base.py — the \`StaticTool\` ABC plus \`ToolFinding\`, \`ToolRun\`,
  \`build_safe_env\`, \`relative_path\`, \`parse_json_bytes\`, \`iter_json_objects\`, and all
  the hooks (\`accepts_paths\`, \`executable\`, \`precheck\`, \`select_paths\`,
  \`matches_paths\`, \`env_for\`, \`classify_failure\`). Use them.
- ${PKG}/static_analysis/normalizer.py — \`to_severity\`, \`to_category\`, \`SEVERITY_MAP\`,
  \`RULE_CATEGORY_MAP\`, and note it already has a \`_semgrep_category\` helper.
  **Your \`name\` attributes must exactly match the keys already in those maps.**

- semgrep_tool.py: \`semgrep scan --json --quiet --metrics=off --disable-version-check
  --timeout <n> --config <ruleset> <paths>\`. Registry rulesets like \`p/ci\` require
  network; CodeLens analysis must work offline. So: prefer a bundled ruleset directory if
  one exists (look for \`${PKG}/static_analysis/rulesets/\` or a \`SEMGREP_RULES\` env
  override), else \`p/ci\` only when semgrep's rule cache is already warm, else mark
  \`skipped_reason="no offline ruleset"\`. NEVER let it reach the registry during a scan —
  set \`SEMGREP_SEND_METRICS=off\` and document the offline story. Parse \`results[]\`:
  check_id, path, start/end {line,col}, extra{message, severity, metadata{category, cwe,
  owasp, confidence, references}}. ERROR/WARNING/INFO -> high/medium/low, but promote to
  critical when metadata.confidence is HIGH and a CWE in the injection/deserialisation
  family is present. Also read \`errors[]\` and surface a scan error via classify_failure
  rather than as findings.
  NOTE: on this machine semgrep is installed into an ISOLATED virtualenv at
  \`/opt/tools/semgrep\` inside the Docker image (it needs PyJWT 2.13 while the API pins
  2.10.1). So \`executable\` must resolve in this order: \`SEMGREP_BIN\` env var, then
  \`/opt/tools/semgrep/bin/semgrep\`, then \`shutil.which("semgrep")\`, then
  \`python -m semgrep\`. Document why.
- npm_audit_tool.py: \`npm audit --json --package-lock-only --audit-level=low\`, run ONLY
  when a package-lock.json or npm-shrinkwrap.json exists (that is a \`precheck\`).
  \`--package-lock-only\` is what guarantees no install — document it. \`accepts_paths\`
  is False: it audits a manifest, not paths, and \`cwd\` is the lockfile's directory, so
  support a repo with the lockfile in a subdirectory (e.g. the fixture repo's
  \`webapp/\`) by discovering lockfiles and running once per lockfile directory.
  Parse the npm v7+ \`vulnerabilities\` object: each entry has name, severity, via[]
  (strings or objects with source/url/title/cwe/cvss), effects, range, nodes,
  fixAvailable. Emit one ToolFinding per advisory, category "vulnerable_dependency",
  path = the lockfile's repo-relative path, line 1, and put the GHSA/CVE ids, cvss score
  and \`fixAvailable\` in \`raw\`. Handle npm v6's legacy \`advisories\` shape too.
- pip_audit_tool.py: \`python -m pip_audit --format json --progress-spinner off
  --requirement <req file>\` for each \`requirements*.txt\` found. NEVER \`--fix\`.
  It needs network for the advisory DB — on any network failure mark
  \`skipped_reason="offline"\`, do not raise. Parse \`dependencies[]\` with
  \`{name, version, vulns:[{id, fix_versions, description, aliases}]}\` and also the
  older flat list shape. category "vulnerable_dependency", severity from the alias
  (CVE/GHSA/PYSEC) — default high, critical when the description matches
  RCE/deserialisation keywords. path = the requirements file. Fall back to
  \`skipped_reason\` for pyproject/poetry.lock-only projects (detect and say so).
  Same isolated-venv resolution order as semgrep: \`PIP_AUDIT_BIN\`,
  \`/opt/tools/pip-audit/bin/pip-audit\`, \`shutil.which\`, \`python -m pip_audit\`.

CRITICAL SAFETY: none of these may install packages or execute project code. Document the
enforcing flags per tool.

VERIFY: run each adapter against ${TESTS}/fixtures/sample_repo (it HAS a
\`webapp/package.json\` — check whether it has a lockfile and handle its absence
correctly) and against ${ROOT}. These three binaries are likely ABSENT locally, so the
critical thing to prove is that each returns a clean \`ToolRun\` with \`available=False\`
or a \`skipped_reason\`, never an exception. Print each ToolRun.`, { label: 'security-tools', phase: 'Engine gaps' })

const facade = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the analyzer's public facade — the single most important remaining file.
Create/rewrite ONLY:
- ${PKG}/api.py               (new — the orchestration facade)
- ${PKG}/__init__.py          (REWRITE: keep everything that is there, and fill in the
  section marked "ANALYSIS FACADE — TO BE ADDED BY A LATER AGENT")
- ${PKG}/extractors/__init__.py  (currently MISSING — create it, re-exporting the real
  public names from calls.py, endpoints.py, imports.py, symbols.py, tests.py)

**READ THE REAL CODE FIRST.** Every module you orchestrate is already written and its
signatures are authoritative. List ${PKG} recursively, then read at minimum:
  ${PKG}/models.py                    (RepositoryAnalysis, IndexStats, ParsedFile, ...)
  ${PKG}/parsers/registry.py          (how to get a parser for a language)
  ${PKG}/parsers/base.py              (has_tree_sitter, missing_grammars, ParseOutput)
  ${PKG}/extractors/*.py              (calls, endpoints, imports, symbols, tests)
  ${PKG}/resolver/*.py                (symbol_index, import_resolver, call_resolver)
  ${PKG}/graph/*.py                   (builder, model, metrics, traversal, cycle_detection)
  ${PKG}/metrics/*.py                 (complexity, coupling, hotspots, loc)
  ${PKG}/security/limits.py           (SafeWalk, RepoLimits, the exceptions)
  ${PKG}/git/diff.py                  (DiffResult, SymbolChange, diff_symbols)
  ${PKG}/embeddings/chunking.py       (already written)
  ${PKG}/__init__.py                  (the marker section tells you exactly what to append)
  ${TESTS}/conftest.py                (**CRITICAL** — it already calls
    \`from codelens_analyzer.api import analyze_repository\` and then reads
    \`analysis.files\`, \`analysis.graph\`, and \`parsed.path\` / \`parsed.language\`.
    Your API must satisfy that conftest exactly, unchanged.)

api.py must provide:
- \`parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile\`
- \`parse_file(path: Path, root: Path) -> ParsedFile | None\`
- \`analyze_repository(root: Path, *, paths: list[str] | None = None,
   limits: RepoLimits | None = None, compute_metrics: bool = True,
   detect_endpoints: bool = True, link_tests: bool = True, build_graph: bool = True,
   max_workers: int = 4, progress: Callable[[str, int, int], None] | None = None)
   -> RepositoryAnalysis\`
  Pipeline: SafeWalk discovery -> parallel parse (ThreadPoolExecutor; tree-sitter releases
  the GIL during parsing and per-file work is independent) -> symbol index -> import
  resolution -> call resolution -> graph build -> metrics (symbol metrics + graph
  fan-in/fan-out merged into SymbolMetrics) -> endpoints -> test links -> cycles -> stats.
  Populate \`RepositoryAnalysis\` FULLY, including \`errors\` and \`stats\` (IndexStats).
  Call \`progress(stage, done, total)\` between stages when given.
  **Never raise because of one bad file** — collect into \`errors\` and continue. A missing
  optional dependency (networkx, a tree-sitter grammar) must degrade to a partial result
  with a warning, not an exception: conftest's \`graph\` fixture skips on
  \`analysis.graph is None\`, so returning None there must be a supported path.
- \`analyze_changed(root, base_files: dict[str, ParsedFile], diff_result, *, ...)
   -> tuple[dict[str, ParsedFile], list[SymbolChange]]\` — the incremental PR path:
  re-parse only changed files, reuse the rest, then call the real \`diff_symbols\`.
- \`graph_from_analysis(analysis) -> DependencyGraph\` passthrough helper.
- \`chunk_repository(analysis, source_lookup, **kw) -> list[CodeChunk]\` thin passthrough
  to the existing chunker, so the backend has one import site.

Then in \`${PKG}/__init__.py\`: replace the marker block with the real re-exports, importing
the facade **lazily inside module-level functions or via \`__getattr__\`** exactly as that
marker instructs, so \`import codelens_analyzer\` stays cheap and never fails when
tree-sitter grammars or networkx are missing. Extend the sorted \`__all__\`. Keep every
existing export.

VERIFY — this is the gate for four test agents that start the moment you finish:
  cd ${ROOT}/analyzer && ${PY} -c "import codelens_analyzer; print(codelens_analyzer.__all__)"
  cd ${ROOT}/analyzer && ${PY} -c "from codelens_analyzer.api import analyze_repository; import pathlib; a=analyze_repository(pathlib.Path('tests/fixtures/sample_repo')); print(len(a.files),'files'); print(a.stats); print('graph', a.graph is not None); print('errors', a.errors)"
  cd ${ROOT}/analyzer && ${PY} -m pytest -q          (the existing 122 tests must STILL pass)
Print the real numbers you got. In your report, state the exact symbol/edge counts and the
resolver resolution rate on the fixture repo — the test agents will assert against them.`, { label: 'api-facade', phase: 'Engine gaps' })

const gaps = await parallel([history, linters, secTools, facade])
log(`Engine gaps done (${gaps.filter(Boolean).length}/4 agents reported)`)

const FACADE_NOTES = String(gaps[3] || '(facade agent produced no report — read the code)').slice(0, 6000)
const HISTORY_NOTES = String(gaps[0] || '').slice(0, 2500)

const TEST_PREAMBLE = `${PREAMBLE}

=== TEST-WRITING RULES (read before anything else) ===
The analyzer test suite lives at ${TESTS}. \`conftest.py\` is ALREADY WRITTEN and rich —
**read it first** and use its fixtures instead of rebuilding anything:
  \`sample_repo\` (Path), \`fixtures_dir\`, \`read_bytes\`, \`read_text\`,
  \`analysis\` (a session-scoped \`RepositoryAnalysis\` of the fixture repo — treat as
  READ-ONLY), \`parsed_files\` (dict path->ParsedFile), \`graph\`, \`python_files\`,
  \`ts_files\`, \`tree_sitter_available\`, \`require_tree_sitter\`, \`tiny_repo\`,
  \`symlink_support\`. Network is blocked by an autouse fixture.

The golden fixture repository at ${TESTS}/fixtures/sample_repo already exists and must NOT
be modified — other test modules assert against it. It contains:
  pyapp/{__init__,api/routes,models/{base,draft},services/{draft_service,notifier}}.py
  tests/test_draft_service.py
  webapp/package.json, webapp/src/{components/{DraftCard.tsx,DraftList.tsx},
    server/routes.ts, services/{apiClient.ts,draftService.ts}, __tests__/DraftCard.test.tsx}
**Read the fixture files you assert against** and write REAL assertions on their actual
content — exact qualified names, exact counts, specific edges. Do not write vacuous tests
(\`assert result is not None\`, \`assert len(x) >= 0\`) — they are worse than no test.

Style: pytest, no unittest classes. Plain \`assert\`. One behaviour per test, named
\`test_<subject>_<expected behaviour>\`. Use \`pytest.mark.parametrize\` for tables. Add a
short module docstring saying what invariant the module protects. \`from __future__ import
annotations\` first. Line length <= 100.

Skip, do not fail, when an optional capability is genuinely absent: use the
\`require_tree_sitter\` fixture for grammar-dependent tests, and \`pytest.skip\` when
networkx or an external binary is missing. The suite must pass with NO network and with no
external linter installed.

The 122 existing tests in test_languages.py, test_python_parser.py and
test_security_limits.py MUST keep passing. Read one of them to copy the house style.

=== NOTES FROM THE FACADE AGENT (real signatures + measured numbers) ===
${FACADE_NOTES}`

// ===========================================================================
// PHASE 2 — the static-analysis runner, plus the four test modules that do
//           not depend on it. Five agents: the user's concurrency cap.
// ===========================================================================
phase('Runner + tests')

const runner = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the static-analysis orchestration layer. Create ONLY:
- ${PKG}/static_analysis/runner.py
- ${PKG}/static_analysis/__init__.py   (currently MISSING)

Six tool adapters were JUST written by two sibling agents. **List
${PKG}/static_analysis/ and READ every one of them** (ruff_tool, mypy_tool, eslint_tool,
semgrep_tool, npm_audit_tool, pip_audit_tool) plus base.py and normalizer.py. Their real
class names, \`name\` attributes, \`languages\` sets and \`accepts_paths\` flags are your
contract. If two adapters disagree on a convention, say so in your report.

runner.py:
- \`ALL_TOOLS: tuple[type[StaticTool], ...]\` — every adapter, in a deterministic order.
- \`available_tools() -> list[StaticTool]\` — instantiated, filtered by \`is_available()\`.
- \`run_tools(root: Path, paths: Sequence[str] | None = None, *, languages=None,
   tools: Sequence[str] | None = None, timeout: float | None = None, max_workers: int = 4,
   deadline: float | None = None) -> StaticAnalysisResult\`
  Runs independent tools in a ThreadPoolExecutor, respects a GLOBAL deadline (a slow tool
  must not blow the whole budget — give each remaining tool the time actually left, and
  record \`skipped_reason="deadline exceeded"\` for those that never got to run), and
  returns \`@dataclass(slots=True) StaticAnalysisResult\` with
  \`(findings, runs: list[ToolRun], skipped: dict[str, str], duration_ms,
  tools_run: list[str])\` plus a \`summary()\` built on normalizer's \`summarize\`.
  Select tools by the languages actually present in \`paths\` (use each adapter's
  \`matches_paths\`/\`languages\`), dedupe findings through normalizer's \`dedupe\`, and
  sort them through \`sort_findings\`. Never raise: a crashing adapter becomes a failed
  ToolRun with its error recorded.
- \`run_tools_on_diff(root, diff_result, **kw) -> StaticAnalysisResult\` — convenience that
  runs only on changed files and then applies normalizer's \`filter_to_changed_lines\`
  (with \`changed_lines_from_diff\`). This is the path the PR pipeline actually uses:
  a PR comment must only surface issues on lines the PR touched, plus a small context
  window.
- \`tool_versions() -> dict[str, str | None]\` for the diagnostics endpoint.

\`static_analysis/__init__.py\`: re-export the real public names from base, normalizer,
runner and every adapter, with a sorted \`__all__\`. Import the adapters lazily via
\`__getattr__\` if any of them import a heavy optional dependency at module scope
(check — most should not).

VERIFY:
  cd ${ROOT}/analyzer && ${PY} -c "from codelens_analyzer.static_analysis import runner; print([t.name for t in runner.available_tools()]); print(runner.tool_versions())"
  cd ${ROOT}/analyzer && ${PY} -c "from codelens_analyzer.static_analysis.runner import run_tools; from pathlib import Path; r=run_tools(Path('tests/fixtures/sample_repo')); print(r.tools_run); print(r.skipped); print(len(r.findings),'findings'); print(r.summary())"
ruff and mypy ARE installed in the venv, so you should see real findings from them. Print
them. Then confirm \`${PY} -m pytest -q\` still passes.`, { label: 'sa-runner', phase: 'Runner + tests' })

const testJsTs = () => agent(`${TEST_PREAMBLE}

YOUR ASSIGNMENT: create ONLY these two test modules:
- ${TESTS}/test_js_ts_parser.py
- ${TESTS}/test_endpoints.py

test_js_ts_parser.py — READ ${PKG}/parsers/javascript_parser.py and
${PKG}/parsers/typescript_parser.py, and READ the webapp fixture sources. Cover, with exact
assertions against the real fixture content:
- language routing: .js/.jsx -> javascript, .ts -> typescript, .tsx -> tsx
  (via the registry and \`detect_language\`).
- ESM imports: named, default, namespace, side-effect-only, \`import type\`, re-exports
  (\`export { x } from './y'\`), and dynamic \`import()\`. Assert the resolved
  module specifier and the imported names on a real fixture file.
- CommonJS: \`require()\` and \`module.exports\` / \`exports.foo\`.
- exports: named function, default export, arrow-function const export, class export,
  \`export type\`/\`interface\`. Assert \`is_exported\` is True for them.
- symbols: functions, arrow functions assigned to consts, classes, methods, React function
  components; \`is_async\`, \`extends\` (inheritance), and the enclosing scope of a method.
  Assert specific qualified names that actually exist in DraftCard.tsx / draftService.ts.
- TSX specifics: a component's JSX usage of ANOTHER component must appear as a call or a
  usage edge (read the parser to see which) — DraftList renders DraftCard, so assert that
  relationship is visible.
- TypeScript type annotations appear in the symbol signature.
- robustness: syntactically broken TS/TSX yields a ParsedFile with \`parse_errors\`
  populated and does NOT raise.

test_endpoints.py — READ ${PKG}/extractors/endpoints.py and the fixture files
pyapp/api/routes.py and webapp/src/server/routes.ts. Cover:
- FastAPI decorator routes: method, path, handler qualified name, and path parameters,
  including an \`APIRouter(prefix=...)\` being composed into the final path if the
  extractor supports it (read the code — assert what it really does).
- Flask-style \`@app.route\` with \`methods=[...]\` if supported.
- Express routes in routes.ts: \`router.get/post/put/delete\`, \`app.use\` mounting, and
  \`:param\` path parameters.
- Assert the EXACT set of (method, path) pairs found in each fixture file — that is the
  assertion that actually protects this extractor.
- A file with no routes yields no endpoints; a decorator that is not a route is ignored.
- Endpoints surface on the \`analysis\` fixture too (end-to-end through the facade).`, { label: 'test-jsts-endpoints', phase: 'Runner + tests' })

const testResolverGraph = () => agent(`${TEST_PREAMBLE}

YOUR ASSIGNMENT: create ONLY these two test modules:
- ${TESTS}/test_resolver.py
- ${TESTS}/test_graph.py

test_resolver.py — READ ${PKG}/resolver/symbol_index.py, import_resolver.py and
call_resolver.py. Cover:
- symbol index: lookup by qualified name, by short name (ambiguity handling — what does it
  do with two same-named symbols in different modules?), and per-file listing.
- Python import resolution on the fixture repo: absolute (\`pyapp.services.draft_service\`),
  relative (\`from .base import\`, \`from ..models import\`), package \`__init__\`
  re-export, and a third-party/stdlib import correctly marked EXTERNAL/unresolved rather
  than wrongly resolved to a local file. Assert the exact resolved target paths.
- TS/JS import resolution: relative \`./\` and \`../\` specifiers with extension inference
  (\`./draftService\` -> \`webapp/src/services/draftService.ts\`), an index file, and a bare
  \`react\` specifier marked external.
- call resolution: a method call resolved to its defining class method
  (\`DraftService.calculate_draft\` style), a cross-file function call, a call through
  \`self\`/\`this\` receiver, and an unresolvable dynamic call recorded as unresolved with a
  reason.
- **the headline quality metric**: assert the overall resolution rate on the fixture repo
  exceeds a threshold. Compute it from the real \`analysis\` fixture, print it, and set the
  threshold just below the real value (>= 0.7 at minimum). Comment WHY that number matters.
- \`Resolution\` confidence values are within their documented range.

test_graph.py — READ ${PKG}/graph/{model,builder,traversal,metrics,cycle_detection}.py.
Cover:
- node ids follow the documented format: \`"path::qualified_name"\` for symbols and
  \`"file::path"\` for files (constants \`NODE_ID_SEPARATOR\`, \`FILE_NODE_PREFIX\` in
  models.py).
- **edge direction is dependent -> dependency.** Assert this explicitly with a named test,
  because the entire "what breaks if I change X" feature is a traversal of X's
  PREDECESSORS. Get this wrong and the product is wrong.
- \`impact_of\` / reverse-reachability from a leaf symbol returns its callers transitively;
  assert an exact expected set on the fixture repo.
- forward dependencies of a top-level symbol.
- depth-limited traversal respects the limit; a cycle does not hang the traversal.
- fan-in / fan-out / betweenness-style metrics on a known hub symbol.
- cycle detection finds the import cycle the fixture repo deliberately contains (find it
  first — read the fixtures; if there is genuinely no cycle, build a tiny 3-file cyclic
  repo in \`tmp_path\`, analyse it, and assert the cycle there).
- graph is stable/deterministic: analysing twice yields identical node and edge sets.
- \`pytest.skip\` cleanly if networkx is unavailable.`, { label: 'test-resolver-graph', phase: 'Runner + tests' })

const testMetrics = () => agent(`${TEST_PREAMBLE}

YOUR ASSIGNMENT: create ONLY these two test modules:
- ${TESTS}/test_metrics.py
- ${TESTS}/test_tests_extractor.py

test_metrics.py — READ ${PKG}/metrics/{complexity,coupling,hotspots,loc}.py and
${PKG}/graph/metrics.py. Cover:
- cyclomatic complexity: write a small function with a KNOWN, hand-countable complexity
  (if/elif/else + for + and/or + try/except + comprehension guard) into \`tmp_path\`,
  parse it, and assert the EXACT number. Explain the counting rule in a comment so the
  expected value is defensible. Parametrize over several shapes: a trivial function (1),
  a single \`if\` (2), a boolean chain, a match statement, a nested loop.
- cognitive complexity and max nesting depth, if the module computes them.
- maintainability index / halstead volume bounds if present (assert the range and the
  monotonic direction, not a magic float).
- LOC counts: physical, blank, comment, code on a file whose lines you can count by hand;
  docstrings counted per the module's documented rule; a TS file with \`//\` and \`/* */\`.
- coupling: fan-in/fan-out and instability (\`ce/(ca+ce)\`) on a fixture module where you
  can enumerate the real dependencies; assert instability is in [0,1] and that a
  leaf module and a hub module land on the expected sides.
- hotspots: the ranking combines complexity with churn — verify a high-complexity,
  high-churn file outranks a high-complexity, no-churn file, using synthetic churn input
  (do NOT require a real git history).
- \`SymbolMetrics\` on the real \`analysis\` fixture: every parsed symbol has metrics, values
  are non-negative, and a specific known function has the complexity you expect.

test_tests_extractor.py — READ ${PKG}/extractors/tests.py and the fixture files
pyapp/tests/test_draft_service.py and webapp/src/__tests__/DraftCard.test.tsx. Cover:
- pytest detection: \`test_*\` functions, a \`Test*\` class with test methods, fixtures,
  parametrize markers, and the framework reported as pytest/unittest.
- JS detection: \`describe\`/\`it\`/\`test\` blocks in the .test.tsx fixture and the framework
  reported as jest/vitest.
- \`is_test_path\` classification agrees with the extractor on both fixtures.
- **test linking** — the product feature: \`TestLink\` connects a test to the symbol under
  test. Assert the exact link from test_draft_service.py to the real DraftService symbol,
  and from DraftCard.test.tsx to DraftCard. Then assert the inverse: a production symbol
  that has NO covering test is reported as untested. That "missing test" signal is a
  headline finding of the product, so test both directions.
- coverage-ish summary: tested vs untested symbol counts on the \`analysis\` fixture, with
  the real numbers printed and asserted.`, { label: 'test-metrics-tests', phase: 'Runner + tests' })

const testDiffApi = () => agent(`${TEST_PREAMBLE}

=== NOTES FROM THE GIT-HISTORY AGENT ===
${HISTORY_NOTES}

YOUR ASSIGNMENT: create ONLY these two test modules:
- ${TESTS}/test_diff.py
- ${TESTS}/test_api_facade.py

test_diff.py — READ ${PKG}/git/diff.py, ${PKG}/git/repo.py and ${PKG}/git/history.py.
Build real throwaway git repositories in \`tmp_path\` (\`git init\`, configure a local
user.name/user.email so commits work on any machine, commit, branch, commit again). Cover:
- \`parse_unified_patch\` as a PURE function, parametrized: a simple hunk, multiple hunks,
  a pure addition (\`@@ -0,0 +1,3 @@\`), a pure deletion, \`\\ No newline at end of file\`,
  a binary-file marker, and a mode-change-only entry. This is cheap and catches real bugs.
- \`changed_line_ranges\` compresses contiguous runs correctly (and handles gaps of 1).
- \`diff()\` against a real two-commit repo: added / modified / deleted / renamed files,
  with \`--find-renames\` actually reporting the rename and \`old_path\` set.
- **merge-base semantics**: make the base branch advance after the feature branch forked,
  then assert \`diff(..., merge_base=True)\` shows ONLY the feature branch's changes while
  \`merge_base=False\` also shows the base's. This is what makes PR diffs correct and is
  worth an explicit, well-commented test.
- \`symbols_touched\`: a symbol whose span intersects the added lines is returned; one that
  does not is not. Include the old-vs-new line-space subtlety the docstring describes.
- **\`classify_change\` — the heart of the product's signature-change finding.** Parametrize
  hard over: added, removed, body_changed (same signature, different fingerprint),
  signature_changed, moved, unchanged; and for \`is_breaking\`: required parameter added
  (breaking) vs optional/defaulted parameter added (NOT breaking), parameter removed,
  parameters reordered, return type changed, exported symbol removed (breaking) vs private
  symbol removed (not), and an exported symbol becoming private. Assert \`is_breaking\`
  for each and assert the change_kind. Read the real implementation and test what it
  actually promises.
- \`diff_symbols\` end-to-end across a rename.
- history.py smoke tests against the throwaway repo: \`file_churn\` counts the commits you
  made, \`recent_fix_commits\` matches a commit you deliberately titled "fix: ...",
  \`commit_features\` returns the documented keys with sane values, \`co_change\` finds a
  pair you committed together 3 times, and every history function returns empty (not an
  exception) on a shallow clone or an empty repo.

test_api_facade.py — READ ${PKG}/api.py (just written) and ${PKG}/embeddings/chunking.py.
Cover:
- \`parse_source\` with an explicit language and with language inferred from the path;
  unknown extension returns None or an empty ParsedFile per the real contract.
- \`parse_file\` on a real fixture file; on a nonexistent path; on a binary file.
- \`analyze_repository\` on the fixture repo (use the shared \`analysis\` fixture where
  possible to keep the suite fast): assert the EXACT file count, that every expected
  fixture file is present, that \`stats\` (IndexStats) is fully populated and internally
  consistent (symbol count equals the sum over files, etc.), that \`errors\` is empty for
  a clean repo, and that \`graph\` is built.
- flag behaviour: \`compute_metrics=False\`, \`detect_endpoints=False\`, \`link_tests=False\`
  each genuinely skip their stage and are cheaper/emptier.
- \`progress\` callback is invoked with monotonic, sane \`(stage, done, total)\` values.
- \`paths=[...]\` restricts the analysis to a subset.
- **resilience**: a repo containing a file with invalid UTF-8, a syntactically broken
  Python file, a 0-byte file and an unknown extension still analyses successfully and
  records the problems in \`errors\` without raising. This is the guarantee the whole
  pipeline rests on.
- \`analyze_changed\` incremental path: analyse a tmp repo, change one file, and assert only
  that file was re-parsed while the others are the SAME objects/content, and that the
  returned SymbolChanges are correct.
- \`chunk_symbols\`/\`chunk_repository\`: one chunk per symbol, stable \`chunk_id\` across
  two runs, \`context_header\` present and containing the language + path + symbol name,
  an oversized symbol split on blank-line boundaries, and a symbol-less config file
  yielding a \`file_window\` chunk.
- \`import codelens_analyzer\` exposes the facade names via the package root, and
  \`__all__\` is sorted and complete.`, { label: 'test-diff-facade', phase: 'Runner + tests' })

const wave2 = await parallel([runner, testJsTs, testResolverGraph, testMetrics, testDiffApi])
log(`Runner + 8 test modules done (${wave2.filter(Boolean).length}/5 agents reported)`)

const RUNNER_NOTES = String(wave2[0] || '').slice(0, 3000)

// ===========================================================================
// PHASE 3 — the static-analysis tests, which need runner.py to exist
// ===========================================================================
phase('Static-analysis tests')

const testSa = await agent(`${TEST_PREAMBLE}

=== NOTES FROM THE STATIC-ANALYSIS RUNNER AGENT ===
${RUNNER_NOTES}

YOUR ASSIGNMENT: create ONLY ${TESTS}/test_static_analysis.py

READ every module in ${PKG}/static_analysis/ — base.py, normalizer.py, runner.py and all
six adapters were just written. Test what they REALLY do.

The hard constraint: **this suite must pass on a machine with no network and no external
linters.** ruff and mypy ARE in the venv; semgrep, eslint, npm and pip-audit are probably
NOT. So structure the module in three layers:

1. PURE-FUNCTION TESTS (always run, no binary needed) — this is where most of the value is:
   - \`build_safe_env\`: PATH survives, arbitrary inherited vars are stripped, NO_COLOR/CI/
     PYTHONDONTWRITEBYTECODE are set, \`NODE_OPTIONS\` is emptied.
   - \`relative_path\`, \`parse_json_bytes\` (valid, invalid, empty, BOM, trailing garbage),
     \`iter_json_objects\` (JSON Lines with a blank line and a broken line in the middle).
   - normalizer: \`to_severity\` and \`to_category\` over a parametrized table covering each
     tool's real mapping keys; \`severity_rank\`/\`severity_at_least\`/\`max_severity\`;
     \`normalize_message\` strips line references and volatile hex tokens.
   - \`finding_fingerprint\`: **stable when only the line number changes** (that is the
     whole point — a shifted line must not create a duplicate comment) but different when
     the rule, path or message changes. Assert both directions explicitly.
   - \`dedupe\` collapses two findings with the same fingerprint and keeps distinct ones;
     \`merge\`, \`sort_findings\` (severity-desc then path/line), \`group_by_path\`,
     \`summarize\`.
   - **\`filter_to_changed_lines\` — the most important function here.** A PR comment must
     only surface issues on lines the PR touched, plus a small context window. Test:
     a finding exactly on a changed line is kept; one \`context\` lines away is kept; one
     \`context+1\` away is dropped; a finding in a file the PR did not touch is dropped;
     a multi-line finding whose span merely OVERLAPS the changed range is kept; and
     \`context=0\` is honoured. Also test it via \`changed_lines_from_diff(DiffResult)\`.
2. ADAPTER TESTS WITH RECORDED OUTPUT (always run) — the parsing logic is the risky part
   and needs no binary. For EACH of the six adapters, feed a realistic captured JSON
   payload straight into \`parse_output(stdout, stderr, returncode, root)\` and assert the
   ToolFindings: rule ids, severities, categories, paths made repo-relative, line/column,
   and the interesting bits landing in \`raw\` (ruff's fix availability, mypy's error code,
   semgrep's CWE, npm-audit's GHSA id + fixAvailable, pip-audit's fix_versions, eslint's
   \`fatal\` parse error). Also assert each adapter tolerates empty output, malformed JSON
   and a nonzero returncode without raising. Keep the payloads small but structurally
   faithful to the real tool output, and cite the tool version each shape comes from.
   Cover \`precheck\` too: eslint skips a repo with no config, npm-audit skips a repo with
   no lockfile, pip-audit skips a repo with no requirements file.
3. INTEGRATION TESTS (conditional) — use a helper that skips when a tool
   \`is_available()\` is False:
   - ruff and mypy really run over a tmp file with a deliberate violation and produce at
     least one finding with the expected rule id.
   - \`available_tools()\` / \`tool_versions()\` return coherent data.
   - \`run_tools\` on the fixture repo: \`tools_run\` + \`skipped\` together account for
     EVERY tool in \`ALL_TOOLS\` (nothing silently vanishes), duration is recorded,
     findings are deduped and sorted, and an unavailable tool appears in \`skipped\` with a
     reason rather than raising.
   - \`run_tools\` with a tiny \`deadline\` marks the un-run tools skipped rather than
     hanging or raising.
   - \`run_tools_on_diff\` only reports findings on changed lines.
   - a deliberately broken fake StaticTool subclass whose \`build_command\` raises becomes a
     failed ToolRun, and does not take down the other tools.

Also assert the safety guarantees in code where you can: no adapter's \`build_command\`
output contains an install-capable flag, every command is \`shell=False\`-safe (argv list,
no shell metacharacters), and \`npm audit\` always carries \`--package-lock-only\` while
\`npx eslint\` always carries \`--no-install\`. Those are contract-level invariants worth
locking down with a test.`, { label: 'test-static-analysis', phase: 'Static-analysis tests' })

log('Static-analysis tests written')

// ===========================================================================
// PHASE 4 — run the real suite and repair until green
// ===========================================================================
phase('Verify + repair')

const VERIFY_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['passed', 'failed', 'errors', 'skipped', 'all_green', 'summary', 'remaining'],
  properties: {
    passed: { type: 'integer', description: 'pytest passed count' },
    failed: { type: 'integer', description: 'pytest failed count' },
    errors: { type: 'integer', description: 'pytest error count' },
    skipped: { type: 'integer', description: 'pytest skipped count' },
    all_green: { type: 'boolean', description: 'true only when failed==0 and errors==0' },
    summary: { type: 'string', description: 'what you fixed, and the final pytest one-line summary verbatim' },
    remaining: { type: 'string', description: 'failures still outstanding and why, or "none"' },
  },
}

const repairBrief = (round) => `${PREAMBLE}

YOUR ASSIGNMENT: repair round ${round}. The analyzer's remaining modules and 9 test modules
were just written by 10 parallel agents that could not see each other's code. Your job is to
make the WHOLE suite green.

Run, from ${ROOT}/analyzer:
    ${PY} -m pytest -q
(and \`${PY} -m pytest -q -x --tb=short\` or a single node id to zoom in).

Then FIX every failure and every collection error. Rules for deciding what to change:
- A test that encodes a WRONG expectation about the fixture repo (a count that is off by
  one, a qualified name that does not exist, an assumed API that differs from the real
  signature) -> fix the TEST to match reality.
- A test that reveals a genuine defect in an analyzer module (a crash, a wrong edge
  direction, an off-by-one in a line span, an unhandled shape) -> fix the MODULE. That is
  the whole point of writing the tests.
- Duplicated helpers or contradictory conventions between the sibling agents' modules ->
  reconcile them, keeping the version that matches build-contract.md.
- A vacuous test (\`assert x is not None\`, \`assert len(y) >= 0\`) -> strengthen it into a
  real assertion, do not delete it.
- NEVER delete or \`xfail\` a test to make the suite pass, and never weaken an assertion
  just to get green. If something genuinely cannot pass in this environment, convert it to
  a documented, CONDITIONAL \`pytest.skip\` with a precise reason.
- The 122 pre-existing tests in test_languages.py, test_python_parser.py and
  test_security_limits.py must still pass. Do not regress them.

Then run the quality gates and fix what they report in the files this build touched
(do NOT reformat the whole package):
    cd ${ROOT}/analyzer && ${PY} -m ruff check codelens_analyzer tests
    cd ${ROOT}/analyzer && ${PY} -m ruff format --check codelens_analyzer tests
(read ${ROOT}/pyproject.toml or ${ROOT}/analyzer/pyproject.toml first for the configured
rules; if \`ruff format\` disagrees with the existing house style, trust the config.)

Finally re-run the full suite and report the REAL numbers. Do not report success you did
not observe: paste the actual pytest summary line into \`summary\`. If failures remain,
list them precisely in \`remaining\` so the next round can continue.`

let verify = await agent(repairBrief(1), {
  label: 'repair-round-1', phase: 'Verify + repair', schema: VERIFY_SCHEMA, effort: 'high',
})
log(`Round 1: ${verify ? verify.passed : '?'} passed, ${verify ? verify.failed : '?'} failed, ${verify ? verify.errors : '?'} errors`)

let round = 1
while (verify && !verify.all_green && round < 4) {
  round += 1
  log(`Suite not green — repair round ${round}. Outstanding: ${String(verify.remaining).slice(0, 300)}`)
  verify = await agent(`${repairBrief(round)}

=== WHAT THE PREVIOUS ROUND REPORTED ===
Result: ${verify.passed} passed, ${verify.failed} failed, ${verify.errors} errors, ${verify.skipped} skipped
What it did: ${verify.summary}
STILL OUTSTANDING (start here): ${verify.remaining}

Do not re-do work that is already done. Go straight at the outstanding failures.`, {
    label: `repair-round-${round}`, phase: 'Verify + repair', schema: VERIFY_SCHEMA, effort: 'high',
  })
  log(`Round ${round}: ${verify ? verify.passed : '?'} passed, ${verify ? verify.failed : '?'} failed, ${verify ? verify.errors : '?'} errors`)
}

if (verify && !verify.all_green) {
  log(`WARNING: suite still not green after ${round} rounds — see the returned "remaining" field`)
}

return {
  analyzerComplete: Boolean(verify && verify.all_green),
  repairRounds: round,
  pytest: verify ? {
    passed: verify.passed, failed: verify.failed, errors: verify.errors, skipped: verify.skipped,
    summary: verify.summary, remaining: verify.remaining,
  } : null,
  agentReports: {
    gaps: gaps.map((r, i) => `[${['git-history', 'lint-tools', 'security-tools', 'api-facade'][i]}] ${String(r || 'NO REPORT').slice(0, 900)}`),
    wave2: wave2.map((r, i) => `[${['sa-runner', 'test-jsts-endpoints', 'test-resolver-graph', 'test-metrics-tests', 'test-diff-facade'][i]}] ${String(r || 'NO REPORT').slice(0, 700)}`),
    staticAnalysisTests: String(testSa || 'NO REPORT').slice(0, 900),
  },
}
