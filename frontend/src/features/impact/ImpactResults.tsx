/**
 * The answer: how far a change to this symbol reaches, and why that is the verdict it is.
 *
 * Spec section 28's readout, in the order it argues:
 *
 * 1. **The verdict.** The risk band, large, with the arithmetic that produced it spelled out —
 *    not a number the reader has to trust.
 * 2. **The counts.** Direct and indirect dependents, files, APIs and tests, then the composite.
 * 3. **The shape.** Concentric rings by depth, so "wide but shallow" and "narrow but deep" look
 *    different at a glance.
 * 4. **The list.** Every affected symbol, endpoint and test, each a link into the editor.
 *
 * ## Why the risk explanation is arithmetic and not prose
 *
 * `ImpactAnalysisResult.risk_level` is derived from `blast_radius` **alone** — it is not the
 * pull-request risk score, which weighs six signals. The backend computes
 * `blast_radius = direct + indirect + apis × 2 + tests`, scales it against a 200-symbol
 * saturation point, and buckets the result on the usual 30 / 60 / 80 bands
 * (`app/services/analysis/impact.py`, `app/services/risk/weights.py::level_for_score`). Every
 * one of those constants is mirrored below so the panel can show which term dominated and how
 * far the next band is — the two questions a reader actually has about a label like "High".
 *
 * Keeping the constants here rather than recomputing the level is deliberate: the level shown is
 * always the server's `risk_level`. This only explains it.
 */

import {
  FileDiff,
  FlaskConical,
  GitFork,
  Globe,
  Network,
  Radar,
  RefreshCcwDot,
  TriangleAlert,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";

import { RiskBadge } from "@/components/common/RiskBadge";
import { ScoreRing } from "@/components/common/ScoreRing";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { BlastRadiusVisual } from "@/features/impact/BlastRadiusVisual";
import {
  endpointRow,
  graphNodeRow,
  ImpactedList,
  symbolRow,
  type ImpactedRow,
} from "@/features/impact/ImpactedList";
import { RISK_LEVELS, type RiskLevelValue } from "@/lib/constants";
import { formatNumber, truncateMiddle } from "@/lib/format";
import { riskTone, toRiskLevel } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { GraphNode, ImpactResult, UUID } from "@/types";

/* ========================================================================== */
/* The backend's arithmetic                                                   */
/* ========================================================================== */

/** `API_WEIGHT` — an affected endpoint is externally visible, so it counts double. */
const API_WEIGHT = 2;

/** `TEST_WEIGHT` — a failing test is work created, not an incident. */
const TEST_WEIGHT = 1;

/** `_BLAST_RADIUS_SATURATION` — the blast radius that maps to a score of 100. */
const BLAST_RADIUS_SATURATION = 200;

/** Inclusive upper bound of each band on the `0..100` scale (`DEFAULT_THRESHOLDS`). */
const SCORE_BANDS: Record<RiskLevelValue, number> = {
  low: 30,
  medium: 60,
  high: 80,
  critical: 100,
};

/** Scale a blast radius onto the `0..100` band scale, exactly as the backend does. */
function scaledScore(blastRadius: number): number {
  return Math.min(100, (100 * Math.max(0, blastRadius)) / BLAST_RADIUS_SATURATION);
}

/** The smallest blast radius that would land in `level`. */
function blastRadiusForLevel(level: RiskLevelValue): number {
  const index = RISK_LEVELS.indexOf(level);
  const previous = index <= 0 ? undefined : RISK_LEVELS[index - 1];
  const floorScore = previous === undefined ? 0 : SCORE_BANDS[previous];
  // The band is exclusive at its lower edge, so one more whole symbol is what crosses it.
  return Math.floor((floorScore * BLAST_RADIUS_SATURATION) / 100) + 1;
}

/** The next band up, or `null` at critical. */
function nextLevel(level: RiskLevelValue): RiskLevelValue | null {
  const index = RISK_LEVELS.indexOf(level);
  return index === -1 || index >= RISK_LEVELS.length - 1 ? null : (RISK_LEVELS[index + 1] ?? null);
}

/* ========================================================================== */
/* Counters                                                                   */
/* ========================================================================== */

interface CounterDescriptor {
  readonly key: string;
  readonly label: string;
  readonly value: number;
  readonly icon: LucideIcon;
  readonly hint: string;
}

function counters(result: ImpactResult): CounterDescriptor[] {
  return [
    {
      key: "direct",
      label: "Direct dependents",
      value: result.direct_dependents ?? 0,
      icon: GitFork,
      hint: "Symbols one hop away — they call this one, so they break first.",
    },
    {
      key: "indirect",
      label: "Indirect dependents",
      value: result.indirect_dependents ?? 0,
      icon: Network,
      hint: "Symbols two or more hops away, reached through another dependent.",
    },
    {
      key: "files",
      label: "Files affected",
      value: result.files_affected ?? 0,
      icon: FileDiff,
      hint: "Distinct files containing at least one reached symbol.",
    },
    {
      key: "apis",
      label: "APIs affected",
      value: result.apis_affected ?? 0,
      icon: Globe,
      hint: "HTTP routes in the fallout. Breaking one of these is externally visible.",
    },
    {
      key: "tests",
      label: "Tests affected",
      value: result.tests_affected ?? 0,
      icon: FlaskConical,
      hint: "Tests that cover something in the fallout — the work this change creates.",
    },
  ];
}

/** One counter tile. Dense enough that five sit in a row on a laptop. */
function Counter({ descriptor }: { descriptor: CounterDescriptor }): React.JSX.Element {
  const Icon = descriptor.icon;
  return (
    <SimpleTooltip label={descriptor.hint}>
      <div className="cursor-help rounded-lg border border-border bg-card px-3 py-2">
        <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
          <Icon aria-hidden="true" className="size-3.5 shrink-0" />
          <span className="truncate">{descriptor.label}</span>
        </div>
        <p
          className={cn(
            "mt-0.5 font-mono text-xl tabular-nums",
            descriptor.value === 0 ? "text-muted-foreground" : "text-foreground",
          )}
        >
          {formatNumber(descriptor.value)}
        </p>
      </div>
    </SimpleTooltip>
  );
}

/* ========================================================================== */
/* Verdict                                                                    */
/* ========================================================================== */

function RiskExplanation({ result }: { result: ImpactResult }): React.JSX.Element {
  const direct = result.direct_dependents ?? 0;
  const indirect = result.indirect_dependents ?? 0;
  const apis = result.apis_affected ?? 0;
  const tests = result.tests_affected ?? 0;
  const blastRadius = result.blast_radius ?? 0;
  const level = toRiskLevel(result.risk_level);
  const score = scaledScore(blastRadius);
  const upgrade = nextLevel(level);
  const distance =
    upgrade === null ? null : Math.max(0, blastRadiusForLevel(upgrade) - blastRadius);

  const terms: { label: string; detail: string; value: number }[] = [
    { label: "Direct dependents", detail: "× 1", value: direct },
    { label: "Indirect dependents", detail: "× 1", value: indirect },
    { label: "APIs affected", detail: `× ${String(API_WEIGHT)}`, value: apis * API_WEIGHT },
    { label: "Tests affected", detail: `× ${String(TEST_WEIGHT)}`, value: tests * TEST_WEIGHT },
  ];
  const dominant = terms.reduce(
    (best, term) => (term.value > best.value ? term : best),
    terms[0] ?? { label: "", detail: "", value: 0 },
  );

  return (
    <div className="space-y-2">
      <dl className="space-y-1">
        {terms.map((term) => (
          <div key={term.label} className="flex items-baseline gap-2 text-xs">
            <dt
              className={cn(
                "flex-1 truncate",
                term.label === dominant.label && dominant.value > 0
                  ? "font-medium text-foreground"
                  : "text-muted-foreground",
              )}
            >
              {term.label}
              <span className="ml-1 font-mono text-[10px] text-muted-foreground/70">
                {term.detail}
              </span>
            </dt>
            <dd className="font-mono tabular-nums text-foreground">{formatNumber(term.value)}</dd>
          </div>
        ))}
        <Separator className="my-1.5" />
        <div className="flex items-baseline gap-2 text-xs">
          <dt className="flex-1 font-medium text-foreground">Blast radius</dt>
          <dd className="font-mono text-sm tabular-nums text-foreground">
            {formatNumber(blastRadius)}
          </dd>
        </div>
      </dl>

      <p className="text-[11px] leading-relaxed text-muted-foreground">
        {formatNumber(blastRadius)} against a saturation point of{" "}
        {formatNumber(BLAST_RADIUS_SATURATION)} scores{" "}
        <span className="font-mono text-foreground">{formatNumber(score, 0)}</span> out of 100,
        which lands in the <span className={riskTone(level).text}>{riskTone(level).label}</span>{" "}
        band.
        {dominant.value > 0 && blastRadius > 0
          ? ` ${dominant.label} contribute the most (${formatNumber(dominant.value)} of ${formatNumber(blastRadius)}).`
          : ""}
      </p>

      {upgrade === null ? (
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          This is the top band. Every further dependent is already accounted for.
        </p>
      ) : distance !== null && distance > 0 ? (
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          {formatNumber(distance)} more{" "}
          {distance === 1 ? "impacted symbol" : "impacted symbols"} would make this{" "}
          {riskTone(upgrade).label.toLowerCase()}.
        </p>
      ) : null}

      <p className="text-[11px] leading-relaxed text-muted-foreground/80">
        This band describes reach only. A pull request's own risk score also weighs complexity,
        change size, churn, test coverage and security.
      </p>
    </div>
  );
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Props for {@link ImpactResults}. */
export interface ImpactResultsProps {
  repositoryId: UUID;
  result: ImpactResult;
  /** The depth that was asked for, so "reached 3 of 5" can be stated. */
  requestedDepth?: number;
  /** These results belong to a previous question; a fresher one is in flight. */
  isStale?: boolean;
  /** Open a graph node in the code explorer. */
  onSelectNode?: (node: GraphNode) => void;
  className?: string;
}

export function ImpactResults({
  repositoryId,
  result,
  requestedDepth,
  isStale = false,
  onSelectNode,
  className,
}: ImpactResultsProps): React.JSX.Element {
  const level = toRiskLevel(result.risk_level);
  const tone = riskTone(level);
  const blastRadius = result.blast_radius ?? 0;
  const cycles = result.cycles ?? [];
  const graph = result.graph;
  const truncated = graph?.truncated === true;

  // Every derived collection is memoised on `result` rather than on a `?? []` fallback: the
  // fallback would be a fresh array each render and would invalidate all of these together.
  const dependents = React.useMemo(() => result.dependents ?? [], [result]);

  /**
   * Node ids of the affected tests.
   *
   * `tests` arrives as `Symbol[]` (UUID ids) while the graph uses the analyzer's canonical
   * `"{file_path}::{qualified_name}"` form, so the ids are reconstructed rather than guessed at
   * from the path text.
   */
  const testNodeIds = React.useMemo(() => {
    const ids = new Set<string>();
    for (const test of result.tests ?? []) {
      if (test.file_path !== null && test.file_path !== undefined) {
        ids.add(`${test.file_path}::${test.qualified_name}`);
      }
    }
    return ids;
  }, [result]);

  const directRows = React.useMemo<ImpactedRow[]>(
    () => (result.dependents ?? []).filter((node) => (node.depth ?? 1) <= 1).map(graphNodeRow),
    [result],
  );
  const indirectRows = React.useMemo<ImpactedRow[]>(
    () => (result.dependents ?? []).filter((node) => (node.depth ?? 1) > 1).map(graphNodeRow),
    [result],
  );
  const dependencyRows = React.useMemo<ImpactedRow[]>(
    () => (result.dependencies ?? []).map(graphNodeRow),
    [result],
  );
  const endpointRows = React.useMemo<ImpactedRow[]>(
    () => (result.endpoints ?? []).map(endpointRow),
    [result],
  );
  const testRows = React.useMemo<ImpactedRow[]>(
    () => (result.tests ?? []).map((test) => symbolRow(test, "test")),
    [result],
  );

  return (
    <div className={cn("space-y-4", isStale && "opacity-60 transition-opacity", className)}>
      {/* Verdict --------------------------------------------------------- */}
      <div className="grid gap-4 lg:grid-cols-[minmax(0,20rem)_minmax(0,1fr)]">
        <Card className={cn("border-l-2", tone.border)}>
          <CardHeader className="pb-2">
            <CardTitle className="flex items-center gap-2 text-sm">
              <Radar aria-hidden="true" className="size-4 text-muted-foreground" />
              Impact
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex items-center gap-4">
              <ScoreRing
                value={scaledScore(blastRadius)}
                level={level}
                label="Reach"
                size="lg"
                showValue
                ariaLabel={`Blast-radius score ${formatNumber(scaledScore(blastRadius), 0)} of 100, ${tone.label}`}
              />
              <div className="min-w-0 space-y-1.5">
                <RiskBadge level={level} size="lg" showDot />
                <p className="font-mono text-xs text-foreground" title={result.root.qualified_name}>
                  {truncateMiddle(result.root.qualified_name, 40)}
                </p>
                <p
                  className="truncate font-mono text-[10px] text-muted-foreground"
                  title={result.root.file_path}
                >
                  {result.root.file_path}
                </p>
                <p className="font-mono text-[10px] text-muted-foreground">
                  reached depth {formatNumber(result.max_depth ?? 0)}
                  {requestedDepth === undefined ? "" : ` of ${formatNumber(requestedDepth)}`}
                </p>
              </div>
            </div>
            <Separator />
            <RiskExplanation result={result} />
          </CardContent>
        </Card>

        <div className="space-y-4">
          {/* Counters ---------------------------------------------------- */}
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-5">
            {counters(result).map((descriptor) => (
              <Counter key={descriptor.key} descriptor={descriptor} />
            ))}
          </div>

          {/* Warnings ---------------------------------------------------- */}
          {truncated ? (
            <div
              role="status"
              className="flex items-start gap-2 rounded-lg border border-risk-medium/30 bg-risk-medium/10 px-3 py-2 text-[11px] leading-relaxed text-risk-medium"
            >
              <TriangleAlert aria-hidden="true" className="mt-px size-3.5 shrink-0" />
              <span>
                The traversal hit the server's node cap, so every count above is a{" "}
                <strong className="font-medium">lower bound</strong>. Narrow the relationship
                types or reduce the depth for an exact answer.
              </span>
            </div>
          ) : null}

          {cycles.length > 0 ? (
            <div className="rounded-lg border border-risk-high/30 bg-risk-high/10 px-3 py-2">
              <div className="flex items-start gap-2 text-[11px] leading-relaxed text-risk-high">
                <RefreshCcwDot aria-hidden="true" className="mt-px size-3.5 shrink-0" />
                <span>
                  This symbol sits inside{" "}
                  {cycles.length === 1 ? "a dependency cycle" : `${formatNumber(cycles.length)} dependency cycles`}
                  . A change propagates back to itself, so "how far does this reach" has no
                  clean answer — the cycle has to be broken first.
                </span>
              </div>
              <ul className="mt-1.5 space-y-1">
                {cycles.slice(0, 5).map((cycle, position) => (
                  <li
                    key={`${String(position)}-${cycle[0] ?? ""}`}
                    className="truncate font-mono text-[10px] text-risk-high/90"
                    title={cycle.join(" → ")}
                  >
                    {cycle
                      .map((nodeId) => nodeId.split("::").pop() ?? nodeId)
                      .join(" → ")}
                  </li>
                ))}
                {cycles.length > 5 ? (
                  <li className="font-mono text-[10px] text-risk-high/80">
                    …and {formatNumber(cycles.length - 5)} more
                  </li>
                ) : null}
              </ul>
            </div>
          ) : null}

          {/* Rings ------------------------------------------------------- */}
          <Card>
            <CardHeader className="pb-1">
              <CardTitle className="text-sm">Blast radius by depth</CardTitle>
            </CardHeader>
            <CardContent>
              <BlastRadiusVisual
                root={result.root}
                impacted={dependents}
                edges={graph?.edges}
                maxDepth={result.max_depth}
                testNodeIds={testNodeIds}
                onSelectNode={onSelectNode}
              />
            </CardContent>
          </Card>
        </div>
      </div>

      {/* Lists ----------------------------------------------------------- */}
      <div className="grid gap-4 xl:grid-cols-2">
        <ImpactedList
          repositoryId={repositoryId}
          title="Direct dependents"
          description="One hop away. These call the symbol, so they break first."
          rows={directRows}
          emptyLabel="Nothing calls this symbol directly."
          icon={GitFork}
        />
        <ImpactedList
          repositoryId={repositoryId}
          title="Indirect dependents"
          description="Two or more hops away, reached through another dependent."
          rows={indirectRows}
          emptyLabel="The fallout does not spread past the direct callers."
          icon={Network}
        />
        <ImpactedList
          repositoryId={repositoryId}
          title="Affected API endpoints"
          description="HTTP routes in the fallout. Breaking one is somebody else's outage."
          rows={endpointRows}
          emptyLabel="No HTTP route is reachable from this symbol."
          icon={Globe}
        />
        <ImpactedList
          repositoryId={repositoryId}
          title="Affected tests"
          description="Tests covering something in the fallout — run these first."
          rows={testRows}
          emptyLabel="No test covers anything in this blast radius. A change here has nothing to catch it."
          icon={FlaskConical}
        />
      </div>

      {/* What the root itself relies on ---------------------------------- */}
      {dependencyRows.length === 0 ? null : (
        <details className="rounded-lg border border-border bg-card">
          <summary className="cursor-pointer select-none px-3 py-2 text-sm font-medium text-card-foreground marker:text-muted-foreground">
            What this symbol relies on
            <Badge variant="outline" className="ml-2 font-mono text-[10px]">
              {formatNumber(dependencyRows.length)}
            </Badge>
          </summary>
          <div className="border-t border-border p-3">
            <ImpactedList
              repositoryId={repositoryId}
              title="Dependencies"
              description="The other direction: what the root itself calls. Changing one of these can break the root."
              rows={dependencyRows}
              emptyLabel="This symbol depends on nothing the analyzer could resolve."
              icon={Radar}
              className="border-0"
            />
          </div>
        </details>
      )}
    </div>
  );
}

export default ImpactResults;
