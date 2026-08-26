/**
 * Language mix, from `RepositoryDetail.stats.languages`.
 *
 * The payload is a file count per `Language` value. It answers a question that changes how
 * you read every other number on the page: a repository the analyzer sees as 80% TypeScript
 * has had its symbols and its graph built by the TS parser, and its risk scores reflect
 * that. A repository whose largest slice is `unknown` has a large part of itself invisible
 * to CodeLens, which is worth saying out loud rather than hiding behind a health score.
 *
 * One stacked bar plus a legend, GitHub-style. `LANGUAGE_COLORS` supplies the accents, so
 * the colours match the file-tree dots in the code explorer exactly.
 */

import { Languages } from "lucide-react";
import * as React from "react";

import { EmptyState } from "@/components/common/EmptyState";
import { LanguageDot } from "@/components/common/LanguageDot";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { LANGUAGE_COLORS, LANGUAGE_LABELS, LANGUAGES, type LanguageValue } from "@/lib/constants";
import { formatNumber, formatPercent } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Language } from "@/types";

/** Rows listed before the remainder is folded into "Other". */
const LEGEND_LIMIT = 6;

/** Narrow an arbitrary API key to a known `Language`. */
function toLanguage(value: string): LanguageValue {
  return (LANGUAGES as readonly string[]).includes(value) ? (value as LanguageValue) : "unknown";
}

/** One slice of the mix. */
interface Slice {
  language: LanguageValue;
  label: string;
  color: string;
  files: number;
  /** `0..1`, for `formatPercent`. */
  share: number;
}

function toSlices(languages: Partial<Record<Language, number>>): {
  slices: Slice[];
  total: number;
} {
  const counted: { language: LanguageValue; files: number }[] = [];
  let total = 0;

  for (const [key, files] of Object.entries(languages)) {
    if (typeof files !== "number" || !Number.isFinite(files) || files <= 0) {
      continue;
    }
    counted.push({ language: toLanguage(key), files });
    total += files;
  }

  counted.sort((left, right) =>
    right.files === left.files
      ? left.language.localeCompare(right.language)
      : right.files - left.files,
  );

  return {
    total,
    slices: counted.map((entry) => ({
      language: entry.language,
      label: LANGUAGE_LABELS[entry.language],
      color: LANGUAGE_COLORS[entry.language],
      files: entry.files,
      share: total === 0 ? 0 : entry.files / total,
    })),
  };
}

export interface LanguageBreakdownProps {
  /** `RepositoryDetail.stats.languages` — file count per language. */
  languages: Partial<Record<Language, number>> | undefined;
  /** The repository request is in flight and nothing is cached yet. */
  isLoading?: boolean;
  /** Rows in the legend before the tail is folded into "Other". Default `6`. */
  legendLimit?: number;
  className?: string;
}

export function LanguageBreakdown({
  languages,
  isLoading = false,
  legendLimit = LEGEND_LIMIT,
  className,
}: LanguageBreakdownProps): React.JSX.Element {
  const { slices, total } = React.useMemo(() => toSlices(languages ?? {}), [languages]);

  const head = slices.slice(0, legendLimit);
  const tail = slices.slice(legendLimit);
  const tailFiles = tail.reduce((sum, slice) => sum + slice.files, 0);

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="pb-3">
        <CardTitle className="text-sm">Languages</CardTitle>
        <CardDescription>
          {total === 0
            ? "File mix of the latest indexed snapshot."
            : `${formatNumber(total)} indexed files across ${formatNumber(slices.length)} ${slices.length === 1 ? "language" : "languages"}.`}
        </CardDescription>
      </CardHeader>

      <CardContent className="flex-1">
        {isLoading ? (
          <div className="space-y-3" role="status" aria-label="Loading language mix">
            <Skeleton className="h-2 w-full rounded-full" />
            <div className="space-y-2">
              {[0, 1, 2, 3].map((index) => (
                <Skeleton key={index} className="h-3 w-full" />
              ))}
            </div>
          </div>
        ) : slices.length === 0 ? (
          <EmptyState
            icon={Languages}
            size="sm"
            bordered={false}
            title="Nothing indexed"
            description="The language mix appears after the first successful index."
          />
        ) : (
          <div className="space-y-3">
            <div
              className="flex h-2 w-full overflow-hidden rounded-full bg-muted"
              role="img"
              aria-label={`Language mix: ${slices
                .map((slice) => `${slice.label} ${formatPercent(slice.share)}`)
                .join(", ")}`}
            >
              {slices.map((slice) => (
                <SimpleTooltip
                  key={slice.language}
                  label={`${slice.label} — ${formatNumber(slice.files)} files (${formatPercent(slice.share, 1)})`}
                  side="top"
                >
                  <span
                    className="h-full first:rounded-l-full last:rounded-r-full"
                    style={{
                      width: `${String(Math.max(slice.share * 100, 0.6))}%`,
                      backgroundColor: slice.color,
                    }}
                  />
                </SimpleTooltip>
              ))}
            </div>

            <ul className="space-y-1.5">
              {head.map((slice) => (
                <li key={slice.language} className="flex items-center gap-2 text-xs">
                  <LanguageDot language={slice.language} size="sm" />
                  <span className="min-w-0 flex-1 truncate text-foreground">{slice.label}</span>
                  <span className="shrink-0 font-mono tabular-nums text-muted-foreground">
                    {formatNumber(slice.files)}
                  </span>
                  <span className="w-10 shrink-0 text-right font-mono tabular-nums text-muted-foreground">
                    {formatPercent(slice.share)}
                  </span>
                </li>
              ))}
              {tail.length === 0 ? null : (
                <li className="flex items-center gap-2 text-xs">
                  <span
                    aria-hidden="true"
                    className="inline-block size-1.5 shrink-0 rounded-full bg-muted-foreground/50"
                  />
                  <span className="min-w-0 flex-1 truncate text-muted-foreground">
                    {formatNumber(tail.length)} more
                  </span>
                  <span className="shrink-0 font-mono tabular-nums text-muted-foreground">
                    {formatNumber(tailFiles)}
                  </span>
                  <span className="w-10 shrink-0 text-right font-mono tabular-nums text-muted-foreground">
                    {formatPercent(total === 0 ? 0 : tailFiles / total)}
                  </span>
                </li>
              )}
            </ul>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default LanguageBreakdown;
