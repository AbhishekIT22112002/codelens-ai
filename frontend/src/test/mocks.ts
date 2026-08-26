/**
 * Typed fixture builders for the CodeLens wire types.
 *
 * Every builder returns a **complete, valid** object of its API type — every field the
 * OpenAPI schema marks `required`, plus realistic values for the optional ones — and takes a
 * `Partial<T>` of overrides so a test states only the field it is about:
 *
 * ```ts
 * const finding = makeFinding({ severity: "critical", confidence: 0.94 });
 * const analysis = makePRAnalysis({ risk_score: 87, risk_level: "critical" });
 * ```
 *
 * ## Rules these fixtures follow
 *
 * - **snake_case, always.** These are wire shapes; a camelCased fixture would let a test pass
 *   against a field the API does not send.
 * - **Deterministic.** No `Math.random`, no `Date.now`. Ids are fixed UUIDs and timestamps are
 *   anchored to {@link FIXTURE_NOW}, so a snapshot or a relative-time assertion is stable.
 *   Pair a relative-time assertion with `vi.setSystemTime(FIXTURE_NOW)`.
 * - **Internally consistent.** A finding's `pull_request_id` matches the pull request's `id`,
 *   an analysis's `pull_request_id` matches too, and the graph's edges reference nodes that
 *   exist — so a component that joins two fixtures does not silently render an empty state.
 *
 * Ids are literal, readable UUIDs rather than generated ones: when an assertion fails, a
 * diff containing `…-0000-0000-0000-…repo` says which fixture it came from.
 */

import type {
  Citation,
  Conversation,
  Finding,
  GraphEdge,
  GraphNode,
  GraphResponse,
  Job,
  Message,
  Page,
  PRAnalysis,
  PullRequest,
  PullRequestDetail,
  Repository,
  RepositoryDetail,
  SearchHit,
  SearchResponse,
  UUID,
} from "@/types";

/* ========================================================================== */
/* Anchors                                                                    */
/* ========================================================================== */

/**
 * The instant every fixture timestamp is measured from.
 *
 * `2026-03-01T12:00:00Z`. A test that asserts on `formatRelativeTime` or `<TimeAgo>` should
 * freeze the clock here first: `vi.setSystemTime(FIXTURE_NOW)`.
 */
export const FIXTURE_NOW = new Date("2026-03-01T12:00:00.000Z");

/** ISO-8601 string for `FIXTURE_NOW` shifted by `minutes` (negative is in the past). */
export function fixtureTime(minutes: number): string {
  return new Date(FIXTURE_NOW.getTime() + minutes * 60_000).toISOString();
}

/** Stable ids, so a failing diff names the fixture it came from. */
export const FIXTURE_IDS = {
  organization: "0a000000-0000-4000-8000-000000000001" as UUID,
  installation: "0b000000-0000-4000-8000-000000000002" as UUID,
  repository: "11111111-1111-4111-8111-111111111111" as UUID,
  repositoryVersion: "1e111111-1111-4111-8111-111111111112" as UUID,
  pullRequest: "22222222-2222-4222-8222-222222222222" as UUID,
  analysis: "33333333-3333-4333-8333-333333333333" as UUID,
  finding: "44444444-4444-4444-8444-444444444444" as UUID,
  job: "55555555-5555-4555-8555-555555555555" as UUID,
  symbol: "66666666-6666-4666-8666-666666666666" as UUID,
  conversation: "77777777-7777-4777-8777-777777777777" as UUID,
  message: "88888888-8888-4888-8888-888888888888" as UUID,
  user: "99999999-9999-4999-8999-999999999999" as UUID,
} as const;

const SHA_BASE = "b6a1f0c3d2e4958677a0b1c2d3e4f5a6b7c8d9e0";
const SHA_HEAD = "c7b20194e3f5a69788b1c2d3e4f5a6b7c8d9e0f1";

/* ========================================================================== */
/* Repositories                                                               */
/* ========================================================================== */

/** A connected repository, as `GET /repositories` returns it. */
export function makeRepository(overrides: Partial<Repository> = {}): Repository {
  return {
    id: FIXTURE_IDS.repository,
    organization_id: FIXTURE_IDS.organization,
    installation_id: FIXTURE_IDS.installation,
    github_repo_id: 480123456,
    full_name: "acme/payments-api",
    name: "payments-api",
    owner: "acme",
    default_branch: "main",
    is_private: true,
    clone_url: "https://github.com/acme/payments-api.git",
    html_url: "https://github.com/acme/payments-api",
    primary_language: "python",
    is_active: true,
    analysis_enabled: true,
    last_indexed_at: fixtureTime(-42),
    last_indexed_sha: SHA_BASE,
    risk_profile_id: null,
    settings: {},
    created_at: fixtureTime(-60 * 24 * 30),
    updated_at: fixtureTime(-42),
    ...overrides,
  };
}

/** `GET /repositories/{id}` — the repository plus its dashboard summary. */
export function makeRepositoryDetail(
  overrides: Partial<RepositoryDetail> = {},
): RepositoryDetail {
  return {
    ...makeRepository(),
    latest_version: {
      id: FIXTURE_IDS.repositoryVersion,
      repository_id: FIXTURE_IDS.repository,
      commit_sha: SHA_BASE,
      branch: "main",
      status: "indexed",
      is_baseline: true,
      parent_version_id: null,
      file_count: 412,
      symbol_count: 3_874,
      relationship_count: 9_215,
      indexed_at: fixtureTime(-42),
      duration_ms: 74_500,
      error: null,
      created_at: fixtureTime(-45),
      updated_at: fixtureTime(-42),
    },
    stats: {
      files: 412,
      symbols: 3_874,
      relationships: 9_215,
      languages: { python: 318, typescript: 71, yaml: 23 },
      loc: 61_402,
    },
    open_pr_count: 7,
    last_analysis: null,
    ...overrides,
  };
}

/* ========================================================================== */
/* Pull requests                                                              */
/* ========================================================================== */

/** A pull request as it appears in a list view — `changed_files` is a **count**. */
export function makePullRequest(overrides: Partial<PullRequest> = {}): PullRequest {
  return {
    id: FIXTURE_IDS.pullRequest,
    repository_id: FIXTURE_IDS.repository,
    github_pr_id: 1_902_334_501,
    number: 481,
    title: "Rework draft calculation to use the new voyage service",
    body: "Splits `calculate_draft` into a pure calculator and an IO shell.",
    author_login: "rmarquez",
    author_avatar_url: "https://avatars.githubusercontent.com/u/1024",
    base_ref: "main",
    head_ref: "feat/draft-calculator",
    base_sha: SHA_BASE,
    head_sha: SHA_HEAD,
    status: "open",
    is_draft: false,
    additions: 214,
    deletions: 96,
    html_url: "https://github.com/acme/payments-api/pull/481",
    opened_at: fixtureTime(-180),
    closed_at: null,
    merged_at: null,
    created_at: fixtureTime(-180),
    updated_at: fixtureTime(-12),
    risk_score: 72,
    risk_level: "high",
    analysis_status: "completed",
    findings_count: 6,
    changed_files: 9,
    ...overrides,
  };
}

/** `GET /pull-requests/{id}` — `changed_files` is the file **list** here, not a count. */
export function makePullRequestDetail(
  overrides: Partial<PullRequestDetail> = {},
): PullRequestDetail {
  const base = makePullRequest();
  const { changed_files: _count, ...rest } = base;
  return {
    ...rest,
    latest_analysis: makePRAnalysis(),
    findings: [makeFinding()],
    changed_files: [
      {
        path: "src/services/draft.py",
        change_type: "modified",
        additions: 121,
        deletions: 64,
        is_test: false,
        changed_symbols: ["services.draft.calculate_draft"],
        old_path: null,
      },
      {
        path: "tests/services/test_draft.py",
        change_type: "added",
        additions: 93,
        deletions: 0,
        is_test: true,
        changed_symbols: [],
        old_path: null,
      },
    ],
    ...overrides,
  };
}

/* ========================================================================== */
/* Analysis and findings                                                      */
/* ========================================================================== */

/** The full result of analysing one pull-request head commit. */
export function makePRAnalysis(overrides: Partial<PRAnalysis> = {}): PRAnalysis {
  return {
    id: FIXTURE_IDS.analysis,
    pull_request_id: FIXTURE_IDS.pullRequest,
    repository_id: FIXTURE_IDS.repository,
    analysis_job_id: FIXTURE_IDS.job,
    base_sha: SHA_BASE,
    head_sha: SHA_HEAD,
    status: "completed",
    risk_score: 72,
    risk_level: "high",
    risk_breakdown: {
      dependency_impact: 84,
      complexity: 61,
      change_size: 45,
      historical_churn: 70,
      test_coverage: 88,
      security: 12,
      weights: {
        dependency_impact: 0.3,
        complexity: 0.15,
        change_size: 0.1,
        historical_churn: 0.15,
        test_coverage: 0.2,
        security: 0.1,
      },
      total: 72,
      level: "high",
      explanations: {
        dependency_impact: "31 symbols across 9 files depend on the changed code.",
        test_coverage: "2 of 5 changed symbols have no linked test.",
      },
    },
    ml_defect_probability: 0.41,
    blast_radius: 31,
    files_changed: 9,
    symbols_changed: 5,
    symbols_affected: 31,
    apis_affected: 2,
    tests_affected: 4,
    findings_count: 6,
    published_findings_count: 4,
    summary_markdown:
      "## Risk\n\n`calculate_draft()` changed its signature and 3 of 4 callers were updated.",
    impact_graph: {},
    signals: {
      files_changed: 9,
      lines_added: 214,
      lines_removed: 96,
      symbols_changed: 5,
      symbols_affected: 31,
      direct_dependents: 12,
      indirect_dependents: 19,
      apis_affected: 2,
      tests_affected: 4,
      tests_changed: 1,
      max_complexity: 24,
      avg_complexity: 6.2,
      complexity_delta: 3,
      max_fan_in: 12,
      cycles_touched: 0,
      churn_score: 68,
      hotspot_score: 74,
      test_coverage_ratio: 0.6,
      missing_test_symbols: ["services.draft.normalise_units"],
      security_findings: 0,
      critical_security_findings: 0,
      vulnerable_dependencies: 0,
      signature_changes: [],
      deleted_public_symbols: [],
      blast_radius: 31,
      tools_skipped: ["semgrep"],
    },
    llm_model: "qwen2.5-coder:3b",
    llm_tokens_in: 8_412,
    llm_tokens_out: 1_106,
    llm_cost_usd: 0,
    duration_ms: 41_800,
    check_run_id: 30_112_884,
    error: null,
    created_at: fixtureTime(-14),
    completed_at: fixtureTime(-12),
    updated_at: fixtureTime(-12),
    findings_summary: { critical: 1, high: 2, medium: 1, low: 2 },
    ...overrides,
  };
}

/** A persisted finding, complete with the evidence that makes it trustworthy. */
export function makeFinding(overrides: Partial<Finding> = {}): Finding {
  return {
    id: FIXTURE_IDS.finding,
    pr_analysis_id: FIXTURE_IDS.analysis,
    pull_request_id: FIXTURE_IDS.pullRequest,
    repository_id: FIXTURE_IDS.repository,
    symbol_id: FIXTURE_IDS.symbol,
    file_path: "src/services/draft.py",
    line: 142,
    end_line: 168,
    severity: "high",
    confidence: 0.92,
    category: "breaking_change",
    source: "graph_analysis",
    status: "published",
    title: "calculate_draft() changed its signature",
    message:
      "The `tolerance` parameter was removed. 3 call sites were detected and only 2 were updated.",
    explanation:
      "`calculate_draft` is called from **3** places. `finalize_voyage` still passes `tolerance=`, which will raise `TypeError` at runtime.",
    evidence: [
      "src/services/voyage.py:88 calls calculate_draft(tolerance=0.5)",
      "src/api/routes/draft.py:31 calls calculate_draft(cargo, vessel)",
      "signature: calculate_draft(cargo, vessel) — was (cargo, vessel, tolerance=0.0)",
    ],
    suggested_action: "Update `finalize_voyage` to stop passing `tolerance`, or restore it.",
    suggested_tests: ["tests/services/test_voyage.py::test_finalize_voyage_uses_new_signature"],
    rule_id: null,
    dedupe_key: "breaking_change:src/services/draft.py:calculate_draft:signature",
    github_comment_id: 1_744_902_113,
    published_at: fixtureTime(-11),
    created_at: fixtureTime(-12),
    ...overrides,
  };
}

/* ========================================================================== */
/* Jobs                                                                       */
/* ========================================================================== */

/** An asynchronous analysis job. Defaults to mid-pipeline, not finished. */
export function makeJob(overrides: Partial<Job> = {}): Job {
  return {
    id: FIXTURE_IDS.job,
    job_type: "pull_request_analysis",
    status: "risk_analysis",
    progress: 65,
    stage: "risk_analysis",
    attempt: 1,
    max_attempts: 3,
    commit_sha: SHA_HEAD,
    error: null,
    queued_at: fixtureTime(-3),
    started_at: fixtureTime(-2),
    completed_at: null,
    duration_ms: null,
    repository_id: FIXTURE_IDS.repository,
    pull_request_id: FIXTURE_IDS.pullRequest,
    ...overrides,
  };
}

/* ========================================================================== */
/* Dependency graph                                                           */
/* ========================================================================== */

/** One graph node. `id` uses the analyzer's `"{file_path}::{qualified_name}"` form. */
export function makeGraphNode(overrides: Partial<GraphNode> = {}): GraphNode {
  return {
    id: "src/services/draft.py::services.draft.calculate_draft",
    label: "calculate_draft",
    qualified_name: "services.draft.calculate_draft",
    type: "function",
    file_path: "src/services/draft.py",
    language: "python",
    loc: 27,
    complexity: 9,
    fan_in: 3,
    fan_out: 4,
    is_changed: true,
    is_impacted: false,
    depth: 0,
    risk: 72,
    ...overrides,
  };
}

/** One directed edge. */
export function makeGraphEdge(overrides: Partial<GraphEdge> = {}): GraphEdge {
  return {
    id: "e1",
    source: "src/services/draft.py::services.draft.calculate_draft",
    target: "src/services/voyage.py::services.voyage.finalize_voyage",
    type: "calls",
    confidence: 1,
    line: 88,
    ...overrides,
  };
}

/**
 * A small, internally consistent graph slice: four nodes, three `calls` edges, no cycles.
 *
 * Every edge endpoint exists in `nodes`, so a renderer that drops edges with unknown
 * endpoints still shows all three.
 */
export function makeGraphResponse(overrides: Partial<GraphResponse> = {}): GraphResponse {
  const root = makeGraphNode();
  const voyage = makeGraphNode({
    id: "src/services/voyage.py::services.voyage.finalize_voyage",
    label: "finalize_voyage",
    qualified_name: "services.voyage.finalize_voyage",
    file_path: "src/services/voyage.py",
    is_changed: false,
    is_impacted: true,
    depth: 1,
    fan_in: 2,
    fan_out: 1,
    risk: 54,
  });
  const route = makeGraphNode({
    id: "src/api/routes/draft.py::api.routes.draft.post_draft",
    label: "post_draft",
    qualified_name: "api.routes.draft.post_draft",
    type: "api_endpoint",
    file_path: "src/api/routes/draft.py",
    is_changed: false,
    is_impacted: true,
    depth: 1,
    fan_in: 0,
    fan_out: 2,
    risk: 38,
  });
  const test = makeGraphNode({
    id: "tests/services/test_draft.py::tests.services.test_draft.test_calculate_draft",
    label: "test_calculate_draft",
    qualified_name: "tests.services.test_draft.test_calculate_draft",
    file_path: "tests/services/test_draft.py",
    type: "function",
    is_changed: false,
    is_impacted: true,
    depth: 1,
    fan_in: 0,
    fan_out: 1,
    risk: 5,
  });

  return {
    nodes: [root, voyage, route, test],
    edges: [
      makeGraphEdge({ id: "e1", source: voyage.id, target: root.id, type: "calls", line: 88 }),
      makeGraphEdge({ id: "e2", source: route.id, target: root.id, type: "calls", line: 31 }),
      makeGraphEdge({ id: "e3", source: test.id, target: root.id, type: "tests", line: 14 }),
    ],
    stats: { node_count: 4, edge_count: 3, max_depth: 1, cycle_count: 0 },
    truncated: false,
    cycles: [],
    ...overrides,
  };
}

/* ========================================================================== */
/* Assistant                                                                  */
/* ========================================================================== */

/** A grounded source reference backing part of an assistant answer. */
export function makeCitation(overrides: Partial<Citation> = {}): Citation {
  return {
    file_path: "src/services/draft.py",
    start_line: 42,
    end_line: 87,
    symbol: "services.draft.calculate_draft",
    snippet:
      "def calculate_draft(cargo: Cargo, vessel: Vessel) -> Draft:\n    total = cargo.weight + vessel.ballast\n    return Draft(total / vessel.area)",
    score: 0.87,
    ...overrides,
  };
}

/** An assistant conversation scoped to one repository. */
export function makeConversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: FIXTURE_IDS.conversation,
    repository_id: FIXTURE_IDS.repository,
    user_id: FIXTURE_IDS.user,
    title: "Where is authentication implemented?",
    message_count: 4,
    created_at: fixtureTime(-120),
    updated_at: fixtureTime(-30),
    ...overrides,
  };
}

/** One turn in a conversation. Defaults to the assistant's grounded answer. */
export function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: FIXTURE_IDS.message,
    conversation_id: FIXTURE_IDS.conversation,
    role: "assistant",
    content:
      "Authentication lives in `src/core/security.py`. Tokens are minted by `create_access_token` and verified by the `get_current_user` dependency.",
    citations: [makeCitation()],
    tokens_in: 4_120,
    tokens_out: 318,
    model: "qwen2.5-coder:3b",
    created_at: fixtureTime(-30),
    ...overrides,
  };
}

/* ========================================================================== */
/* Search                                                                     */
/* ========================================================================== */

/** One search hit. Defaults to a keyword symbol match. */
export function makeSearchHit(overrides: Partial<SearchHit> = {}): SearchHit {
  return {
    id: FIXTURE_IDS.symbol,
    kind: "symbol",
    name: "calculate_draft",
    qualified_name: "services.draft.calculate_draft",
    file_path: "src/services/draft.py",
    language: "python",
    symbol_type: "function",
    symbol_id: FIXTURE_IDS.symbol,
    start_line: 42,
    end_line: 87,
    score: 0.91,
    snippet: "def calculate_draft(cargo: Cargo, vessel: Vessel) -> Draft:",
    highlights: ["calculate_draft"],
    ...overrides,
  };
}

/** A search envelope. Defaults to one keyword hit. */
export function makeSearchResponse(overrides: Partial<SearchResponse> = {}): SearchResponse {
  return {
    items: [makeSearchHit()],
    total: 1,
    took_ms: 14,
    mode: "keyword",
    ...overrides,
  };
}

/* ========================================================================== */
/* Envelopes                                                                  */
/* ========================================================================== */

/**
 * Wrap items in the API's `Page[T]` envelope, computing `pages` the way the server does.
 *
 * @param items The rows for this page.
 * @param overrides Override `total`, `page` or `page_size` to describe a slice of a
 * larger result set.
 */
export function makePage<T>(items: T[], overrides: Partial<Page<T>> = {}): Page<T> {
  const pageSize = overrides.page_size ?? Math.max(1, items.length);
  const total = overrides.total ?? items.length;
  return {
    items,
    total,
    page: 1,
    page_size: pageSize,
    pages: Math.ceil(total / pageSize),
    ...overrides,
  };
}
