import { format, formatDistanceToNowStrict, isValid, parseISO } from "date-fns";

/**
 * Formatting helpers shared by every CodeLens surface.
 *
 * All helpers are null-safe: they render {@link EMPTY_VALUE} instead of throwing
 * or printing `NaN`, because API fields such as `risk_score` or `duration_ms`
 * are nullable while an analysis is still running.
 */

/** Placeholder rendered for `null` / `undefined` / unparseable values. */
export const EMPTY_VALUE = "—";

/** Anything the date helpers accept: ISO-8601 string, epoch ms, or `Date`. */
export type DateInput = string | number | Date | null | undefined;

function toDate(value: DateInput): Date | null {
  if (value === null || value === undefined) {
    return null;
  }
  if (value instanceof Date) {
    return isValid(value) ? value : null;
  }
  if (typeof value === "number") {
    const fromEpoch = new Date(value);
    return isValid(fromEpoch) ? fromEpoch : null;
  }
  const trimmed = value.trim();
  if (trimmed === "") {
    return null;
  }
  const parsed = parseISO(trimmed);
  if (isValid(parsed)) {
    return parsed;
  }
  const fallback = new Date(trimmed);
  return isValid(fallback) ? fallback : null;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/**
 * Format an integer or float with thousands separators.
 *
 * @param value - Number to format; `null`/`undefined`/`NaN` renders `"—"`.
 * @param fractionDigits - Fixed number of decimals; omit for automatic (0–2).
 */
export function formatNumber(
  value: number | null | undefined,
  fractionDigits?: number,
): string {
  if (!isFiniteNumber(value)) {
    return EMPTY_VALUE;
  }
  const options: Intl.NumberFormatOptions =
    fractionDigits === undefined
      ? { maximumFractionDigits: 2 }
      : { minimumFractionDigits: fractionDigits, maximumFractionDigits: fractionDigits };
  return new Intl.NumberFormat("en-US", options).format(value);
}

/**
 * Format a number compactly for dense stat tiles: `1.2K`, `3.4M`.
 *
 * @param value - Number to format; `null`/`undefined`/`NaN` renders `"—"`.
 */
export function formatCompact(value: number | null | undefined): string {
  if (!isFiniteNumber(value)) {
    return EMPTY_VALUE;
  }
  if (Math.abs(value) < 1000) {
    return formatNumber(value);
  }
  return new Intl.NumberFormat("en-US", {
    notation: "compact",
    maximumFractionDigits: 1,
  }).format(value);
}

const BYTE_UNITS = ["B", "KB", "MB", "GB", "TB"] as const;

/**
 * Format a byte count using binary units.
 *
 * @param bytes - Size in bytes; `null`/`undefined`/`NaN` renders `"—"`.
 * @param fractionDigits - Decimals for units above bytes (default `1`).
 */
export function formatBytes(bytes: number | null | undefined, fractionDigits = 1): string {
  if (!isFiniteNumber(bytes)) {
    return EMPTY_VALUE;
  }
  const sign = bytes < 0 ? "-" : "";
  let size = Math.abs(bytes);
  let unitIndex = 0;
  while (size >= 1024 && unitIndex < BYTE_UNITS.length - 1) {
    size /= 1024;
    unitIndex += 1;
  }
  const unit = BYTE_UNITS[unitIndex] ?? "B";
  const digits = unitIndex === 0 ? 0 : fractionDigits;
  return `${sign}${size.toFixed(digits)} ${unit}`;
}

/**
 * Format a duration expressed in milliseconds: `840ms`, `4.2s`, `3m 20s`, `1h 05m`.
 *
 * @param ms - Duration in milliseconds; `null`/`undefined`/`NaN` renders `"—"`.
 */
export function formatDuration(ms: number | null | undefined): string {
  if (!isFiniteNumber(ms)) {
    return EMPTY_VALUE;
  }
  const total = Math.max(0, ms);
  if (total < 1000) {
    return `${Math.round(total)}ms`;
  }
  const seconds = total / 1000;
  if (seconds < 60) {
    return `${seconds.toFixed(seconds < 10 ? 1 : 0)}s`;
  }
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) {
    return `${minutes}m ${Math.round(seconds % 60)}s`;
  }
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${String(minutes % 60).padStart(2, "0")}m`;
}

/**
 * Format a timestamp relative to now: `"3 minutes ago"`, `"in 2 days"`.
 *
 * @param value - ISO-8601 string, epoch ms or `Date`.
 */
export function formatRelativeTime(value: DateInput): string {
  const date = toDate(value);
  if (date === null) {
    return EMPTY_VALUE;
  }
  return formatDistanceToNowStrict(date, { addSuffix: true });
}

/**
 * Format an absolute date, e.g. `"12 Jan 2025"`.
 *
 * @param value - ISO-8601 string, epoch ms or `Date`.
 * @param pattern - `date-fns` pattern (default `"d MMM yyyy"`).
 */
export function formatDate(value: DateInput, pattern = "d MMM yyyy"): string {
  const date = toDate(value);
  return date === null ? EMPTY_VALUE : format(date, pattern);
}

/**
 * Format an absolute date and time, e.g. `"12 Jan 2025, 14:05"`.
 *
 * @param value - ISO-8601 string, epoch ms or `Date`.
 */
export function formatDateTime(value: DateInput): string {
  return formatDate(value, "d MMM yyyy, HH:mm");
}

/**
 * Format a **ratio** (`0..1`) as a percentage: `formatPercent(0.62) === "62%"`.
 *
 * Confidence and coverage fields from the API are ratios. Risk scores are
 * already `0..100` — use {@link formatNumber} for those.
 *
 * @param value - Ratio in `0..1`; `null`/`undefined`/`NaN` renders `"—"`.
 * @param fractionDigits - Decimals to keep (default `0`).
 */
export function formatPercent(
  value: number | null | undefined,
  fractionDigits = 0,
): string {
  if (!isFiniteNumber(value)) {
    return EMPTY_VALUE;
  }
  return `${(value * 100).toFixed(fractionDigits)}%`;
}

/**
 * Shorten a long identifier by eliding the middle, keeping both ends readable.
 *
 * `truncateMiddle("src/services/analysis/orchestrator.py", 24)`
 * -> `"src/servi…estrator.py"`
 *
 * @param value - Text to shorten.
 * @param maxLength - Maximum length of the result, including the ellipsis.
 */
export function truncateMiddle(value: string | null | undefined, maxLength = 48): string {
  if (!value) {
    return "";
  }
  if (maxLength <= 1 || value.length <= maxLength) {
    return value;
  }
  const keep = maxLength - 1;
  const head = Math.ceil(keep / 2);
  const tail = Math.floor(keep / 2);
  return `${value.slice(0, head)}…${value.slice(value.length - tail)}`;
}

/**
 * Pick the singular or plural **word** for a count.
 *
 * Returns the noun only — compose it yourself, or use {@link formatCount}.
 *
 * @example
 * `${count} ${pluralize(count, "finding")}` // "3 findings"
 */
export function pluralize(count: number, singular: string, plural?: string): string {
  if (Math.abs(count) === 1) {
    return singular;
  }
  return plural ?? `${singular}s`;
}

/**
 * Format a count together with its pluralised noun: `"3 findings"`, `"1 file"`.
 */
export function formatCount(count: number, singular: string, plural?: string): string {
  return `${formatNumber(count)} ${pluralize(count, singular, plural)}`;
}

/**
 * Shorten a commit SHA to its display form.
 *
 * @param sha - Full 40-character SHA (or any prefix of it).
 * @param length - Characters to keep (default `7`, matching GitHub).
 */
export function formatSha(sha: string | null | undefined, length = 7): string {
  if (!sha) {
    return EMPTY_VALUE;
  }
  const trimmed = sha.trim();
  return trimmed.length <= length ? trimmed : trimmed.slice(0, length);
}

/**
 * Last path segment of a repository-relative file path.
 */
export function fileName(path: string | null | undefined): string {
  if (!path) {
    return "";
  }
  const parts = path.split("/");
  return parts[parts.length - 1] ?? path;
}

/**
 * Directory portion of a repository-relative file path (empty at the root).
 */
export function directoryName(path: string | null | undefined): string {
  if (!path) {
    return "";
  }
  const index = path.lastIndexOf("/");
  return index === -1 ? "" : path.slice(0, index);
}
