/**
 * The findings of one analysis, grouped by severity.
 *
 * ## Two lists, not one filtered list
 *
 * The findings that reached GitHub and the findings the ADR-0009 gate dropped are different
 * kinds of information, so they are different sections rather than one list with a toggle.
 * The top section is what a reviewer already saw on the pull request; the "Not posted to
 * GitHub" section — dimmed, collapsed by default, each row carrying its reason — is what only
 * this dashboard can show them. That section is a deliberate product decision: a filter whose
 * work is invisible cannot be tuned, and a reviewer who cannot see what was withheld has no
 * reason to trust what was not.
 *
 * ## Ordering is not a detail
 *
 * Within a severity group the order comes from `sortFindings` in `lib/risk.ts` — severity,
 * then confidence, then file and line — so the list reads like a walkthrough of the diff and
 * two renders of the same data never disagree. The server's order is insertion order, and
 * `usePullRequestFindings` already applies this sort in its `select`; applying it again here is
 * idempotent and keeps the component correct when it is handed `PullRequestDetail.findings`
 * straight from the detail payload instead.
 */

import { CircleSlash, EyeOff, ShieldCheck } from "lucide-react";
import * as React from "react";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Skeleton } from "@/components/ui/skeleton";
import {
  FindingCard,
  PUBLISH_CONFIDENCE_THRESHOLD,
  wasPostedToGitHub,
} from "@/features/pull-requests/FindingCard";
import { SEVERITY_LEVELS, type SeverityValue } from "@/lib/constants";
import { formatNumber } from "@/lib/format";
import { severityTone, sortFindings, toSeverity } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { Finding, UUID } from "@/types";

/** Most severe first — the order the groups are rendered in. */
const SEVERITY_DESC: readonly SeverityValue[] = [...SEVERITY_LEVELS].reverse();

/* -------------------------------------------------------------------------- */
/* Grouping                                                                   */
/* -------------------------------------------------------------------------- */

interface SeverityGroup {
  readonly severity: SeverityValue;
  readonly findings: Finding[];
}

/**
 * Bucket findings by severity, most severe group first, dropping empty groups.
 *
 * Ordering *within* a group is inherited from the incoming array, which the caller has already
 * passed through `sortFindings`; bucketing is stable, so confidence and file order survive.
 */
function groupBySeverity(findings: readonly Finding[]): SeverityGroup[] {
  const buckets = new Map<SeverityValue, Finding[]>();
  for (const finding of findings) {
    const severity = toSeverity(finding.severity);
    const bucket = buckets.get(severity);
    if (bucket === undefined) {
      buckets.set(severity, [finding]);
    } else {
      bucket.push(finding);
    }
  }
  return SEVERITY_DESC.flatMap((severity) => {
    const bucket = buckets.get(severity);
    return bucket === undefined || bucket.length === 0 ? [] : [{ severity, findings: bucket }];
  });
}

/** A group heading: the severity, its count, and a rule to the right. */
function GroupHeading({
  severity,
  count,
}: {
  severity: SeverityValue;
  count: number;
}): React.JSX.Element {
  const tone = severityTone(severity);
  return (
    <div className="flex items-center gap-2 pt-1">
      <span aria-hidden="true" className={cn("size-2 rounded-full", tone.dot)} />
      <h3 className={cn("text-xs font-semibold uppercase tracking-wide", tone.text)}>
        {tone.label}
      </h3>
      <span className="font-mono text-xs tabular-nums text-muted-foreground">
        {formatNumber(count)}
      </span>
      <span aria-hidden="true" className="h-px flex-1 bg-border" />
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* List                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link FindingsList}. */
export interface FindingsListProps {
  /** Every finding of the analysis — published and suppressed alike. */
  findings: readonly Finding[];
  /** Owning repository, for the `file:line` links into the code explorer. */
  repositoryId: UUID;
  /** The pull request's `html_url`, so published findings can link to their comment. */
  pullRequestHtmlUrl?: string;
  /** Render skeletons instead of content. */
  isLoading?: boolean;
  /** A request failure. */
  error?: unknown;
  /** Retry handler for the error state. */
  onRetry?: () => void;
  /** Confidence gate. Default {@link PUBLISH_CONFIDENCE_THRESHOLD}. */
  confidenceThreshold?: number;
  /** Expand the most severe finding on first render. Default `true`. */
  openFirst?: boolean;
  /** Rendered under the heading, e.g. an "analysis is still running" note. */
  notice?: React.ReactNode;
  className?: string;
}

export function FindingsList({
  findings,
  repositoryId,
  pullRequestHtmlUrl,
  isLoading = false,
  error,
  onRetry,
  confidenceThreshold = PUBLISH_CONFIDENCE_THRESHOLD,
  openFirst = true,
  notice,
  className,
}: FindingsListProps): React.JSX.Element {
  const { postedGroups, suppressed, postedCount } = React.useMemo(() => {
    const sorted = sortFindings(findings);
    const posted: Finding[] = [];
    const dropped: Finding[] = [];
    for (const finding of sorted) {
      if (wasPostedToGitHub(finding, confidenceThreshold)) {
        posted.push(finding);
      } else {
        dropped.push(finding);
      }
    }
    return {
      postedGroups: groupBySeverity(posted),
      suppressed: dropped,
      postedCount: posted.length,
    };
  }, [findings, confidenceThreshold]);

  const [showSuppressed, setShowSuppressed] = React.useState(false);

  /* The single most severe, most confident finding opens itself: on a high-risk PR that is
     the one sentence the reader came for, and every other card stays collapsed. */
  const firstOpenId = openFirst ? postedGroups[0]?.findings[0]?.id : undefined;

  return (
    <Card className={className}>
      <CardHeader className="flex-row items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <CardTitle>Findings</CardTitle>
          <CardDescription>
            {isLoading
              ? "Loading the analysis results…"
              : postedCount === 0 && suppressed.length === 0
                ? "Nothing was flagged on this pull request."
                : `${formatNumber(postedCount)} posted to the pull request${
                    suppressed.length === 0
                      ? ""
                      : `, ${formatNumber(suppressed.length)} withheld by the filter`
                  }.`}
          </CardDescription>
        </div>
        {isLoading || postedCount === 0 ? null : (
          <Badge variant="outline" className="shrink-0 tabular-nums">
            {formatNumber(postedCount)}
          </Badge>
        )}
      </CardHeader>

      <CardContent className="space-y-4">
        {notice}

        {error !== undefined && error !== null ? (
          <ErrorState
            error={error}
            onRetry={onRetry}
            size="sm"
            description="The findings for this analysis could not be loaded."
          />
        ) : isLoading ? (
          <div aria-busy="true" className="space-y-2">
            {[0, 1, 2].map((index) => (
              <div key={index} className="space-y-2 rounded-lg border border-border p-3">
                <div className="flex gap-2">
                  <Skeleton className="h-4 w-20" />
                  <Skeleton className="h-4 w-24" />
                </div>
                <Skeleton className="h-3.5 w-3/4" />
                <Skeleton className="h-3 w-1/2" />
              </div>
            ))}
          </div>
        ) : (
          <>
            {/* Posted to GitHub ---------------------------------------- */}
            {postedCount === 0 ? (
              <EmptyState
                icon={ShieldCheck}
                size="sm"
                title="No findings posted"
                description={
                  suppressed.length === 0
                    ? "The analysis found nothing worth commenting on. Deterministic checks, static analysis and the AI pass all came back clean."
                    : "Everything this analysis produced was withheld by the publishing filter. The withheld findings are listed below."
                }
              />
            ) : (
              <div className="space-y-3">
                {postedGroups.map((group) => (
                  <section key={group.severity} className="space-y-2">
                    <GroupHeading severity={group.severity} count={group.findings.length} />
                    <ul className="space-y-2">
                      {group.findings.map((finding) => (
                        <li key={finding.id}>
                          <FindingCard
                            finding={finding}
                            repositoryId={repositoryId}
                            pullRequestHtmlUrl={pullRequestHtmlUrl}
                            confidenceThreshold={confidenceThreshold}
                            defaultOpen={finding.id === firstOpenId}
                          />
                        </li>
                      ))}
                    </ul>
                  </section>
                ))}
              </div>
            )}

            {/* Withheld by the filter --------------------------------- */}
            {suppressed.length === 0 ? null : (
              <Collapsible
                open={showSuppressed}
                onOpenChange={setShowSuppressed}
                className="rounded-lg border border-dashed border-border bg-muted/20"
              >
                <CollapsibleTrigger asChild>
                  <button
                    type="button"
                    className="flex w-full items-center gap-2 rounded-lg px-3 py-2.5 text-left transition-colors hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <CircleSlash
                      className="size-4 shrink-0 text-muted-foreground"
                      aria-hidden="true"
                    />
                    <span className="min-w-0 flex-1">
                      <span className="block text-sm font-medium text-foreground">
                        Not posted to GitHub
                      </span>
                      <span className="block text-xs text-muted-foreground">
                        {`${formatNumber(suppressed.length)} ${suppressed.length === 1 ? "finding was" : "findings were"} withheld by the publishing filter. Shown here so its precision can be judged.`}
                      </span>
                    </span>
                    <Badge variant="secondary" className="shrink-0 tabular-nums">
                      {formatNumber(suppressed.length)}
                    </Badge>
                    <EyeOff
                      className={cn(
                        "size-4 shrink-0 text-muted-foreground transition-opacity",
                        showSuppressed && "opacity-40",
                      )}
                      aria-hidden="true"
                    />
                  </button>
                </CollapsibleTrigger>

                <CollapsibleContent>
                  <ul className="space-y-2 px-3 pb-3">
                    {suppressed.map((finding) => (
                      <li key={finding.id}>
                        <FindingCard
                          finding={finding}
                          repositoryId={repositoryId}
                          pullRequestHtmlUrl={pullRequestHtmlUrl}
                          confidenceThreshold={confidenceThreshold}
                          suppressed
                        />
                      </li>
                    ))}
                  </ul>
                </CollapsibleContent>
              </Collapsible>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
FindingsList.displayName = "FindingsList";

export default FindingsList;
