/**
 * Design-system constants for CodeLens AI.
 *
 * Every literal in this module mirrors an enum value from the build contract
 * (`docs/engineering/build-contract.md`, section 2). The API is snake_case and
 * these values are compared against API payloads verbatim — never camelCase them.
 *
 * Tailwind class strings are written out in full so the JIT scanner can see them.
 */

/* -------------------------------------------------------------------------- */
/* Application                                                                 */
/* -------------------------------------------------------------------------- */

/** Product name, overridable through `VITE_APP_NAME`. */
export const APP_NAME = import.meta.env.VITE_APP_NAME ?? "CodeLens AI";

/** localStorage key holding `"light" | "dark" | "system"`; read by the FOUC script. */
export const THEME_STORAGE_KEY = "codelens-theme";

/** Default poll interval for in-flight analysis jobs (ms). */
export const POLL_INTERVAL_MS = 2000;

/** Poll interval for background list views that only need eventual freshness (ms). */
export const POLL_INTERVAL_IDLE_MS = 15000;

/** Maximum wall-clock time a client keeps polling a single job before giving up (ms). */
export const POLL_TIMEOUT_MS = 15 * 60 * 1000;

/**
 * Default page size used by paginated endpoints (`Page[T]`).
 *
 * 100, not 20, and the reason is a real defect rather than a preference. Language,
 * risk and index-state filters on the repositories page are applied client-side to
 * the rows already fetched, and the dashboard aggregates open pull requests by
 * querying each repository it has loaded. At 20 rows, an account with 48 connected
 * repositories filtered two thirds of them invisibly and hid pull requests on any
 * repository past the first page.
 *
 * This is a mitigation, not the fix. The fix is server-side filtering plus an
 * organisation-wide aggregate endpoint; until those exist, a page large enough to
 * hold a realistic account keeps the behaviour honest.
 */
export const DEFAULT_PAGE_SIZE = 100;

/** Debounce applied to search-as-you-type inputs (ms). */
export const SEARCH_DEBOUNCE_MS = 250;

/* -------------------------------------------------------------------------- */
/* Shared tone shape                                                           */
/* -------------------------------------------------------------------------- */

/** Presentation bundle for a semantic colour token. */
export interface ToneStyle {
  /** Human-readable label, e.g. `"Critical"`. */
  readonly label: string;
  /** Solid background utility. */
  readonly bg: string;
  /** Tinted background utility for badges and rows. */
  readonly bgSoft: string;
  /** Foreground/text utility matching the tint. */
  readonly text: string;
  /** Border utility matching the tint. */
  readonly border: string;
  /** Small status dot utility. */
  readonly dot: string;
  /** Focus/emphasis ring utility. */
  readonly ring: string;
  /** Complete badge class string (border + tint + text). */
  readonly badge: string;
  /** Raw CSS colour, for SVG/Recharts/React Flow where classes do not apply. */
  readonly cssVar: string;
}

/* -------------------------------------------------------------------------- */
/* Risk levels — RiskLevel                                                     */
/* -------------------------------------------------------------------------- */

/** `RiskLevel` values, ordered from least to most severe. */
export const RISK_LEVELS = ["low", "medium", "high", "critical"] as const;

/** Union of the `RiskLevel` enum values. */
export type RiskLevelValue = (typeof RISK_LEVELS)[number];

/** Tailwind + CSS presentation for each risk level. */
export const RISK_COLORS: Record<RiskLevelValue, ToneStyle> = {
  low: {
    label: "Low",
    bg: "bg-risk-low",
    bgSoft: "bg-risk-low/10",
    text: "text-risk-low",
    border: "border-risk-low/30",
    dot: "bg-risk-low",
    ring: "ring-risk-low/40",
    badge: "border-risk-low/30 bg-risk-low/10 text-risk-low",
    cssVar: "hsl(var(--risk-low))",
  },
  medium: {
    label: "Medium",
    bg: "bg-risk-medium",
    bgSoft: "bg-risk-medium/10",
    text: "text-risk-medium",
    border: "border-risk-medium/30",
    dot: "bg-risk-medium",
    ring: "ring-risk-medium/40",
    badge: "border-risk-medium/30 bg-risk-medium/10 text-risk-medium",
    cssVar: "hsl(var(--risk-medium))",
  },
  high: {
    label: "High",
    bg: "bg-risk-high",
    bgSoft: "bg-risk-high/10",
    text: "text-risk-high",
    border: "border-risk-high/30",
    dot: "bg-risk-high",
    ring: "ring-risk-high/40",
    badge: "border-risk-high/30 bg-risk-high/10 text-risk-high",
    cssVar: "hsl(var(--risk-high))",
  },
  critical: {
    label: "Critical",
    bg: "bg-risk-critical",
    bgSoft: "bg-risk-critical/10",
    text: "text-risk-critical",
    border: "border-risk-critical/30",
    dot: "bg-risk-critical",
    ring: "ring-risk-critical/40",
    badge: "border-risk-critical/30 bg-risk-critical/10 text-risk-critical",
    cssVar: "hsl(var(--risk-critical))",
  },
};

/** Inclusive upper bound of each risk band (contract section 2). */
export const RISK_SCORE_BOUNDS: Record<RiskLevelValue, number> = {
  low: 30,
  medium: 60,
  high: 80,
  critical: 100,
};

/* -------------------------------------------------------------------------- */
/* Severity — Severity                                                         */
/* -------------------------------------------------------------------------- */

/** `Severity` values, ordered from least to most severe. */
export const SEVERITY_LEVELS = ["info", "low", "medium", "high", "critical"] as const;

/** Union of the `Severity` enum values. */
export type SeverityValue = (typeof SEVERITY_LEVELS)[number];

/** Tailwind + CSS presentation for each finding severity. */
export const SEVERITY_COLORS: Record<SeverityValue, ToneStyle> = {
  info: {
    label: "Info",
    bg: "bg-severity-info",
    bgSoft: "bg-severity-info/10",
    text: "text-severity-info",
    border: "border-severity-info/30",
    dot: "bg-severity-info",
    ring: "ring-severity-info/40",
    badge: "border-severity-info/30 bg-severity-info/10 text-severity-info",
    cssVar: "hsl(var(--severity-info))",
  },
  low: {
    label: "Low",
    bg: "bg-severity-low",
    bgSoft: "bg-severity-low/10",
    text: "text-severity-low",
    border: "border-severity-low/30",
    dot: "bg-severity-low",
    ring: "ring-severity-low/40",
    badge: "border-severity-low/30 bg-severity-low/10 text-severity-low",
    cssVar: "hsl(var(--severity-low))",
  },
  medium: {
    label: "Medium",
    bg: "bg-severity-medium",
    bgSoft: "bg-severity-medium/10",
    text: "text-severity-medium",
    border: "border-severity-medium/30",
    dot: "bg-severity-medium",
    ring: "ring-severity-medium/40",
    badge: "border-severity-medium/30 bg-severity-medium/10 text-severity-medium",
    cssVar: "hsl(var(--severity-medium))",
  },
  high: {
    label: "High",
    bg: "bg-severity-high",
    bgSoft: "bg-severity-high/10",
    text: "text-severity-high",
    border: "border-severity-high/30",
    dot: "bg-severity-high",
    ring: "ring-severity-high/40",
    badge: "border-severity-high/30 bg-severity-high/10 text-severity-high",
    cssVar: "hsl(var(--severity-high))",
  },
  critical: {
    label: "Critical",
    bg: "bg-severity-critical",
    bgSoft: "bg-severity-critical/10",
    text: "text-severity-critical",
    border: "border-severity-critical/30",
    dot: "bg-severity-critical",
    ring: "ring-severity-critical/40",
    badge: "border-severity-critical/30 bg-severity-critical/10 text-severity-critical",
    cssVar: "hsl(var(--severity-critical))",
  },
};

/** Emoji used in GitHub-style summaries, mirroring the backend review renderer. */
export const SEVERITY_EMOJI: Record<SeverityValue, string> = {
  info: "🔵",
  low: "🟢",
  medium: "🟡",
  high: "🟠",
  critical: "🔴",
};

/* -------------------------------------------------------------------------- */
/* Relationships — RelationshipType                                            */
/* -------------------------------------------------------------------------- */

/** `RelationshipType` values. */
export const RELATIONSHIP_TYPES = [
  "imports",
  "calls",
  "extends",
  "implements",
  "defines",
  "exposes",
  "uses",
  "tests",
] as const;

/** Union of the `RelationshipType` enum values. */
export type RelationshipTypeValue = (typeof RELATIONSHIP_TYPES)[number];

/** Edge presentation for the architecture / impact graphs. */
export interface RelationshipStyle {
  readonly label: string;
  /** Raw CSS colour for the React Flow edge stroke. */
  readonly stroke: string;
  /** Whether the edge renders dashed. */
  readonly dashed: boolean;
  /** Badge class string for legends and filters. */
  readonly badge: string;
}

/** Colour + stroke style per relationship type. */
export const RELATIONSHIP_COLORS: Record<RelationshipTypeValue, RelationshipStyle> = {
  imports: {
    label: "Imports",
    stroke: "hsl(var(--chart-5))",
    dashed: true,
    badge: "border-chart-5/30 bg-chart-5/10 text-chart-5",
  },
  calls: {
    label: "Calls",
    stroke: "hsl(var(--chart-1))",
    dashed: false,
    badge: "border-chart-1/30 bg-chart-1/10 text-chart-1",
  },
  extends: {
    label: "Extends",
    stroke: "hsl(var(--chart-4))",
    dashed: false,
    badge: "border-chart-4/30 bg-chart-4/10 text-chart-4",
  },
  implements: {
    label: "Implements",
    stroke: "hsl(var(--chart-4))",
    dashed: true,
    badge: "border-chart-4/30 bg-chart-4/10 text-chart-4",
  },
  defines: {
    label: "Defines",
    stroke: "hsl(var(--muted-foreground))",
    dashed: false,
    badge: "border-border bg-muted text-muted-foreground",
  },
  exposes: {
    label: "Exposes",
    stroke: "hsl(var(--chart-3))",
    dashed: false,
    badge: "border-chart-3/30 bg-chart-3/10 text-chart-3",
  },
  uses: {
    label: "Uses",
    stroke: "hsl(var(--muted-foreground))",
    dashed: true,
    badge: "border-border bg-muted text-muted-foreground",
  },
  tests: {
    label: "Tests",
    stroke: "hsl(var(--chart-2))",
    dashed: true,
    badge: "border-chart-2/30 bg-chart-2/10 text-chart-2",
  },
};

/* -------------------------------------------------------------------------- */
/* Symbols — SymbolType                                                        */
/* -------------------------------------------------------------------------- */

/** `SymbolType` values. */
export const SYMBOL_TYPES = [
  "function",
  "method",
  "class",
  "interface",
  "variable",
  "constant",
  "module",
  "property",
  "type_alias",
  "enum",
  "api_endpoint",
] as const;

/** Union of the `SymbolType` enum values. */
export type SymbolTypeValue = (typeof SYMBOL_TYPES)[number];

/**
 * `lucide-react` icon component names per symbol type.
 *
 * Consumers resolve them lazily, e.g. `const Icon = icons[SYMBOL_TYPE_ICONS[type]]`
 * using `import { icons } from "lucide-react"`.
 */
export const SYMBOL_TYPE_ICONS: Record<SymbolTypeValue, string> = {
  function: "Braces",
  method: "Parentheses",
  class: "Box",
  interface: "Blocks",
  variable: "Variable",
  constant: "Hash",
  module: "Package",
  property: "KeyRound",
  type_alias: "Type",
  enum: "ListOrdered",
  api_endpoint: "Globe",
};

/** Human labels per symbol type. */
export const SYMBOL_TYPE_LABELS: Record<SymbolTypeValue, string> = {
  function: "Function",
  method: "Method",
  class: "Class",
  interface: "Interface",
  variable: "Variable",
  constant: "Constant",
  module: "Module",
  property: "Property",
  type_alias: "Type alias",
  enum: "Enum",
  api_endpoint: "API endpoint",
};

/* -------------------------------------------------------------------------- */
/* Languages — Language                                                        */
/* -------------------------------------------------------------------------- */

/** `Language` values. */
export const LANGUAGES = [
  "python",
  "javascript",
  "typescript",
  "tsx",
  "jsx",
  "json",
  "yaml",
  "markdown",
  "html",
  "css",
  "shell",
  "sql",
  "unknown",
] as const;

/** Union of the `Language` enum values. */
export type LanguageValue = (typeof LANGUAGES)[number];

/** Display labels per language. */
export const LANGUAGE_LABELS: Record<LanguageValue, string> = {
  python: "Python",
  javascript: "JavaScript",
  typescript: "TypeScript",
  tsx: "TSX",
  jsx: "JSX",
  json: "JSON",
  yaml: "YAML",
  markdown: "Markdown",
  html: "HTML",
  css: "CSS",
  shell: "Shell",
  sql: "SQL",
  unknown: "Unknown",
};

/** Accent colour per language, used for file-tree dots and language bars. */
export const LANGUAGE_COLORS: Record<LanguageValue, string> = {
  python: "#3572A5",
  javascript: "#F1E05A",
  typescript: "#3178C6",
  tsx: "#3178C6",
  jsx: "#F1E05A",
  json: "#A5A5A5",
  yaml: "#CB171E",
  markdown: "#083FA1",
  html: "#E34C26",
  css: "#563D7C",
  shell: "#89E051",
  sql: "#E38C00",
  unknown: "#8B949E",
};

/** Monaco language identifiers per `Language` value. */
export const MONACO_LANGUAGES: Record<LanguageValue, string> = {
  python: "python",
  javascript: "javascript",
  typescript: "typescript",
  tsx: "typescript",
  jsx: "javascript",
  json: "json",
  yaml: "yaml",
  markdown: "markdown",
  html: "html",
  css: "css",
  shell: "shell",
  sql: "sql",
  unknown: "plaintext",
};

/* -------------------------------------------------------------------------- */
/* Jobs — JobStatus / JobType                                                  */
/* -------------------------------------------------------------------------- */

/** `JobStatus` values (all of them, including terminal states). */
export const JOB_STATUSES = [
  "queued",
  "cloning",
  "diffing",
  "parsing",
  "graph_building",
  "indexing",
  "static_analysis",
  "risk_analysis",
  "ai_reasoning",
  "publishing",
  "completed",
  "failed",
  "cancelled",
  "dead_letter",
] as const;

/** Union of the `JobStatus` enum values. */
export type JobStatusValue = (typeof JOB_STATUSES)[number];

/** `JobType` values. */
export const JOB_TYPES = ["repository_index", "pull_request_analysis"] as const;

/** Union of the `JobType` enum values. */
export type JobTypeValue = (typeof JOB_TYPES)[number];

/** Human labels per job type. */
export const JOB_TYPE_LABELS: Record<JobTypeValue, string> = {
  repository_index: "Repository index",
  pull_request_analysis: "Pull request analysis",
};

/** One step of the analysis pipeline, in execution order. */
export interface JobStageDescriptor {
  readonly status: JobStatusValue;
  readonly label: string;
  readonly description: string;
}

/**
 * Ordered pipeline stages, matching the orchestrator state machine
 * (`app/services/analysis/orchestrator.py`). Terminal failure states are not
 * part of the progression — see {@link JOB_TERMINAL_STATUSES}.
 */
export const JOB_STAGES: readonly JobStageDescriptor[] = [
  {
    status: "queued",
    label: "Queued",
    description: "Waiting for an available worker.",
  },
  {
    status: "cloning",
    label: "Cloning",
    description: "Fetching the repository at the requested commit.",
  },
  {
    status: "diffing",
    label: "Diffing",
    description: "Comparing base and head to find changed files and lines.",
  },
  {
    status: "parsing",
    label: "Parsing",
    description: "Building syntax trees and extracting symbols with tree-sitter.",
  },
  {
    status: "graph_building",
    label: "Graph building",
    description: "Resolving imports and calls into the dependency graph.",
  },
  {
    status: "indexing",
    label: "Indexing",
    description: "Persisting symbols, metrics and embeddings.",
  },
  {
    status: "static_analysis",
    label: "Static analysis",
    description: "Running Ruff, mypy, ESLint, Semgrep and dependency audits.",
  },
  {
    status: "risk_analysis",
    label: "Risk analysis",
    description: "Scoring blast radius, complexity, churn, tests and security.",
  },
  {
    status: "ai_reasoning",
    label: "AI reasoning",
    description: "Retrieving evidence and generating explained findings.",
  },
  {
    status: "publishing",
    label: "Publishing",
    description: "Posting the check run, summary and inline review comments.",
  },
  {
    status: "completed",
    label: "Completed",
    description: "Analysis finished and published.",
  },
];

/** Statuses after which a job never progresses again. */
export const JOB_TERMINAL_STATUSES = [
  "completed",
  "failed",
  "cancelled",
  "dead_letter",
] as const satisfies readonly JobStatusValue[];

/** Human labels for every job status. */
export const JOB_STATUS_LABELS: Record<JobStatusValue, string> = {
  queued: "Queued",
  cloning: "Cloning",
  diffing: "Diffing",
  parsing: "Parsing",
  graph_building: "Graph building",
  indexing: "Indexing",
  static_analysis: "Static analysis",
  risk_analysis: "Risk analysis",
  ai_reasoning: "AI reasoning",
  publishing: "Publishing",
  completed: "Completed",
  failed: "Failed",
  cancelled: "Cancelled",
  dead_letter: "Dead letter",
};

/**
 * Position of a status inside {@link JOB_STAGES}.
 *
 * @returns The zero-based stage index, or `-1` for terminal failure states and
 * unknown values.
 */
export function jobStageIndex(status: string): number {
  return JOB_STAGES.findIndex((stage) => stage.status === status);
}

/** Whether a job status is terminal (no further progress will be reported). */
export function isTerminalJobStatus(status: string): boolean {
  return (JOB_TERMINAL_STATUSES as readonly string[]).includes(status);
}

/* -------------------------------------------------------------------------- */
/* Findings, analyses and pull requests                                        */
/* -------------------------------------------------------------------------- */

/** `FindingCategory` values. */
export const FINDING_CATEGORIES = [
  "breaking_change",
  "missing_test",
  "dependency_risk",
  "complexity",
  "security",
  "lint",
  "type_error",
  "performance",
  "architecture",
  "documentation",
  "duplication",
  "vulnerable_dependency",
  "other",
] as const;

/** Union of the `FindingCategory` enum values. */
export type FindingCategoryValue = (typeof FINDING_CATEGORIES)[number];

/** Human labels per finding category. */
export const FINDING_CATEGORY_LABELS: Record<FindingCategoryValue, string> = {
  breaking_change: "Breaking change",
  missing_test: "Missing test",
  dependency_risk: "Dependency risk",
  complexity: "Complexity",
  security: "Security",
  lint: "Lint",
  type_error: "Type error",
  performance: "Performance",
  architecture: "Architecture",
  documentation: "Documentation",
  duplication: "Duplication",
  vulnerable_dependency: "Vulnerable dependency",
  other: "Other",
};

/** `FindingSource` values. */
export const FINDING_SOURCES = [
  "graph_analysis",
  "static_analysis",
  "test_analysis",
  "risk_engine",
  "llm",
  "ml",
] as const;

/** Union of the `FindingSource` enum values. */
export type FindingSourceValue = (typeof FINDING_SOURCES)[number];

/** Human labels per finding source. */
export const FINDING_SOURCE_LABELS: Record<FindingSourceValue, string> = {
  graph_analysis: "Dependency graph",
  static_analysis: "Static analysis",
  test_analysis: "Test analysis",
  risk_engine: "Risk engine",
  llm: "AI reasoning",
  ml: "ML model",
};

/** `FindingStatus` values. */
export const FINDING_STATUSES = ["pending", "published", "suppressed", "resolved"] as const;

/** Union of the `FindingStatus` enum values. */
export type FindingStatusValue = (typeof FINDING_STATUSES)[number];

/** Human labels per finding status. */
export const FINDING_STATUS_LABELS: Record<FindingStatusValue, string> = {
  pending: "Pending",
  published: "Published",
  suppressed: "Suppressed",
  resolved: "Resolved",
};

/** `ChangeType` values. */
export const CHANGE_TYPES = ["added", "modified", "deleted", "renamed"] as const;

/** Union of the `ChangeType` enum values. */
export type ChangeTypeValue = (typeof CHANGE_TYPES)[number];

/** Human labels per diff change type. */
export const CHANGE_TYPE_LABELS: Record<ChangeTypeValue, string> = {
  added: "Added",
  modified: "Modified",
  deleted: "Deleted",
  renamed: "Renamed",
};

/** `PullRequestStatus` values. */
export const PULL_REQUEST_STATUSES = ["open", "closed", "merged"] as const;

/** Union of the `PullRequestStatus` enum values. */
export type PullRequestStatusValue = (typeof PULL_REQUEST_STATUSES)[number];

/** Human labels per pull-request status. */
export const PULL_REQUEST_STATUS_LABELS: Record<PullRequestStatusValue, string> = {
  open: "Open",
  closed: "Closed",
  merged: "Merged",
};

/** `AnalysisStatus` values. */
export const ANALYSIS_STATUSES = ["pending", "running", "completed", "failed"] as const;

/** Union of the `AnalysisStatus` enum values. */
export type AnalysisStatusValue = (typeof ANALYSIS_STATUSES)[number];

/** `RepositoryVersionStatus` values. */
export const REPOSITORY_VERSION_STATUSES = [
  "pending",
  "indexing",
  "indexed",
  "failed",
] as const;

/** Union of the `RepositoryVersionStatus` enum values. */
export type RepositoryVersionStatusValue = (typeof REPOSITORY_VERSION_STATUSES)[number];

/**
 * Keys of `RiskBreakdown` (contract section 6), in the order the UI renders them.
 * Labels double as chart legends.
 */
export const RISK_FACTORS = [
  { key: "dependency_impact", label: "Dependency impact" },
  { key: "complexity", label: "Complexity" },
  { key: "change_size", label: "Change size" },
  { key: "historical_churn", label: "Historical churn" },
  { key: "test_coverage", label: "Test coverage" },
  { key: "security", label: "Security" },
] as const;

/** Union of the `RiskBreakdown` factor keys. */
export type RiskFactorKey = (typeof RISK_FACTORS)[number]["key"];

/** Ordered CSS colours for categorical charts (Recharts `fill` / `stroke`). */
export const CHART_COLORS: readonly string[] = [
  "hsl(var(--chart-1))",
  "hsl(var(--chart-2))",
  "hsl(var(--chart-3))",
  "hsl(var(--chart-4))",
  "hsl(var(--chart-5))",
];
