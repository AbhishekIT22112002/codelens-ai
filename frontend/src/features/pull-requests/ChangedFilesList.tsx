/**
 * The files this pull request touches, and the symbols inside them the diff moved.
 *
 * ## Symbols, not lines
 *
 * A file list that only carried line counts would be a worse version of the GitHub "Files
 * changed" tab. What this one adds is `changed_symbols`: the qualified names the analyzer
 * matched to the diff's hunks, each a chip that opens the code explorer at that file. That is
 * the bridge from "eight files changed" to "these are the functions whose callers you should
 * check".
 *
 * ## Honest about what the server can tell us
 *
 * `ChangedFileRead` is reconstructed from what the analysis persisted, and the API is explicit
 * about the two consequences (see `_changed_files` in `app/api/v1/pull_requests.py`):
 * per-file **deletions are not stored** — only the diff total is — and `change_type` comes
 * back as `modified` for every path because the source signal cannot distinguish added from
 * renamed. So the bar shows additions alone and is labelled as such, rather than drawing a
 * two-sided bar whose left half is always zero. `is_test` *is* real: it comes from the
 * indexer's `files` rows, not from a path guess.
 */

import { FileCode2, FilePlus2, FileMinus2, FileDiff, FlaskConical, type LucideIcon } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { codeExplorerPath } from "@/components/layout/CommandPalette";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { CHANGE_TYPE_LABELS, type ChangeTypeValue } from "@/lib/constants";
import { directoryName, fileName, formatNumber, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { ChangedFile, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Change-type presentation                                                   */
/* -------------------------------------------------------------------------- */

interface ChangeStyle {
  readonly icon: LucideIcon;
  readonly badge: string;
}

const CHANGE_STYLES: Record<ChangeTypeValue, ChangeStyle> = {
  added: { icon: FilePlus2, badge: "border-added/30 bg-added/10 text-added" },
  modified: { icon: FileDiff, badge: "border-border bg-muted text-muted-foreground" },
  deleted: { icon: FileMinus2, badge: "border-removed/30 bg-removed/10 text-removed" },
  renamed: { icon: FileCode2, badge: "border-chart-5/30 bg-chart-5/10 text-chart-5" },
};

function changeStyle(changeType: string): ChangeStyle {
  return CHANGE_STYLES[changeType as ChangeTypeValue] ?? CHANGE_STYLES.modified;
}

function changeLabel(changeType: string): string {
  return CHANGE_TYPE_LABELS[changeType as ChangeTypeValue] ?? changeType;
}

/* -------------------------------------------------------------------------- */
/* Rows                                                                       */
/* -------------------------------------------------------------------------- */

/** Chips per file, capped so one generated module cannot push the diff off the screen. */
const MAX_SYMBOL_CHIPS = 12;

interface FileRowProps {
  file: ChangedFile;
  repositoryId: UUID;
  /** Largest `additions` in the list, so every bar shares one scale. */
  maxAdditions: number;
}

function FileRow({ file, repositoryId, maxAdditions }: FileRowProps): React.JSX.Element {
  const style = changeStyle(file.change_type);
  const ChangeIcon = style.icon;
  const additions = file.additions ?? 0;
  const deletions = file.deletions ?? 0;
  const symbols = file.changed_symbols ?? [];
  const visibleSymbols = symbols.slice(0, MAX_SYMBOL_CHIPS);
  const hiddenSymbols = symbols.length - visibleSymbols.length;
  const barPercent = maxAdditions > 0 ? Math.round((additions / maxAdditions) * 100) : 0;
  const directory = directoryName(file.path);

  return (
    <li className="space-y-2 px-3 py-2.5">
      {/* Path row ------------------------------------------------------- */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <SimpleTooltip label={`${changeLabel(file.change_type)} · ${file.path}`}>
          <span className={cn("flex size-5 shrink-0 items-center justify-center rounded", style.badge)}>
            <ChangeIcon className="size-3" aria-hidden="true" />
          </span>
        </SimpleTooltip>

        <Link
          to={codeExplorerPath(repositoryId, { path: file.path })}
          className="flex min-w-0 items-baseline gap-1 rounded font-mono text-xs hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          title={file.path}
        >
          {directory === "" ? null : (
            <span className="truncate text-muted-foreground">{`${truncateMiddle(directory, 40)}/`}</span>
          )}
          <span className="truncate font-medium text-foreground">{fileName(file.path)}</span>
        </Link>

        {file.is_test === true ? (
          <Badge variant="outline" className="border-chart-2/30 bg-chart-2/10 text-chart-2">
            <FlaskConical aria-hidden="true" />
            Test
          </Badge>
        ) : null}

        {file.change_type === "renamed" && file.old_path != null ? (
          <span className="truncate font-mono text-[11px] text-muted-foreground">
            {`from ${truncateMiddle(file.old_path, 36)}`}
          </span>
        ) : null}

        <span className="ml-auto flex shrink-0 items-center gap-2">
          <span className="whitespace-nowrap font-mono text-xs tabular-nums">
            {additions === 0 && deletions === 0 ? (
              <span className="text-muted-foreground">&mdash;</span>
            ) : (
              <>
                <span className="text-added">{`+${formatNumber(additions)}`}</span>
                {deletions === 0 ? null : (
                  <span className="text-removed">{` -${formatNumber(deletions)}`}</span>
                )}
              </>
            )}
          </span>
          {/* Additions bar, on a scale shared by every row in the list. */}
          <span
            aria-hidden="true"
            className="h-1.5 w-16 overflow-hidden rounded-full bg-muted"
          >
            <span
              className="block h-full rounded-full bg-added"
              style={{ width: `${String(barPercent)}%` }}
            />
          </span>
        </span>
      </div>

      {/* Symbol chips --------------------------------------------------- */}
      {symbols.length === 0 ? null : (
        <ul className="flex flex-wrap gap-1 pl-8">
          {visibleSymbols.map((symbol) => (
            <li key={`${file.path}-${symbol}`}>
              <Link
                to={codeExplorerPath(repositoryId, { path: file.path })}
                className="inline-flex max-w-[22rem] items-center rounded border border-border bg-muted/50 px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                title={symbol}
              >
                <span className="truncate">{truncateMiddle(symbol, 44)}</span>
              </Link>
            </li>
          ))}
          {hiddenSymbols > 0 ? (
            <li className="px-1 py-0.5 text-[11px] text-muted-foreground">
              {`+${formatNumber(hiddenSymbols)} more`}
            </li>
          ) : null}
        </ul>
      )}
    </li>
  );
}

/* -------------------------------------------------------------------------- */
/* List                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link ChangedFilesList}. */
export interface ChangedFilesListProps {
  /** The touched files, from `PullRequestDetail.changed_files`. */
  files: readonly ChangedFile[];
  /** Owning repository, for the code-explorer links. */
  repositoryId: UUID;
  /** Render skeletons instead of content. */
  isLoading?: boolean;
  /** A request failure. */
  error?: unknown;
  /** Retry handler for the error state. */
  onRetry?: () => void;
  /**
   * The pull request's own `additions` / `deletions` totals. Preferred for the header, because
   * per-file deletions are not persisted and summing the rows would under-report them.
   */
  totalAdditions?: number;
  totalDeletions?: number;
  className?: string;
}

export function ChangedFilesList({
  files,
  repositoryId,
  isLoading = false,
  error,
  onRetry,
  totalAdditions,
  totalDeletions,
  className,
}: ChangedFilesListProps): React.JSX.Element {
  const { sorted, maxAdditions, testCount, symbolCount } = React.useMemo(() => {
    /* Biggest change first: the file with the most added lines is where review attention
       should start, and a path-alphabetical list buries it. Ties fall back to the path so the
       order is stable across renders. */
    const ordered = [...files].sort((a, b) => {
      const byAdditions = (b.additions ?? 0) - (a.additions ?? 0);
      return byAdditions !== 0 ? byAdditions : a.path.localeCompare(b.path);
    });
    return {
      sorted: ordered,
      maxAdditions: ordered.reduce((max, file) => Math.max(max, file.additions ?? 0), 0),
      testCount: ordered.filter((file) => file.is_test === true).length,
      symbolCount: ordered.reduce((sum, file) => sum + (file.changed_symbols ?? []).length, 0),
    };
  }, [files]);

  const additions = totalAdditions ?? sorted.reduce((sum, file) => sum + (file.additions ?? 0), 0);
  const deletions = totalDeletions ?? sorted.reduce((sum, file) => sum + (file.deletions ?? 0), 0);

  return (
    <Card className={className}>
      <CardHeader className="flex-row items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <CardTitle>Changed files</CardTitle>
          <CardDescription>
            {isLoading
              ? "Loading the diff…"
              : sorted.length === 0
                ? "No files recorded for this analysis."
                : `${formatNumber(sorted.length)} ${sorted.length === 1 ? "file" : "files"}, ${formatNumber(symbolCount)} changed ${symbolCount === 1 ? "symbol" : "symbols"}${testCount === 0 ? "" : `, ${formatNumber(testCount)} test ${testCount === 1 ? "file" : "files"}`}.`}
          </CardDescription>
        </div>
        {isLoading || sorted.length === 0 ? null : (
          <span className="shrink-0 whitespace-nowrap font-mono text-xs tabular-nums">
            <span className="text-added">{`+${formatNumber(additions)}`}</span>
            <span className="text-muted-foreground"> / </span>
            <span className="text-removed">{`-${formatNumber(deletions)}`}</span>
          </span>
        )}
      </CardHeader>

      <CardContent className="p-0 pb-0">
        {error !== undefined && error !== null ? (
          <div className="p-4 pt-0">
            <ErrorState
              error={error}
              onRetry={onRetry}
              size="sm"
              description="The changed files could not be loaded."
            />
          </div>
        ) : isLoading ? (
          <ul aria-busy="true" className="divide-y divide-border border-t border-border">
            {[0, 1, 2, 3].map((index) => (
              <li key={index} className="space-y-2 px-3 py-2.5">
                <div className="flex items-center gap-3">
                  <Skeleton className="size-5 shrink-0 rounded" />
                  <Skeleton className="h-3.5 w-64" />
                  <Skeleton className="ml-auto h-3.5 w-20" />
                </div>
                <Skeleton className="ml-8 h-4 w-40" />
              </li>
            ))}
          </ul>
        ) : sorted.length === 0 ? (
          <div className="p-4 pt-0">
            <EmptyState
              icon={FileDiff}
              size="sm"
              title="No file-level detail"
              description="The diff for this head commit has not been analysed, so no per-file breakdown was persisted."
            />
          </div>
        ) : (
          <ul className="divide-y divide-border border-t border-border">
            {sorted.map((file) => (
              <FileRow
                key={file.path}
                file={file}
                repositoryId={repositoryId}
                maxAdditions={maxAdditions}
              />
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
ChangedFilesList.displayName = "ChangedFilesList";

export default ChangedFilesList;
