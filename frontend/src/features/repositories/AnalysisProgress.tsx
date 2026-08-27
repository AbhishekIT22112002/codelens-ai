/**
 * The live pipeline: one job, eleven stages, told honestly.
 *
 * `POST …/analyze` answers 202 and hands back a job id — everything after that happens in a
 * worker that this browser cannot see. Without a surface like this one, an index of a large
 * repository is indistinguishable from a page that did nothing, so the fix is not a spinner
 * but a *named* stage: "Graph building — resolving imports and calls into the dependency
 * graph" is a wait a developer will tolerate, because it is a wait they can reason about.
 *
 * ## What it is driven by
 *
 * {@link useJobPolling} does all the transport work: it streams `GET /jobs/{id}/events`,
 * falls back to polling when a proxy eats the stream, invalidates the repository tree when
 * the job lands, and reports which transport is live. This component only renders what that
 * hook resolved, which is why it has no fetching of its own.
 *
 * ## Design decisions worth keeping
 *
 * - **The full ladder is always visible.** `JOB_STAGES` is rendered whole, including stages
 *   not reached yet, so the remaining work is legible rather than a surprise. Hiding
 *   finished steps would make the panel jump on every transition.
 * - **A failure marks the stage it failed in**, not the top of the list. `JobStatus` for a
 *   failed job carries no position, so the last stage seen running is remembered and the
 *   cross lands there.
 * - **Elapsed time keeps ticking**, from `started_at` (or `queued_at` while the job waits
 *   for a worker), and freezes on `duration_ms` once the job is terminal. A stopped clock on
 *   a running job is the single most common way this kind of panel lies.
 * - **A degraded stream is a footnote, not an error.** Polling produces the same numbers a
 *   few seconds later; saying so quietly is honest, and an error state would be false.
 */

import { AlertTriangle, Ban, Check, CircleDot, Radio, RefreshCw, RotateCcw, X } from "lucide-react";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { Separator } from "@/components/ui/separator";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { useCancelJob, useJobPolling, useRetryJob } from "@/hooks/useJobPolling";
import { JOB_STAGES, JOB_STATUS_LABELS, JOB_TYPE_LABELS, POLL_INTERVAL_MS } from "@/lib/constants";
import { formatDuration, formatNumber, formatSha } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { JobStatus, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Elapsed time                                                               */
/* -------------------------------------------------------------------------- */

/**
 * Milliseconds since the job started, ticking every second until it is terminal.
 *
 * Once terminal the server's own `duration_ms` wins: it measures the worker's wall clock,
 * which is the number worth quoting, and it does not drift with the browser's.
 */
function useElapsedMs(
  startedAt: string | null | undefined,
  isTerminal: boolean,
  durationMs: number | null | undefined,
): number | null {
  const [now, setNow] = React.useState<number>(() => Date.now());

  React.useEffect(() => {
    if (isTerminal) {
      return;
    }
    const timer = setInterval(() => {
      setNow(Date.now());
    }, 1000);
    return () => {
      clearInterval(timer);
    };
  }, [isTerminal]);

  if (isTerminal && typeof durationMs === "number" && Number.isFinite(durationMs)) {
    return durationMs;
  }
  if (startedAt === null || startedAt === undefined) {
    return null;
  }
  const start = new Date(startedAt).getTime();
  if (!Number.isFinite(start)) {
    return null;
  }
  return Math.max(0, now - start);
}

/* -------------------------------------------------------------------------- */
/* Stepper                                                                    */
/* -------------------------------------------------------------------------- */

type StepState = "done" | "active" | "pending" | "failed";

const STEP_NODE: Record<StepState, string> = {
  done: "border-risk-low/40 bg-risk-low/15 text-risk-low",
  active: "border-primary bg-primary/15 text-primary animate-pulse-ring",
  pending: "border-border bg-card text-muted-foreground/50",
  failed: "border-destructive/50 bg-destructive/15 text-destructive",
};

const STEP_LABEL: Record<StepState, string> = {
  done: "text-muted-foreground",
  active: "text-foreground font-medium",
  pending: "text-muted-foreground/60",
  failed: "text-destructive font-medium",
};

function StepIcon({ state }: { state: StepState }): React.JSX.Element {
  switch (state) {
    case "done":
      return <Check className="size-3" aria-hidden="true" />;
    case "failed":
      return <X className="size-3" aria-hidden="true" />;
    case "active":
      return <CircleDot className="size-3" aria-hidden="true" />;
    case "pending":
      return <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />;
  }
}

interface StepProps {
  label: string;
  description: string;
  state: StepState;
  /** Worker-supplied sub-step, shown only on the stage it belongs to. */
  detail?: string | null;
  /** Draw the connector down to the next step. */
  connected: boolean;
}

function Step({ label, description, state, detail, connected }: StepProps): React.JSX.Element {
  return (
    <li className="relative flex gap-2.5 pb-2 last:pb-0">
      {connected ? (
        <span
          aria-hidden="true"
          className={cn(
            "absolute left-[10px] top-[22px] w-px",
            "h-[calc(100%-22px)]",
            state === "done" ? "bg-risk-low/30" : "bg-border",
          )}
        />
      ) : null}

      <span
        aria-hidden="true"
        className={cn(
          "z-10 mt-0.5 flex size-[21px] shrink-0 items-center justify-center rounded-full border",
          STEP_NODE[state],
        )}
      >
        <StepIcon state={state} />
      </span>

      <div className="min-w-0 flex-1 pt-0.5">
        <p className={cn("truncate text-xs leading-tight", STEP_LABEL[state])}>{label}</p>
        {state === "active" || state === "failed" ? (
          <p className="mt-0.5 text-[11px] leading-snug text-muted-foreground">
            {detail === null || detail === undefined ? description : detail}
          </p>
        ) : null}
      </div>
    </li>
  );
}

/* -------------------------------------------------------------------------- */
/* Status chip                                                                */
/* -------------------------------------------------------------------------- */

function StatusChip({ status }: { status: JobStatus | undefined }): React.JSX.Element {
  if (status === undefined) {
    return (
      <Badge variant="outline" className="text-muted-foreground">
        Starting
      </Badge>
    );
  }
  if (status === "completed") {
    return (
      <Badge variant="success" className="gap-1">
        <Check className="size-3" aria-hidden="true" />
        {JOB_STATUS_LABELS[status]}
      </Badge>
    );
  }
  if (status === "failed" || status === "dead_letter") {
    return (
      <Badge variant="destructive" className="gap-1">
        <AlertTriangle className="size-3" aria-hidden="true" />
        {JOB_STATUS_LABELS[status]}
      </Badge>
    );
  }
  if (status === "cancelled") {
    return (
      <Badge variant="secondary" className="gap-1">
        <Ban className="size-3" aria-hidden="true" />
        {JOB_STATUS_LABELS[status]}
      </Badge>
    );
  }
  return (
    <Badge variant="info" className="gap-1">
      <span aria-hidden="true" className="size-1.5 animate-pulse rounded-full bg-current" />
      {JOB_STATUS_LABELS[status]}
    </Badge>
  );
}

/* -------------------------------------------------------------------------- */
/* Panel                                                                      */
/* -------------------------------------------------------------------------- */

export interface AnalysisProgressProps {
  /** The job to follow. `undefined` renders nothing, so a caller can mount unconditionally. */
  jobId: UUID | undefined;
  /** Owning repository, when known — lets the hook invalidate the right keys. */
  repositoryId?: UUID;
  /** Owning pull request, when known. */
  pullRequestId?: UUID;
  /** Panel heading. Defaults to the job type's label. */
  title?: string;
  /** Runs once when the job reaches a terminal status. */
  onTerminal?: (status: JobStatus) => void;
  /** Offer a dismiss control. Omit and the panel stays until the caller unmounts it. */
  onDismiss?: () => void;
  className?: string;
}

export function AnalysisProgress({
  jobId,
  repositoryId,
  pullRequestId,
  title,
  onTerminal,
  onDismiss,
  className,
}: AnalysisProgressProps): React.JSX.Element | null {
  const {
    job,
    stage,
    progress,
    status,
    isTerminal,
    error,
    transport,
    streamError,
    hasTimedOut,
    refetch,
  } = useJobPolling(jobId, { repositoryId, pullRequestId, onTerminal });

  const retry = useRetryJob();
  const cancel = useCancelJob();

  // A failed job's status carries no position in the ladder, so the last stage seen running
  // is remembered and the cross lands on the step that actually broke.
  const lastActiveIndexRef = React.useRef<number>(0);
  const stageIndex = stage?.index ?? -1;
  if (stageIndex >= 0) {
    lastActiveIndexRef.current = stageIndex;
  }

  const elapsedMs = useElapsedMs(job?.started_at ?? job?.queued_at, isTerminal, job?.duration_ms);

  if (jobId === undefined) {
    return null;
  }

  const failed = status === "failed" || status === "dead_letter";
  const cancelled = status === "cancelled";
  const completed = status === "completed";
  // Terminal means "will never move again on its own" -- the same set the server
  // treats as terminal. Stop is only meaningful before that.
  const terminal = failed || cancelled || completed;
  const failedIndex = lastActiveIndexRef.current;
  const currentIndex = completed ? JOB_STAGES.length - 1 : stageIndex;

  const stateFor = (index: number): StepState => {
    if (failed || cancelled) {
      if (index === failedIndex) {
        return failed ? "failed" : "pending";
      }
      return index < failedIndex ? "done" : "pending";
    }
    if (index < currentIndex) {
      return "done";
    }
    if (index === currentIndex) {
      return completed ? "done" : "active";
    }
    return "pending";
  };

  const heading = title ?? (job === undefined ? "Analysis" : JOB_TYPE_LABELS[job.job_type]);

  const attempt = job?.attempt ?? 1;
  const maxAttempts = job?.max_attempts ?? 1;

  /**
   * The line to the left of the percentage.
   *
   * For a terminal job this deliberately does *not* repeat the status chip two inches to its
   * left — it names the stage the job stopped in, which is the part the chip cannot say.
   */
  const barLabel = failed
    ? `Failed during ${JOB_STAGES[failedIndex]?.label ?? "startup"}`
    : cancelled
      ? `Cancelled during ${JOB_STAGES[failedIndex]?.label ?? "startup"}`
      : completed
        ? "Every stage finished"
        : (stage?.label ?? "Waiting for the worker");

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="flex-row items-start justify-between gap-3 space-y-0 pb-3">
        <div className="min-w-0 space-y-1">
          <CardTitle className="flex items-center gap-2 text-sm">
            {heading}
            <StatusChip status={status} />
          </CardTitle>
          <p className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
            {job === undefined ? null : (
              <SimpleTooltip label={job.commit_sha} side="top">
                <span className="font-mono">{formatSha(job.commit_sha)}</span>
              </SimpleTooltip>
            )}
            {elapsedMs === null ? null : (
              <>
                <span aria-hidden="true">&middot;</span>
                <span className="tabular-nums">
                  {isTerminal ? "took " : "running "}
                  {formatDuration(elapsedMs)}
                </span>
              </>
            )}
            {attempt > 1 ? (
              <>
                <span aria-hidden="true">&middot;</span>
                <span>
                  attempt {formatNumber(attempt)} of {formatNumber(maxAttempts)}
                </span>
              </>
            ) : null}
          </p>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          {/*
            Stop is offered for as long as the job is not terminal. Until this existed
            the only way out was the poll giving up after fifteen minutes and telling
            the user the job "may still be running" -- which it was, so a refresh
            re-attached and looked like a restart.
          */}
          {terminal ? null : (
            <Button
              size="sm"
              variant="outline"
              loading={cancel.isPending}
              onClick={() => {
                cancel.mutate({ jobId, repositoryId });
              }}
            >
              <Ban className="size-3.5" aria-hidden="true" />
              Stop
            </Button>
          )}
          {failed || cancelled ? (
            <Button
              size="sm"
              variant="outline"
              loading={retry.isPending}
              onClick={() => {
                retry.mutate({ jobId, repositoryId });
              }}
            >
              <RotateCcw className="size-3.5" aria-hidden="true" />
              Retry
            </Button>
          ) : null}
          {onDismiss === undefined ? null : (
            <Button
              size="icon"
              variant="ghost"
              className="size-7"
              aria-label="Dismiss the analysis panel"
              onClick={onDismiss}
            >
              <X className="size-3.5" aria-hidden="true" />
            </Button>
          )}
        </div>
      </CardHeader>

      <CardContent className="space-y-4">
        {/* Percentage ---------------------------------------------------- */}
        <div className="space-y-1.5">
          <div className="flex items-baseline justify-between gap-2 text-xs">
            <span className={cn("font-medium", failed ? "text-destructive" : "text-foreground")}>
              {barLabel}
            </span>
            <span className="font-mono tabular-nums text-muted-foreground">
              {formatNumber(progress)}%
              {currentIndex >= 0 && !failed && !cancelled ? (
                <span className="ml-2 text-muted-foreground/70">
                  step {formatNumber(currentIndex + 1)} of {formatNumber(JOB_STAGES.length)}
                </span>
              ) : null}
            </span>
          </div>
          <Progress
            value={status === "queued" && progress === 0 ? null : progress}
            aria-label={`${heading} progress`}
            indicatorClassName={
              failed
                ? "bg-destructive"
                : completed
                  ? "bg-risk-low"
                  : cancelled
                    ? "bg-muted-foreground"
                    : undefined
            }
          />
        </div>

        {/* Trouble ------------------------------------------------------- */}
        {error !== null && failed ? (
          <p
            role="alert"
            className="rounded-md border border-destructive/25 bg-destructive/5 px-2.5 py-2 text-xs leading-relaxed text-destructive"
          >
            {error.message}
          </p>
        ) : null}

        {cancelled ? (
          <p className="rounded-md border border-border bg-muted/40 px-2.5 py-2 text-xs text-muted-foreground">
            This job was cancelled. Retrying re-queues it under the same id.
          </p>
        ) : null}

        {hasTimedOut ? (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-risk-medium/30 bg-risk-medium/5 px-2.5 py-2 text-xs text-risk-medium">
            <span>Stopped watching after 15 minutes. The job may still be running.</span>
            <Button size="sm" variant="ghost" onClick={refetch}>
              <RefreshCw className="size-3.5" aria-hidden="true" />
              Check again
            </Button>
          </div>
        ) : null}

        <Separator />

        {/* Ladder -------------------------------------------------------- */}
        <ol className="min-w-0" aria-label="Analysis pipeline">
          {JOB_STAGES.map((descriptor, index) => (
            <Step
              key={descriptor.status}
              label={descriptor.label}
              description={descriptor.description}
              state={stateFor(index)}
              detail={index === currentIndex ? stage?.detail : null}
              connected={index < JOB_STAGES.length - 1}
            />
          ))}
        </ol>

        {/* Transport footnote ------------------------------------------- */}
        {!isTerminal ? (
          <p className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
            <Radio
              className={cn(
                "size-3",
                transport === "stream" ? "text-risk-low" : "text-muted-foreground",
              )}
              aria-hidden="true"
            />
            {transport === "stream"
              ? "Live updates over the progress stream."
              : streamError === null
                ? `Checking every ${formatNumber(POLL_INTERVAL_MS / 1000)}s.`
                : `Live updates unavailable; checking every ${formatNumber(POLL_INTERVAL_MS / 1000)}s instead.`}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

export default AnalysisProgress;
