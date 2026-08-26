/**
 * Change impact — the blast radius of this pull request.
 *
 * Renders the readout from the requirements' section 25 verbatim: files, symbols, APIs and
 * tests affected, then the single blast-radius number and its band. That layout is deliberate.
 * The four counts are what a reviewer can act on ("two endpoints move"), and the number is the
 * summary the risk engine actually consumes, so the counts come first and the number closes
 * the argument rather than opening it.
 *
 * ## Where each number comes from
 *
 * `PRAnalysis` carries the four counters as columns; `signals` carries the traversal detail
 * behind them (`direct_dependents`, `indirect_dependents`, `cycles_touched`, and the
 * public-symbol signature changes). "Files affected" is `files_changed` — the diff's own
 * files — because that is what the analysis persists; the graph walk is what turns those files
 * into the symbol, API and test counts.
 *
 * The band comes from `blastRadiusLevel` in `lib/risk.ts`, which is a *presentation* ramp over
 * the impacted-symbol count and is independent of the PR's own `risk_level`. They are allowed
 * to differ: a wide but well-tested change is high blast radius and medium risk, and saying so
 * is more useful than forcing them to agree.
 */

import {
  FileDiff,
  FlaskConical,
  GitFork,
  Globe,
  Network,
  Radar,
  RefreshCcwDot,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { ErrorState } from "@/components/common/ErrorState";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatNumber } from "@/lib/format";
import { blastRadiusLevel, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { PRAnalysis, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Rows                                                                       */
/* -------------------------------------------------------------------------- */

interface ImpactRow {
  readonly key: string;
  readonly label: string;
  readonly value: number;
  readonly icon: LucideIcon;
  readonly hint: string;
}

/** One label / count pair, laid out as a ledger line so the numbers align. */
function ImpactLine({ row }: { row: ImpactRow }): React.JSX.Element {
  const Icon = row.icon;
  return (
    <li className="flex items-center justify-between gap-3 py-1.5">
      <SimpleTooltip label={row.hint}>
        <span className="flex cursor-help items-center gap-2 text-sm text-muted-foreground">
          <Icon className="size-3.5 shrink-0" aria-hidden="true" />
          {row.label}
        </span>
      </SimpleTooltip>
      <span
        className={cn(
          "font-mono text-sm tabular-nums",
          row.value === 0 ? "text-muted-foreground" : "font-medium text-foreground",
        )}
      >
        {formatNumber(row.value)}
      </span>
    </li>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link BlastRadiusCard}. */
export interface BlastRadiusCardProps {
  /** The newest analysis. `null`/`undefined` renders the "not analysed" state. */
  analysis?: PRAnalysis | null;
  /** Owning repository, for the link into the impact explorer. */
  repositoryId: UUID;
  /** Render skeletons instead of content. */
  isLoading?: boolean;
  /** A request failure (a 404 from the risk endpoint is not one — pass `null` instead). */
  error?: unknown;
  /** Retry handler for the error state. */
  onRetry?: () => void;
  className?: string;
}

export function BlastRadiusCard({
  analysis,
  repositoryId,
  isLoading = false,
  error,
  onRetry,
  className,
}: BlastRadiusCardProps): React.JSX.Element {
  const signals = analysis?.signals;
  const blastRadius = analysis?.blast_radius ?? 0;
  const level = blastRadiusLevel(blastRadius);
  const tone = riskTone(level);
  const hasAnalysis = analysis !== null && analysis !== undefined;

  const rows: ImpactRow[] = React.useMemo(
    () => [
      {
        key: "files",
        label: "Files affected",
        value: analysis?.files_changed ?? 0,
        icon: FileDiff,
        hint: "Files the diff touches.",
      },
      {
        key: "symbols",
        label: "Symbols affected",
        value: analysis?.symbols_affected ?? 0,
        icon: Network,
        hint: "Symbols the dependency walk reaches from the changed ones, at any depth.",
      },
      {
        key: "apis",
        label: "APIs affected",
        value: analysis?.apis_affected ?? 0,
        icon: Globe,
        hint: "HTTP endpoints in the fallout — the part of the blast radius your callers can see.",
      },
      {
        key: "tests",
        label: "Tests affected",
        value: analysis?.tests_affected ?? 0,
        icon: FlaskConical,
        hint: "Test symbols that cover something this change reaches.",
      },
    ],
    [analysis],
  );

  const changedSymbols = analysis?.symbols_changed ?? 0;
  const directDependents = signals?.direct_dependents ?? 0;
  const indirectDependents = signals?.indirect_dependents ?? 0;
  const cyclesTouched = signals?.cycles_touched ?? 0;
  const breakingSignatures = (signals?.signature_changes ?? []).filter(
    (change) => change.is_breaking === true,
  ).length;

  return (
    <Card className={className}>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Radar className="size-4 text-muted-foreground" aria-hidden="true" />
          Change impact
        </CardTitle>
        <CardDescription>What this diff reaches through the dependency graph.</CardDescription>
      </CardHeader>

      <CardContent className="space-y-4">
        {error !== undefined && error !== null ? (
          <ErrorState
            error={error}
            onRetry={onRetry}
            size="sm"
            description="The impact counters could not be loaded."
          />
        ) : isLoading ? (
          <div aria-busy="true" className="space-y-3">
            {rows.map((row) => (
              <div key={row.key} className="flex items-center justify-between gap-3">
                <Skeleton className="h-3.5 w-32" />
                <Skeleton className="h-3.5 w-10" />
              </div>
            ))}
            <Skeleton className="h-16 w-full rounded-md" />
          </div>
        ) : (
          <>
            <ul className="divide-y divide-border">
              {rows.map((row) => (
                <ImpactLine key={row.key} row={row} />
              ))}
            </ul>

            {/* The number the risk engine consumes ---------------------- */}
            <div
              className={cn(
                "flex items-center justify-between gap-4 rounded-md border p-3",
                tone.border,
                tone.bgSoft,
              )}
            >
              <div className="min-w-0">
                <p className="text-xs uppercase tracking-wide text-muted-foreground">
                  Blast radius
                </p>
                <p className={cn("text-2xl font-semibold tabular-nums", tone.text)}>
                  {hasAnalysis ? formatNumber(blastRadius) : "—"}
                </p>
              </div>
              <Badge variant="outline" className={cn("shrink-0 text-sm", tone.badge)}>
                <span className={cn("size-2 rounded-full", tone.dot)} aria-hidden="true" />
                {tone.label}
              </Badge>
            </div>

            {hasAnalysis ? (
              <>
                <Separator />

                {/* Traversal detail ------------------------------------ */}
                <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted-foreground">Symbols changed</dt>
                    <dd className="font-mono tabular-nums text-foreground">
                      {formatNumber(changedSymbols)}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted-foreground">Direct dependents</dt>
                    <dd className="font-mono tabular-nums text-foreground">
                      {formatNumber(directDependents)}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted-foreground">Indirect dependents</dt>
                    <dd className="font-mono tabular-nums text-foreground">
                      {formatNumber(indirectDependents)}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted-foreground">Cycles touched</dt>
                    <dd
                      className={cn(
                        "font-mono tabular-nums",
                        cyclesTouched > 0 ? "text-risk-high" : "text-foreground",
                      )}
                    >
                      {formatNumber(cyclesTouched)}
                    </dd>
                  </div>
                </dl>

                {breakingSignatures > 0 ? (
                  <p className="flex items-start gap-2 rounded-md border border-risk-critical/30 bg-risk-critical/10 p-2.5 text-xs text-risk-critical">
                    <RefreshCcwDot className="mt-px size-3.5 shrink-0" aria-hidden="true" />
                    <span>
                      {`${formatNumber(breakingSignatures)} public ${breakingSignatures === 1 ? "signature" : "signatures"} changed in a breaking way. Callers outside this diff will not compile against the new shape.`}
                    </span>
                  </p>
                ) : null}

                <Link
                  to={repositorySectionPath(repositoryId, "impact")}
                  className="inline-flex items-center gap-1.5 rounded text-xs font-medium text-primary transition-colors hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <GitFork className="size-3.5" aria-hidden="true" />
                  Trace a symbol&apos;s blast radius
                </Link>
              </>
            ) : (
              <p className="text-xs leading-relaxed text-muted-foreground">
                No analysis has run for this head commit, so nothing has been traced through the
                graph yet.
              </p>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
BlastRadiusCard.displayName = "BlastRadiusCard";

export default BlastRadiusCard;
