/* eslint-disable react-refresh/only-export-components -- `wasPostedToGitHub` and `suppressionReason` are exported beside the card because they are the ADR-0009 gate as the client can see it; `FindingsList` partitions with the first and the card explains with the second, and splitting them into a separate module would let the two halves of one rule drift. */
/**
 * One finding, with its evidence.
 *
 * ## Why this component is the trust surface
 *
 * A review bot is believed or ignored on the strength of its citations. So every claim here
 * arrives with the machinery behind it: the `source` that produced it (dependency graph,
 * static analysis, AI reasoning), the `evidence` strings the analysis actually saw, the
 * `confidence` the publishing gate judged it on, and the `rule_id` when a tool named one.
 * Nothing is paraphrased and nothing is hidden — if a finding cited no evidence, this card
 * says so, because that is exactly the kind of finding a reviewer should distrust.
 *
 * ## Suppression is a feature, not a debug view
 *
 * ADR-0009 filters findings before anything reaches GitHub: below-threshold confidence,
 * unsupported evidence, lines the diff never touched, duplicates, below-minimum severity, and
 * anything past the comment cap. Everything dropped is still persisted with
 * `status = "suppressed"`. Surfacing those here — dimmed, in their own section, with the
 * reason — is the point of the dashboard existing separately from the PR: it is how the
 * filter's precision can be judged rather than trusted.
 *
 * ### The reason is inferred, and says so
 *
 * The server computes an exact drop reason (`DROP_REASONS` in
 * `backend/app/services/ai/filter.py`) but **does not persist it**: `FindingRead` has no
 * suppression-reason field. So {@link suppressionReason} re-derives the reasons that *are*
 * decidable from the row — confidence below the gate, severity below the publish floor, no
 * evidence cited — and falls back to an explicitly vague sentence rather than inventing a
 * specific one. The strings mirror the server's wording so the two never look like different
 * systems.
 */

import {
  Braces,
  ChevronRight,
  CircleSlash,
  ExternalLink,
  FileCode,
  Lightbulb,
  ListChecks,
  Quote,
  ShieldAlert,
  Sparkles,
  Wrench,
  type LucideIcon,
} from "lucide-react";
import { GithubMark } from "@/components/common/GithubMark";
import * as React from "react";
import { Link } from "react-router-dom";

import { Markdown } from "@/components/common/Markdown";
import { SeverityBadge } from "@/components/common/SeverityBadge";
import { codeExplorerPath } from "@/components/layout/CommandPalette";
import { Badge } from "@/components/ui/badge";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Progress } from "@/components/ui/progress";
import { SimpleTooltip } from "@/components/ui/tooltip";
import {
  FINDING_CATEGORY_LABELS,
  FINDING_SOURCE_LABELS,
  SEVERITY_LEVELS,
  type FindingCategoryValue,
  type FindingSourceValue,
} from "@/lib/constants";
import { formatNumber, formatPercent } from "@/lib/format";
import { isHighConfidence, severityTone, severityWeight, toSeverity } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { Finding, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* The publishing gate, as the client can see it                              */
/* -------------------------------------------------------------------------- */

/**
 * `settings.finding_confidence_threshold` — the confidence a finding needs before it is
 * commented on the PR. Mirrors `backend/app/core/config.py`, and matches the default the
 * findings endpoint applies to `min_confidence`.
 */
export const PUBLISH_CONFIDENCE_THRESHOLD = 0.7;

/**
 * `settings.min_severity_to_publish` — the lowest severity published as an inline comment.
 * Mirrors `backend/app/core/config.py`.
 */
export const MIN_SEVERITY_TO_PUBLISH = "medium";

/**
 * Whether a finding reached GitHub.
 *
 * `status` is authoritative once the publisher has run: `"suppressed"` was dropped by the
 * gate, `"published"` and `"resolved"` were posted. `"pending"` is the in-between state — the
 * analysis stored it but nothing has published yet — so it is judged against the gate the
 * publisher will apply, which keeps the section headings honest mid-run rather than
 * optimistic.
 */
export const wasPostedToGitHub = (
  finding: Finding,
  confidenceThreshold = PUBLISH_CONFIDENCE_THRESHOLD,
): boolean => {
  if (finding.status === "suppressed") {
    return false;
  }
  if (finding.status === "published" || finding.status === "resolved") {
    return true;
  }
  return (
    isHighConfidence(finding.confidence, confidenceThreshold) &&
    severityWeight(finding.severity) >= severityWeight(MIN_SEVERITY_TO_PUBLISH)
  );
};

/**
 * Why a finding was not posted, in the server's own words where the row allows it.
 *
 * The wording is copied from `DROP_REASONS` in `backend/app/services/ai/filter.py`. Only the
 * checks that are decidable from a persisted row are made; the rest of the pipeline's reasons
 * (line scope, duplicate, comment cap) leave no trace on the finding, so they collapse into
 * one deliberately non-specific sentence.
 */
export const suppressionReason = (
  finding: Finding,
  confidenceThreshold = PUBLISH_CONFIDENCE_THRESHOLD,
): string => {
  if (!isHighConfidence(finding.confidence, confidenceThreshold)) {
    return "Confidence below the publishing threshold.";
  }
  if (severityWeight(finding.severity) < severityWeight(MIN_SEVERITY_TO_PUBLISH)) {
    return "Below the minimum severity published as an inline comment.";
  }
  if ((finding.evidence ?? []).length === 0) {
    return "The finding cited no evidence.";
  }
  return "Filtered before publishing — the exact stage is not recorded on the finding.";
};

/* -------------------------------------------------------------------------- */
/* Source presentation                                                       */
/* -------------------------------------------------------------------------- */

/**
 * Icon per finding source. Deterministic sources get structural glyphs, the model gets the
 * sparkle: a reviewer should be able to tell at a glance which claims came from a graph walk
 * and which from a language model, because that changes how they should be read.
 */
const SOURCE_ICONS: Record<FindingSourceValue, LucideIcon> = {
  graph_analysis: Braces,
  static_analysis: Wrench,
  test_analysis: ListChecks,
  risk_engine: ShieldAlert,
  llm: Sparkles,
  ml: Sparkles,
};

function sourceLabel(source: string): string {
  return FINDING_SOURCE_LABELS[source as FindingSourceValue] ?? source;
}

function categoryLabel(category: string): string {
  return FINDING_CATEGORY_LABELS[category as FindingCategoryValue] ?? category;
}

/** `path/to/file.py:42` — or just the path when the finding has no line. */
function locationLabel(filePath: string, line: number | null | undefined): string {
  return typeof line === "number" && line > 0 ? `${filePath}:${String(line)}` : filePath;
}

/* -------------------------------------------------------------------------- */
/* Confidence meter                                                          */
/* -------------------------------------------------------------------------- */

/**
 * The confidence, as a bar against the gate.
 *
 * The threshold is drawn as a tick so the number is read *relative to the line it had to
 * clear*, which is the only reading that matters here.
 */
function ConfidenceMeter({
  confidence,
  threshold,
}: {
  confidence: number;
  threshold: number;
}): React.JSX.Element {
  const cleared = confidence >= threshold;
  const percent = Math.min(100, Math.max(0, confidence * 100));
  const tickPercent = Math.min(100, Math.max(0, threshold * 100));

  return (
    <div className="space-y-1">
      <div className="flex items-baseline justify-between gap-3">
        <span className="text-xs font-medium text-foreground">Confidence</span>
        <span className="font-mono text-xs tabular-nums text-muted-foreground">
          {formatPercent(confidence, 0)}
          <span className="text-muted-foreground/70">{` / ${formatPercent(threshold, 0)} to post`}</span>
        </span>
      </div>
      <div className="relative">
        <Progress
          value={percent}
          aria-label={`Confidence ${formatPercent(confidence, 0)}, publishing threshold ${formatPercent(threshold, 0)}`}
          className="h-1.5"
          indicatorClassName={cleared ? "bg-risk-low" : "bg-risk-medium"}
        />
        {/* The gate, drawn where it falls: the number only means something next to it. */}
        <span
          aria-hidden="true"
          style={{ left: `${String(tickPercent)}%` }}
          className="absolute -top-0.5 h-2.5 w-px -translate-x-1/2 bg-foreground/60"
        />
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link FindingCard}. */
export interface FindingCardProps {
  /** The finding to render. */
  finding: Finding;
  /**
   * Owning repository. Without it the `file:line` reference renders as inert text rather than
   * as a link, because the code explorer is repository-scoped.
   */
  repositoryId?: UUID;
  /**
   * The pull request's `html_url`, needed to build the "view on GitHub" link. GitHub anchors a
   * review comment as `#discussion_r{comment_id}` on the PR page, so the link needs both
   * halves and is omitted when either is missing.
   */
  pullRequestHtmlUrl?: string;
  /** Start expanded. Default `false`. */
  defaultOpen?: boolean;
  /**
   * Render dimmed, with the suppression reason. Set by {@link FindingsList} for everything the
   * ADR-0009 gate dropped; the card does not decide this for itself, so a caller can render a
   * single finding either way.
   */
  suppressed?: boolean;
  /** Confidence gate to compare against. Default {@link PUBLISH_CONFIDENCE_THRESHOLD}. */
  confidenceThreshold?: number;
  className?: string;
}

export function FindingCard({
  finding,
  repositoryId,
  pullRequestHtmlUrl,
  defaultOpen = false,
  suppressed = false,
  confidenceThreshold = PUBLISH_CONFIDENCE_THRESHOLD,
  className,
}: FindingCardProps): React.JSX.Element {
  const [open, setOpen] = React.useState(defaultOpen);

  const severity = toSeverity(finding.severity);
  const tone = severityTone(severity);
  const SourceIcon = SOURCE_ICONS[finding.source as FindingSourceValue] ?? Braces;
  const evidence = finding.evidence ?? [];
  const suggestedTests = finding.suggested_tests ?? [];
  const confidence = finding.confidence ?? 0;
  const location = locationLabel(finding.file_path, finding.line);

  const commentHref =
    finding.github_comment_id == null || pullRequestHtmlUrl === undefined
      ? null
      : `${pullRequestHtmlUrl}#discussion_r${String(finding.github_comment_id)}`;

  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className={cn(
        "rounded-lg border bg-card transition-colors",
        suppressed
          ? "border-dashed border-border opacity-70 hover:opacity-100"
          : cn("border-border", open && "border-l-2", open && tone.border),
        className,
      )}
    >
      {/* Header — always visible ---------------------------------------- */}
      <div className="flex items-start gap-3 p-3">
        <span
          aria-hidden="true"
          className={cn("mt-1.5 size-2 shrink-0 rounded-full", tone.dot)}
        />

        <div className="min-w-0 flex-1 space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <SeverityBadge
              severity={finding.severity}
              confidence={finding.confidence}
              confidenceThreshold={confidenceThreshold}
              size="sm"
            />
            <Badge variant="outline" className="text-[10px]">
              {categoryLabel(finding.category)}
            </Badge>
            <SimpleTooltip label={`Produced by ${sourceLabel(finding.source)}`}>
              <Badge variant="secondary" className="cursor-help text-[10px]">
                <SourceIcon aria-hidden="true" />
                {sourceLabel(finding.source)}
              </Badge>
            </SimpleTooltip>
            {finding.rule_id == null || finding.rule_id === "" ? null : (
              <Badge variant="outline" className="font-mono text-[10px]">
                {finding.rule_id}
              </Badge>
            )}
          </div>

          {/* Radix owns `aria-expanded` / `aria-controls`; do not re-declare them here. */}
          <CollapsibleTrigger asChild>
            <button
              type="button"
              className="group flex w-full items-start gap-2 rounded text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <ChevronRight
                aria-hidden="true"
                className={cn(
                  "mt-0.5 size-4 shrink-0 text-muted-foreground transition-transform",
                  open && "rotate-90",
                )}
              />
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-medium leading-snug text-foreground">
                  {finding.title}
                </span>
                {open ? null : (
                  <span className="mt-0.5 line-clamp-2 block text-xs leading-relaxed text-muted-foreground">
                    {finding.message}
                  </span>
                )}
              </span>
            </button>
          </CollapsibleTrigger>

          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
            {repositoryId === undefined ? (
              <span className="flex items-center gap-1 font-mono text-muted-foreground">
                <FileCode className="size-3.5" aria-hidden="true" />
                {location}
              </span>
            ) : (
              <Link
                to={codeExplorerPath(repositoryId, {
                  path: finding.file_path,
                  line: finding.line,
                  symbolId: finding.symbol_id,
                })}
                className="flex items-center gap-1 rounded font-mono text-primary transition-colors hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                title={`Open ${location} in the code explorer`}
              >
                <FileCode className="size-3.5 shrink-0" aria-hidden="true" />
                <span className="truncate">{location}</span>
              </Link>
            )}

            {commentHref === null ? null : (
              <a
                href={commentHref}
                target="_blank"
                rel="noreferrer noopener"
                className="flex items-center gap-1 rounded text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <GithubMark className="size-3.5" aria-hidden="true" />
                View on GitHub
                <ExternalLink className="size-3" aria-hidden="true" />
              </a>
            )}
          </div>

          {suppressed ? (
            <p className="flex items-start gap-1.5 text-xs italic text-muted-foreground">
              <CircleSlash className="mt-px size-3.5 shrink-0" aria-hidden="true" />
              {suppressionReason(finding, confidenceThreshold)}
            </p>
          ) : null}
        </div>
      </div>

      {/* Body ----------------------------------------------------------- */}
      <CollapsibleContent>
        <div className="space-y-4 border-t border-border px-3 pb-3 pt-3">
          <p className="text-sm leading-relaxed text-foreground">{finding.message}</p>

          {finding.explanation == null || finding.explanation.trim() === "" ? null : (
            <div className="space-y-1">
              <h4 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                Why
              </h4>
              <Markdown content={finding.explanation} size="sm" />
            </div>
          )}

          {/* Evidence — the trust feature ------------------------------ */}
          <div className="space-y-1.5">
            <h4 className="flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              <Quote className="size-3.5" aria-hidden="true" />
              {`Evidence (${formatNumber(evidence.length)})`}
            </h4>
            {evidence.length === 0 ? (
              <p className="rounded-md border border-dashed border-border bg-muted/30 p-2.5 text-xs text-muted-foreground">
                This finding cited no evidence. The publishing gate drops unsupported claims, so
                treat it as a lead rather than a fact.
              </p>
            ) : (
              <ul className="space-y-1">
                {evidence.map((item, index) => (
                  <li
                    key={`${finding.id}-evidence-${String(index)}`}
                    className="flex gap-2 rounded-md border border-border bg-muted/30 px-2.5 py-1.5 font-mono text-xs leading-relaxed text-muted-foreground"
                  >
                    <span aria-hidden="true" className="select-none text-muted-foreground/60">
                      &bull;
                    </span>
                    <span className="min-w-0 break-words">{item}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          {/* Suggested action ----------------------------------------- */}
          {finding.suggested_action == null || finding.suggested_action.trim() === "" ? null : (
            <div
              className={cn(
                "flex items-start gap-2 rounded-md border p-2.5",
                "border-primary/25 bg-primary/5",
              )}
            >
              <Lightbulb className="mt-px size-4 shrink-0 text-primary" aria-hidden="true" />
              <div className="min-w-0 space-y-0.5">
                <h4 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                  Suggested action
                </h4>
                <p className="text-sm leading-relaxed text-foreground">
                  {finding.suggested_action}
                </p>
              </div>
            </div>
          )}

          {/* Suggested tests ------------------------------------------ */}
          {suggestedTests.length === 0 ? null : (
            <div className="space-y-1.5">
              <h4 className="flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-muted-foreground">
                <ListChecks className="size-3.5" aria-hidden="true" />
                Suggested tests
              </h4>
              <ul className="space-y-1">
                {suggestedTests.map((test, index) => (
                  <li
                    key={`${finding.id}-test-${String(index)}`}
                    className="rounded-md border border-border bg-muted/30 px-2.5 py-1.5 font-mono text-xs leading-relaxed text-foreground"
                  >
                    {test}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <ConfidenceMeter confidence={confidence} threshold={confidenceThreshold} />
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}
FindingCard.displayName = "FindingCard";

/** Severity order, most severe first — re-exported so lists and this card agree. */
export const SEVERITY_ORDER_DESC = [...SEVERITY_LEVELS].reverse();

export default FindingCard;
