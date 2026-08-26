/**
 * `lib/format` — the edges, not the happy path.
 *
 * Every helper in that module is null-safe on purpose: `risk_score`, `duration_ms` and
 * `last_indexed_at` are all nullable while an analysis is still running, and a dashboard that
 * printed `NaN` or `Infinity` into a risk column would be worse than one that printed nothing.
 * So these tests are mostly about `0`, `null`, `undefined`, `NaN`, negatives and numbers large
 * enough to change the formatter's mind.
 */

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  directoryName,
  EMPTY_VALUE,
  fileName,
  formatBytes,
  formatCompact,
  formatCount,
  formatDate,
  formatDateTime,
  formatDuration,
  formatNumber,
  formatPercent,
  formatRelativeTime,
  formatSha,
  pluralize,
  truncateMiddle,
} from "@/lib/format";
import { FIXTURE_NOW } from "@/test/mocks";

describe("formatNumber", () => {
  it("renders zero as a digit, not as the empty placeholder", () => {
    // `0` is falsy: a `value || "—"` implementation would blank a legitimate score of zero.
    expect(formatNumber(0)).toBe("0");
  });

  it("renders the placeholder for every non-finite input", () => {
    expect(formatNumber(null)).toBe(EMPTY_VALUE);
    expect(formatNumber(undefined)).toBe(EMPTY_VALUE);
    expect(formatNumber(Number.NaN)).toBe(EMPTY_VALUE);
    expect(formatNumber(Number.POSITIVE_INFINITY)).toBe(EMPTY_VALUE);
    expect(formatNumber(Number.NEGATIVE_INFINITY)).toBe(EMPTY_VALUE);
  });

  it("groups thousands and caps automatic precision at two decimals", () => {
    expect(formatNumber(9_215)).toBe("9,215");
    expect(formatNumber(1_234_567.891)).toBe("1,234,567.89");
  });

  it("keeps huge counts exact rather than abbreviating them", () => {
    expect(formatNumber(Number.MAX_SAFE_INTEGER)).toBe("9,007,199,254,740,991");
  });

  it("pins the precision when fractionDigits is given", () => {
    expect(formatNumber(0.5, 2)).toBe("0.50");
    expect(formatNumber(72, 1)).toBe("72.0");
    expect(formatNumber(-3.14159, 3)).toBe("-3.142");
  });
});

describe("formatCompact", () => {
  it("leaves anything under a thousand alone", () => {
    expect(formatCompact(0)).toBe("0");
    expect(formatCompact(999)).toBe("999");
  });

  it("abbreviates at and above a thousand", () => {
    expect(formatCompact(1_000)).toBe("1K");
    expect(formatCompact(1_200)).toBe("1.2K");
    expect(formatCompact(3_400_000)).toBe("3.4M");
  });

  it("keeps the sign on negatives", () => {
    expect(formatCompact(-1_500)).toBe("-1.5K");
  });

  it("renders the placeholder for missing values", () => {
    expect(formatCompact(null)).toBe(EMPTY_VALUE);
    expect(formatCompact(Number.NaN)).toBe(EMPTY_VALUE);
  });
});

describe("formatBytes", () => {
  it("never prints a fraction of a byte", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(1_023)).toBe("1023 B");
  });

  it("steps up through binary units", () => {
    expect(formatBytes(1_024)).toBe("1.0 KB");
    expect(formatBytes(1_536)).toBe("1.5 KB");
    expect(formatBytes(1_048_576)).toBe("1.0 MB");
    expect(formatBytes(1_073_741_824)).toBe("1.0 GB");
  });

  it("stops at terabytes rather than inventing a unit", () => {
    // 1 PB. The unit table ends at TB, so the number grows instead of the suffix.
    expect(formatBytes(1_024 ** 5)).toBe("1024.0 TB");
  });

  it("honours fractionDigits and keeps the sign", () => {
    expect(formatBytes(1_536, 2)).toBe("1.50 KB");
    expect(formatBytes(-2_048)).toBe("-2.0 KB");
  });

  it("renders the placeholder for missing values", () => {
    expect(formatBytes(undefined)).toBe(EMPTY_VALUE);
  });
});

describe("formatDuration", () => {
  it("keeps sub-second durations in milliseconds", () => {
    expect(formatDuration(0)).toBe("0ms");
    expect(formatDuration(1)).toBe("1ms");
    expect(formatDuration(840)).toBe("840ms");
    expect(formatDuration(999)).toBe("999ms");
    // Rounded, not truncated — a 1.4ms LLM cache hit is "1ms", not "1.4ms".
    expect(formatDuration(1.4)).toBe("1ms");
  });

  it("switches to seconds at exactly one second", () => {
    expect(formatDuration(1_000)).toBe("1.0s");
    expect(formatDuration(4_200)).toBe("4.2s");
  });

  it("drops the decimal once past ten seconds", () => {
    expect(formatDuration(9_900)).toBe("9.9s");
    expect(formatDuration(45_000)).toBe("45s");
  });

  it("renders minutes and hours", () => {
    expect(formatDuration(200_000)).toBe("3m 20s");
    expect(formatDuration(3_900_000)).toBe("1h 05m");
  });

  it("clamps negatives to zero rather than printing a negative duration", () => {
    expect(formatDuration(-500)).toBe("0ms");
  });

  it("renders the placeholder for missing values", () => {
    expect(formatDuration(null)).toBe(EMPTY_VALUE);
    expect(formatDuration(Number.NaN)).toBe(EMPTY_VALUE);
  });
});

describe("formatPercent", () => {
  it("treats the input as a ratio, not an already-scaled percentage", () => {
    // Confidence and coverage arrive as 0..1. Risk scores are 0..100 and must not come here.
    expect(formatPercent(0)).toBe("0%");
    expect(formatPercent(0.62)).toBe("62%");
    expect(formatPercent(1)).toBe("100%");
  });

  it("honours fractionDigits", () => {
    expect(formatPercent(0.625, 1)).toBe("62.5%");
    expect(formatPercent(0.9235, 2)).toBe("92.35%");
  });

  it("renders the placeholder for missing values", () => {
    expect(formatPercent(null)).toBe(EMPTY_VALUE);
    expect(formatPercent(undefined)).toBe(EMPTY_VALUE);
  });
});

describe("truncateMiddle", () => {
  it("returns an empty string for missing input", () => {
    expect(truncateMiddle(null)).toBe("");
    expect(truncateMiddle(undefined)).toBe("");
    expect(truncateMiddle("")).toBe("");
  });

  it("leaves anything already short enough untouched", () => {
    expect(truncateMiddle("src/app.py", 24)).toBe("src/app.py");
    // Exactly at the limit is not truncated.
    expect(truncateMiddle("abcdefgh", 8)).toBe("abcdefgh");
  });

  it("elides the middle and keeps both ends readable", () => {
    const result = truncateMiddle("src/services/analysis/orchestrator.py", 24);
    expect(result).toBe("src/services…estrator.py");
    expect(result).toHaveLength(24);
  });

  it("gives up rather than producing a string shorter than the ellipsis", () => {
    expect(truncateMiddle("src/services/draft.py", 1)).toBe("src/services/draft.py");
  });
});

describe("formatSha", () => {
  it("shortens to seven characters, like GitHub", () => {
    expect(formatSha("b6a1f0c3d2e4958677a0b1c2d3e4f5a6b7c8d9e0")).toBe("b6a1f0c");
  });

  it("honours an explicit length and trims surrounding whitespace", () => {
    expect(formatSha("  b6a1f0c3d2e4  ", 4)).toBe("b6a1");
  });

  it("leaves a short sha alone", () => {
    expect(formatSha("b6a1")).toBe("b6a1");
  });

  it("renders the placeholder for missing or blank input", () => {
    expect(formatSha(null)).toBe(EMPTY_VALUE);
    expect(formatSha("")).toBe(EMPTY_VALUE);
  });
});

describe("pluralize / formatCount", () => {
  it("uses the singular only for exactly one", () => {
    expect(pluralize(1, "finding")).toBe("finding");
    expect(pluralize(0, "finding")).toBe("findings");
    expect(pluralize(2, "finding")).toBe("findings");
    expect(pluralize(-1, "finding")).toBe("finding");
  });

  it("takes an irregular plural", () => {
    expect(pluralize(3, "analysis", "analyses")).toBe("analyses");
  });

  it("formats the count alongside the noun", () => {
    expect(formatCount(0, "finding")).toBe("0 findings");
    expect(formatCount(1, "file")).toBe("1 file");
    expect(formatCount(2_400, "symbol")).toBe("2,400 symbols");
  });
});

describe("path helpers", () => {
  it("splits a repository-relative path", () => {
    expect(fileName("src/services/draft.py")).toBe("draft.py");
    expect(directoryName("src/services/draft.py")).toBe("src/services");
  });

  it("treats a root-level file as having no directory", () => {
    expect(fileName("README.md")).toBe("README.md");
    expect(directoryName("README.md")).toBe("");
  });

  it("returns an empty string for missing input", () => {
    expect(fileName(null)).toBe("");
    expect(directoryName(undefined)).toBe("");
  });
});

describe("date helpers", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders relative time in both directions from a frozen clock", () => {
    vi.useFakeTimers();
    vi.setSystemTime(FIXTURE_NOW);

    expect(formatRelativeTime("2026-03-01T11:57:00.000Z")).toBe("3 minutes ago");
    expect(formatRelativeTime("2026-03-03T12:00:00.000Z")).toBe("in 2 days");
    // Epoch milliseconds and `Date` are accepted too.
    expect(formatRelativeTime(FIXTURE_NOW.getTime() - 60 * 60 * 1000)).toBe("1 hour ago");
    expect(formatRelativeTime(new Date(FIXTURE_NOW.getTime() - 60_000))).toBe("1 minute ago");
  });

  it("renders the placeholder for missing or unparseable timestamps", () => {
    expect(formatRelativeTime(null)).toBe(EMPTY_VALUE);
    expect(formatRelativeTime(undefined)).toBe(EMPTY_VALUE);
    expect(formatRelativeTime("")).toBe(EMPTY_VALUE);
    expect(formatRelativeTime("   ")).toBe(EMPTY_VALUE);
    expect(formatRelativeTime("not a date")).toBe(EMPTY_VALUE);
    expect(formatRelativeTime(new Date(Number.NaN))).toBe(EMPTY_VALUE);
  });

  it("formats absolute dates in the local zone", () => {
    // Asserted through the same formatter rather than a hardcoded string: the test must not
    // depend on the machine's timezone, only on the two helpers agreeing.
    expect(formatDate("2026-03-01T12:00:00.000Z")).toBe(formatDate(FIXTURE_NOW));
    expect(formatDateTime(FIXTURE_NOW)).toMatch(/^\d{1,2} \w{3} 2026, \d{2}:\d{2}$/);
    expect(formatDate(null)).toBe(EMPTY_VALUE);
    expect(formatDateTime(undefined)).toBe(EMPTY_VALUE);
  });
});
