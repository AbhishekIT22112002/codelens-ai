import {
  RISK_COLORS,
  RISK_LEVELS,
  SEVERITY_COLORS,
  SEVERITY_LEVELS,
  type RiskLevelValue,
  type SeverityValue,
  type ToneStyle,
} from "@/lib/constants";

/**
 * Risk and severity helpers.
 *
 * The thresholds here mirror `app/services/risk/weights.py::level_for_score`
 * exactly (contract section 2): `0–30 LOW`, `31–60 MEDIUM`, `61–80 HIGH`,
 * `81–100 CRITICAL`. The frontend never re-scores a PR — it only classifies the
 * score the backend already produced, so both sides agree on the badge shown.
 */

/** Inclusive upper bound of each risk band. */
export const RISK_THRESHOLDS = {
  low: 30,
  medium: 60,
  high: 80,
} as const;

/** Inclusive upper bound of each blast-radius band (impacted symbol count). */
export const BLAST_RADIUS_THRESHOLDS = {
  low: 5,
  medium: 25,
  high: 75,
} as const;

/** Clamp an arbitrary number into the `0..100` risk-score range. */
export function clampScore(score: number | null | undefined): number {
  if (typeof score !== "number" || !Number.isFinite(score)) {
    return 0;
  }
  return Math.min(100, Math.max(0, score));
}

/**
 * Classify a `0..100` risk score into a `RiskLevel`.
 *
 * @param score - Risk score as returned by the risk engine.
 * @returns `"low" | "medium" | "high" | "critical"`; out-of-range and missing
 * scores are clamped, so `null` yields `"low"`.
 */
export function riskLevelFromScore(score: number | null | undefined): RiskLevelValue {
  const value = clampScore(score);
  if (value <= RISK_THRESHOLDS.low) {
    return "low";
  }
  if (value <= RISK_THRESHOLDS.medium) {
    return "medium";
  }
  if (value <= RISK_THRESHOLDS.high) {
    return "high";
  }
  return "critical";
}

/** Narrow an arbitrary string to a `RiskLevel`, defaulting to `"low"`. */
export function toRiskLevel(level: string | null | undefined): RiskLevelValue {
  return (RISK_LEVELS as readonly string[]).includes(level ?? "")
    ? (level as RiskLevelValue)
    : "low";
}

/** Narrow an arbitrary string to a `Severity`, defaulting to `"info"`. */
export function toSeverity(severity: string | null | undefined): SeverityValue {
  return (SEVERITY_LEVELS as readonly string[]).includes(severity ?? "")
    ? (severity as SeverityValue)
    : "info";
}

/**
 * Raw CSS colour for a risk level, for SVG, Recharts and React Flow.
 *
 * @param level - A `RiskLevel` value (unknown values fall back to `"low"`).
 * @returns e.g. `"hsl(var(--risk-high))"`.
 */
export function riskColor(level: string | null | undefined): string {
  return RISK_COLORS[toRiskLevel(level)].cssVar;
}

/** Full presentation bundle (classes + colour) for a risk level. */
export function riskTone(level: string | null | undefined): ToneStyle {
  return RISK_COLORS[toRiskLevel(level)];
}

/** Ready-to-use badge class string for a risk level. */
export function riskBadgeClass(level: string | null | undefined): string {
  return RISK_COLORS[toRiskLevel(level)].badge;
}

/** Raw CSS colour for a finding severity. */
export function severityColor(severity: string | null | undefined): string {
  return SEVERITY_COLORS[toSeverity(severity)].cssVar;
}

/** Full presentation bundle (classes + colour) for a finding severity. */
export function severityTone(severity: string | null | undefined): ToneStyle {
  return SEVERITY_COLORS[toSeverity(severity)];
}

/**
 * Numeric rank of a severity — **higher is more severe**.
 *
 * `info = 0, low = 1, medium = 2, high = 3, critical = 4`; unknown values
 * return `-1` so they sort below everything known.
 */
export function severityWeight(severity: string | null | undefined): number {
  return (SEVERITY_LEVELS as readonly string[]).indexOf(severity ?? "");
}

/**
 * Comparator ordering two severities most-severe first.
 *
 * Useful with `Array.prototype.sort` on plain severity strings.
 */
export function compareSeverity(a: string, b: string): number {
  return severityWeight(b) - severityWeight(a);
}

/** Minimal shape `sortFindings` needs — satisfied by `FindingRead` and `LLMFinding`. */
export interface SortableFinding {
  severity: string;
  confidence?: number | null;
  file_path?: string | null;
  line?: number | null;
}

/**
 * Order findings the way the product ranks them: most severe first, then most
 * confident, then by file path and line so the list is stable and reads like a
 * diff walkthrough.
 *
 * @param findings - Findings to order (not mutated).
 * @returns A new, sorted array.
 */
export function sortFindings<T extends SortableFinding>(findings: readonly T[]): T[] {
  return [...findings].sort((a, b) => {
    const bySeverity = severityWeight(b.severity) - severityWeight(a.severity);
    if (bySeverity !== 0) {
      return bySeverity;
    }
    const byConfidence = (b.confidence ?? 0) - (a.confidence ?? 0);
    if (byConfidence !== 0) {
      return byConfidence;
    }
    const byPath = (a.file_path ?? "").localeCompare(b.file_path ?? "");
    if (byPath !== 0) {
      return byPath;
    }
    return (a.line ?? 0) - (b.line ?? 0);
  });
}

/**
 * Classify a blast radius (number of impacted symbols) onto the risk ramp.
 *
 * @param blastRadius - `pr_analyses.blast_radius` / `ImpactAnalysisResult.blast_radius`.
 */
export function blastRadiusLevel(blastRadius: number | null | undefined): RiskLevelValue {
  if (typeof blastRadius !== "number" || !Number.isFinite(blastRadius)) {
    return "low";
  }
  const value = Math.max(0, blastRadius);
  if (value <= BLAST_RADIUS_THRESHOLDS.low) {
    return "low";
  }
  if (value <= BLAST_RADIUS_THRESHOLDS.medium) {
    return "medium";
  }
  if (value <= BLAST_RADIUS_THRESHOLDS.high) {
    return "high";
  }
  return "critical";
}

/**
 * Human label for a blast radius, e.g. `"High"` — pair it with
 * {@link blastRadiusLevel} when you also need colours.
 */
export function blastRadiusLabel(blastRadius: number | null | undefined): string {
  return RISK_COLORS[blastRadiusLevel(blastRadius)].label;
}

/**
 * Whether a finding clears the publishing confidence bar
 * (`settings.finding_confidence_threshold`, default `0.7`).
 */
export function isHighConfidence(confidence: number | null | undefined, threshold = 0.7): boolean {
  return typeof confidence === "number" && Number.isFinite(confidence) && confidence >= threshold;
}
