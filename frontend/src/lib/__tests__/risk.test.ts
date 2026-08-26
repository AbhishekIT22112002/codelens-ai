/**
 * `lib/risk` — the band boundaries, exactly.
 *
 * The contract fixes the risk bands at `0–30 low`, `31–60 medium`, `61–80 high`,
 * `81–100 critical`, and `riskLevelFromScore` mirrors
 * `app/services/risk/weights.py::level_for_score`. A one-off in either direction would put a
 * different badge on the dashboard than the GitHub check run shows for the same PR, which is
 * exactly the kind of disagreement that makes a review bot untrustworthy. So every boundary is
 * asserted on both sides.
 */

import { describe, expect, it } from "vitest";

import { RISK_COLORS, SEVERITY_COLORS } from "@/lib/constants";
import {
  BLAST_RADIUS_THRESHOLDS,
  blastRadiusLabel,
  blastRadiusLevel,
  clampScore,
  compareSeverity,
  isHighConfidence,
  RISK_THRESHOLDS,
  riskBadgeClass,
  riskColor,
  riskLevelFromScore,
  riskTone,
  severityColor,
  severityTone,
  severityWeight,
  sortFindings,
  toRiskLevel,
  toSeverity,
} from "@/lib/risk";
import { makeFinding } from "@/test/mocks";

describe("riskLevelFromScore", () => {
  it("classifies the low band, up to and including 30", () => {
    expect(riskLevelFromScore(0)).toBe("low");
    expect(riskLevelFromScore(1)).toBe("low");
    expect(riskLevelFromScore(29)).toBe("low");
    expect(riskLevelFromScore(30)).toBe("low");
  });

  it("flips to medium at 31 and stays there through 60", () => {
    expect(riskLevelFromScore(31)).toBe("medium");
    expect(riskLevelFromScore(45)).toBe("medium");
    expect(riskLevelFromScore(60)).toBe("medium");
  });

  it("flips to high at 61 and stays there through 80", () => {
    expect(riskLevelFromScore(61)).toBe("high");
    expect(riskLevelFromScore(72)).toBe("high");
    expect(riskLevelFromScore(80)).toBe("high");
  });

  it("flips to critical at 81 and stays there through 100", () => {
    expect(riskLevelFromScore(81)).toBe("critical");
    expect(riskLevelFromScore(99)).toBe("critical");
    expect(riskLevelFromScore(100)).toBe("critical");
  });

  it("puts any fraction above a boundary in the next band up", () => {
    // The server scores in integers, but a client-side average can land between bands. The
    // comparison is `<=`, so the boundary itself is the last value of the lower band and
    // anything strictly above it — even 30.01 — has already crossed.
    expect(riskLevelFromScore(30)).toBe("low");
    expect(riskLevelFromScore(30.01)).toBe("medium");
    expect(riskLevelFromScore(60.5)).toBe("high");
    expect(riskLevelFromScore(80.5)).toBe("critical");
  });

  it("clamps out-of-range and non-numeric scores instead of throwing", () => {
    expect(riskLevelFromScore(-40)).toBe("low");
    expect(riskLevelFromScore(1_000)).toBe("critical");
    expect(riskLevelFromScore(null)).toBe("low");
    expect(riskLevelFromScore(undefined)).toBe("low");
    expect(riskLevelFromScore(Number.NaN)).toBe("low");
    expect(riskLevelFromScore(Number.POSITIVE_INFINITY)).toBe("low");
  });

  it("agrees with the published thresholds", () => {
    // Guards against the constants and the classifier drifting apart.
    expect(riskLevelFromScore(RISK_THRESHOLDS.low)).toBe("low");
    expect(riskLevelFromScore(RISK_THRESHOLDS.low + 1)).toBe("medium");
    expect(riskLevelFromScore(RISK_THRESHOLDS.medium)).toBe("medium");
    expect(riskLevelFromScore(RISK_THRESHOLDS.medium + 1)).toBe("high");
    expect(riskLevelFromScore(RISK_THRESHOLDS.high)).toBe("high");
    expect(riskLevelFromScore(RISK_THRESHOLDS.high + 1)).toBe("critical");
  });
});

describe("clampScore", () => {
  it("folds anything unusable to zero and holds the 0..100 range", () => {
    expect(clampScore(0)).toBe(0);
    expect(clampScore(72)).toBe(72);
    expect(clampScore(-1)).toBe(0);
    expect(clampScore(101)).toBe(100);
    expect(clampScore(null)).toBe(0);
    expect(clampScore(Number.NaN)).toBe(0);
  });
});

describe("toRiskLevel / toSeverity", () => {
  it("passes known enum values through untouched", () => {
    expect(toRiskLevel("critical")).toBe("critical");
    expect(toSeverity("info")).toBe("info");
  });

  it("degrades an unknown value from a newer API rather than rendering unstyled", () => {
    expect(toRiskLevel("catastrophic")).toBe("low");
    expect(toRiskLevel(null)).toBe("low");
    expect(toRiskLevel("")).toBe("low");
    expect(toSeverity("blocker")).toBe("info");
    expect(toSeverity(undefined)).toBe("info");
  });
});

describe("severityWeight / compareSeverity", () => {
  it("ranks severities with critical highest", () => {
    expect(severityWeight("info")).toBe(0);
    expect(severityWeight("low")).toBe(1);
    expect(severityWeight("medium")).toBe(2);
    expect(severityWeight("high")).toBe(3);
    expect(severityWeight("critical")).toBe(4);
  });

  it("sorts an unknown severity below everything known", () => {
    expect(severityWeight("nonsense")).toBe(-1);
    expect(severityWeight(null)).toBe(-1);
  });

  it("orders most severe first", () => {
    const sorted = ["low", "critical", "info", "high", "medium"].sort(compareSeverity);
    expect(sorted).toEqual(["critical", "high", "medium", "low", "info"]);
  });
});

describe("sortFindings", () => {
  it("orders by severity, then confidence, then path, then line", () => {
    const findings = [
      makeFinding({ id: "a", severity: "medium", confidence: 0.99, file_path: "a.py", line: 1 }),
      makeFinding({ id: "b", severity: "critical", confidence: 0.7, file_path: "z.py", line: 9 }),
      makeFinding({ id: "c", severity: "critical", confidence: 0.95, file_path: "m.py", line: 4 }),
      makeFinding({ id: "d", severity: "medium", confidence: 0.99, file_path: "a.py", line: 12 }),
      makeFinding({ id: "e", severity: "medium", confidence: 0.99, file_path: "A_first.py", line: 3 }),
    ];

    expect(sortFindings(findings).map((finding) => finding.id)).toEqual([
      "c", // critical, higher confidence
      "b", // critical
      "e", // medium, same confidence, path sorts first
      "a", // medium, a.py line 1
      "d", // medium, a.py line 12
    ]);
  });

  it("treats a missing confidence as zero and does not mutate the input", () => {
    const findings = [
      makeFinding({ id: "no-confidence", severity: "high", confidence: undefined }),
      makeFinding({ id: "confident", severity: "high", confidence: 0.4 }),
    ];
    const original = [...findings];

    expect(sortFindings(findings).map((finding) => finding.id)).toEqual([
      "confident",
      "no-confidence",
    ]);
    expect(findings).toEqual(original);
  });

  it("returns a new array for an empty input", () => {
    const empty: ReturnType<typeof makeFinding>[] = [];
    const sorted = sortFindings(empty);
    expect(sorted).toEqual([]);
    expect(sorted).not.toBe(empty);
  });
});

describe("colour lookups", () => {
  it("resolves a risk level to its CSS variable", () => {
    expect(riskColor("high")).toBe("hsl(var(--risk-high))");
    expect(riskColor("critical")).toBe(RISK_COLORS.critical.cssVar);
  });

  it("falls back to the low ramp for an unrecognised level", () => {
    expect(riskColor("meltdown")).toBe(RISK_COLORS.low.cssVar);
    expect(riskColor(null)).toBe(RISK_COLORS.low.cssVar);
  });

  it("returns the whole tone bundle, labels included", () => {
    expect(riskTone("medium").label).toBe("Medium");
    expect(riskBadgeClass("critical")).toContain("text-risk-critical");
    expect(severityTone("high").label).toBe("High");
    expect(severityColor("info")).toBe(SEVERITY_COLORS.info.cssVar);
  });
});

describe("blastRadiusLevel", () => {
  it("classifies each band on both sides of its boundary", () => {
    expect(blastRadiusLevel(0)).toBe("low");
    expect(blastRadiusLevel(BLAST_RADIUS_THRESHOLDS.low)).toBe("low");
    expect(blastRadiusLevel(BLAST_RADIUS_THRESHOLDS.low + 1)).toBe("medium");
    expect(blastRadiusLevel(BLAST_RADIUS_THRESHOLDS.medium)).toBe("medium");
    expect(blastRadiusLevel(BLAST_RADIUS_THRESHOLDS.medium + 1)).toBe("high");
    expect(blastRadiusLevel(BLAST_RADIUS_THRESHOLDS.high)).toBe("high");
    expect(blastRadiusLevel(BLAST_RADIUS_THRESHOLDS.high + 1)).toBe("critical");
  });

  it("treats a missing radius as low and labels it", () => {
    expect(blastRadiusLevel(null)).toBe("low");
    expect(blastRadiusLevel(Number.NaN)).toBe("low");
    expect(blastRadiusLevel(-3)).toBe("low");
    expect(blastRadiusLabel(31)).toBe("High");
    expect(blastRadiusLabel(null)).toBe("Low");
  });
});

describe("isHighConfidence", () => {
  it("uses the 0.7 publishing gate inclusively", () => {
    expect(isHighConfidence(0.7)).toBe(true);
    expect(isHighConfidence(0.699)).toBe(false);
    expect(isHighConfidence(1)).toBe(true);
  });

  it("accepts an explicit threshold and rejects unusable input", () => {
    expect(isHighConfidence(0.5, 0.5)).toBe(true);
    expect(isHighConfidence(0.5, 0.9)).toBe(false);
    expect(isHighConfidence(null)).toBe(false);
    expect(isHighConfidence(undefined)).toBe(false);
    expect(isHighConfidence(Number.NaN)).toBe(false);
  });
});
