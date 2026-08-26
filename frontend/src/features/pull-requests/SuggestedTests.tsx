/**
 * The test gap: changed symbols with no test, and the tests the analysis proposes writing.
 *
 * ## Two sources, deliberately merged
 *
 * `signals.missing_test_symbols` is deterministic — the graph knows which changed symbols have
 * no incoming `tests` edge — while `Finding.suggested_tests` is prose from the reasoning pass.
 * A reviewer wants one answer to "what should I test before merging this?", so the two are
 * merged into one list and each entry is labelled with where it came from: the graph's facts
 * are not the model's suggestions, and a reader deciding what to trust needs to see which is
 * which.
 *
 * The untested symbols come first. They are checkable claims about the graph rather than
 * generated prose, and `test_coverage` is 15% of the risk score, so this card is the concrete
 * form of one of the six bars in the breakdown.
 *
 * ## Nothing here is a link, and that is a data limitation
 *
 * `signals.missing_test_symbols` is a list of **qualified names** — `module.Class.method` — with
 * no file path and no symbol id beside them, while the code explorer deep-links by path, line or
 * symbol UUID (see `codeExplorerPath`). Deriving a path from a dotted name would produce links
 * that open the wrong file or nothing at all, so the names are rendered as monospace text a
 * reader can copy into the symbol search. If the signal ever carries a path, this is the one
 * place to turn back into links.
 */

import { FlaskConical, Sparkles, TestTube, type LucideIcon } from "lucide-react";
import * as React from "react";

import { EmptyState } from "@/components/common/EmptyState";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatNumber, formatPercent, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Finding, Signals } from "@/types";

/* -------------------------------------------------------------------------- */
/* Entries                                                                    */
/* -------------------------------------------------------------------------- */

type EntryKind = "untested_symbol" | "suggested_test";

interface Entry {
  readonly key: string;
  readonly kind: EntryKind;
  readonly text: string;
  /** The finding this suggestion came from, for the "why" line. */
  readonly origin: string | null;
}

interface KindStyle {
  readonly icon: LucideIcon;
  readonly label: string;
  readonly hint: string;
  readonly badge: string;
}

const KIND_STYLES: Record<EntryKind, KindStyle> = {
  untested_symbol: {
    icon: FlaskConical,
    label: "Untested",
    hint: "The dependency graph found no test covering this changed symbol.",
    badge: "border-risk-high/30 bg-risk-high/10 text-risk-high",
  },
  suggested_test: {
    icon: Sparkles,
    label: "Suggested",
    hint: "Proposed by the AI reasoning pass, alongside the finding it came from.",
    badge: "border-chart-4/30 bg-chart-4/10 text-chart-4",
  },
};

/**
 * Merge the two sources into one ordered, de-duplicated list.
 *
 * De-duplication is case-insensitive on the trimmed text, and the deterministic entry wins a
 * collision: if the graph says `VoyageService.finalize_voyage` is untested and the model
 * suggested a test with the same name, the checkable claim is the one worth showing.
 */
function buildEntries(
  signals: Signals | null | undefined,
  findings: readonly Finding[],
): Entry[] {
  const seen = new Set<string>();
  const entries: Entry[] = [];

  for (const symbol of signals?.missing_test_symbols ?? []) {
    const text = symbol.trim();
    const dedupe = text.toLowerCase();
    if (text === "" || seen.has(dedupe)) {
      continue;
    }
    seen.add(dedupe);
    entries.push({
      key: `symbol:${text}`,
      kind: "untested_symbol",
      text,
      origin: null,
    });
  }

  for (const finding of findings) {
    for (const suggestion of finding.suggested_tests ?? []) {
      const text = suggestion.trim();
      const dedupe = text.toLowerCase();
      if (text === "" || seen.has(dedupe)) {
        continue;
      }
      seen.add(dedupe);
      entries.push({
        key: `finding:${finding.id}:${text}`,
        kind: "suggested_test",
        text,
        origin: finding.title,
      });
    }
  }

  return entries;
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link SuggestedTests}. */
export interface SuggestedTestsProps {
  /** The analysis signals, for `missing_test_symbols` and the coverage ratio. */
  signals?: Signals | null;
  /** The analysis findings, for their `suggested_tests`. */
  findings?: readonly Finding[];
  /** Render skeletons instead of content. */
  isLoading?: boolean;
  /** Entries to show before collapsing the rest behind a count. Default `8`. */
  maxEntries?: number;
  className?: string;
}

export function SuggestedTests({
  signals,
  findings = [],
  isLoading = false,
  maxEntries = 8,
  className,
}: SuggestedTestsProps): React.JSX.Element {
  const entries = React.useMemo(() => buildEntries(signals, findings), [signals, findings]);
  const [expanded, setExpanded] = React.useState(false);

  const limit = Math.max(1, maxEntries);
  const visible = expanded ? entries : entries.slice(0, limit);
  const hidden = entries.length - visible.length;

  const coverageRatio = signals?.test_coverage_ratio;
  const testsAffected = signals?.tests_affected ?? 0;
  const testsChanged = signals?.tests_changed ?? 0;

  return (
    <Card className={className}>
      <CardHeader className="flex-row items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <CardTitle className="flex items-center gap-2">
            <TestTube className="size-4 text-muted-foreground" aria-hidden="true" />
            Test coverage
          </CardTitle>
          <CardDescription>
            {isLoading
              ? "Checking which changed symbols have tests…"
              : `${formatNumber(testsAffected)} existing ${testsAffected === 1 ? "test covers" : "tests cover"} this change; ${formatNumber(testsChanged)} ${testsChanged === 1 ? "test was" : "tests were"} updated in the diff.`}
          </CardDescription>
        </div>
        {isLoading || typeof coverageRatio !== "number" ? null : (
          <SimpleTooltip label="Share of the changed symbols that have a linked test. Feeds the test-coverage component of the risk score.">
            <Badge
              variant="outline"
              className={cn(
                "shrink-0 cursor-help tabular-nums",
                coverageRatio >= 0.8
                  ? "border-risk-low/30 bg-risk-low/10 text-risk-low"
                  : coverageRatio >= 0.5
                    ? "border-risk-medium/30 bg-risk-medium/10 text-risk-medium"
                    : "border-risk-high/30 bg-risk-high/10 text-risk-high",
              )}
            >
              {`${formatPercent(coverageRatio)} covered`}
            </Badge>
          </SimpleTooltip>
        )}
      </CardHeader>

      <CardContent className="space-y-3">
        {isLoading ? (
          <div aria-busy="true" className="space-y-2">
            {[0, 1, 2].map((index) => (
              <Skeleton key={index} className="h-8 w-full rounded-md" />
            ))}
          </div>
        ) : entries.length === 0 ? (
          <EmptyState
            icon={FlaskConical}
            size="sm"
            title="No test gaps found"
            description="Every changed symbol the analysis looked at already has a test, and no finding asked for a new one."
          />
        ) : (
          <>
            <ul className="space-y-1.5">
              {visible.map((entry) => {
                const style = KIND_STYLES[entry.kind];
                const Icon = style.icon;
                return (
                  <li
                    key={entry.key}
                    className="flex items-start gap-2 rounded-md border border-border bg-muted/20 px-2.5 py-1.5"
                  >
                    <SimpleTooltip label={style.hint}>
                      <span
                        className={cn(
                          "mt-px flex size-4 shrink-0 cursor-help items-center justify-center rounded",
                          style.badge,
                        )}
                      >
                        <Icon className="size-2.5" aria-hidden="true" />
                      </span>
                    </SimpleTooltip>

                    <div className="min-w-0 flex-1 space-y-0.5">
                      <span
                        className={cn(
                          "block text-xs leading-relaxed text-foreground",
                          entry.kind === "untested_symbol" && "truncate font-mono",
                        )}
                        title={entry.text}
                      >
                        {entry.kind === "untested_symbol"
                          ? truncateMiddle(entry.text, 48)
                          : entry.text}
                      </span>
                      {entry.origin === null ? null : (
                        <span className="block truncate text-[11px] text-muted-foreground">
                          {`from: ${entry.origin}`}
                        </span>
                      )}
                    </div>

                    <span className="shrink-0 text-[10px] uppercase tracking-wide text-muted-foreground">
                      {style.label}
                    </span>
                  </li>
                );
              })}
            </ul>

            {hidden > 0 || expanded ? (
              <button
                type="button"
                onClick={() => {
                  setExpanded((previous) => !previous);
                }}
                className="rounded text-xs font-medium text-primary transition-colors hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {expanded
                  ? "Show fewer"
                  : `Show ${formatNumber(hidden)} more ${hidden === 1 ? "entry" : "entries"}`}
              </button>
            ) : null}
          </>
        )}
      </CardContent>
    </Card>
  );
}
SuggestedTests.displayName = "SuggestedTests";

export default SuggestedTests;
