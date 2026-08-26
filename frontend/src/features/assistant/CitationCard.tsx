/* eslint-disable react-refresh/only-export-components -- `CitationList` and `citationLabel` ship beside the card because they are the same rule seen from the outside: the list is what enforces "an answer with no sources says so", and the label is the one place `file.py · lines 42–87` is spelled. Splitting them would let the two halves of the grounding contract drift. */
/**
 * The sources under an answer — the feature that makes the assistant worth trusting.
 *
 * Spec section 25: every AI response carries its sources, and the reader can click one and land
 * on that exact line in the code explorer. An LLM answer about a codebase is a claim; a claim
 * with `draft_service.py · lines 42–87` under it, showing the actual lines, is evidence. This
 * component is the difference between the two, which is why it is not collapsible by default
 * and not hidden when the list is empty.
 *
 * ## An answer with no citations says so
 *
 * {@link CitationList} renders an explicit note when `citations` is empty rather than rendering
 * nothing. A silent absence reads as "no sources needed"; the note reads as "this answer was
 * not grounded in retrieved code — treat it as a hunch", which is the correct way to read it.
 * The retrieval pipeline can legitimately come back empty (a never-indexed repository, a
 * question about something the repository does not contain), and the reader has to be able to
 * tell that apart from a confident answer.
 *
 * ## Line numbers are absolute
 *
 * `start_line` / `end_line` are the file's own numbering, and `CodeSnippet` is handed
 * `startLine` so its gutter matches. A snippet cut from lines 42–87 shows 42–87, not 1–46.
 *
 * @example
 * <CitationList citations={message.citations} repositoryId={repositoryId} />
 * <CitationCard citation={citation} repositoryId={repositoryId} index={0} />
 */

import { FileCode2, Quote, SearchX } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { CodeSnippet } from "@/components/common/CodeSnippet";
import { codeExplorerPath } from "@/components/layout/CommandPalette";
import { Badge } from "@/components/ui/badge";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatPercent, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Citation, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Language inference                                                         */
/* -------------------------------------------------------------------------- */

/**
 * `Language` value for a file path, by extension.
 *
 * A `Citation` carries no `language` field — the retrieval layer returns the path and the
 * lines, nothing more — and `CodeSnippet` wants one for its language dot. Local rather than in
 * `lib/constants` because this is the only surface with the problem; every other consumer is
 * handed a real `Language` by the API.
 */
const EXTENSION_LANGUAGES: Readonly<Record<string, string>> = {
  py: "python",
  pyi: "python",
  js: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  jsx: "jsx",
  ts: "typescript",
  mts: "typescript",
  cts: "typescript",
  tsx: "tsx",
  json: "json",
  yml: "yaml",
  yaml: "yaml",
  md: "markdown",
  mdx: "markdown",
  html: "html",
  css: "css",
  scss: "css",
  sh: "shell",
  bash: "shell",
  zsh: "shell",
  sql: "sql",
};

/** Best-effort `Language` for a repository-relative path; `"unknown"` when unrecognised. */
export function languageFromPath(filePath: string): string {
  const base = filePath.split("/").pop() ?? filePath;
  const dot = base.lastIndexOf(".");
  if (dot <= 0) {
    return "unknown";
  }
  return EXTENSION_LANGUAGES[base.slice(dot + 1).toLowerCase()] ?? "unknown";
}

/* -------------------------------------------------------------------------- */
/* Labels                                                                     */
/* -------------------------------------------------------------------------- */

/**
 * `"draft_service.py · lines 42–87"` — the shape the spec asks for.
 *
 * Falls back gracefully: one line becomes `"line 42"`, and a citation with no line range is
 * just the file name, because a whole-file citation is still a citation.
 */
export function citationLabel(citation: Citation): string {
  const name = citation.file_path.split("/").pop() ?? citation.file_path;
  const start = citation.start_line;
  const end = citation.end_line;

  if (typeof start !== "number" || start <= 0) {
    return name;
  }
  if (typeof end !== "number" || end <= start) {
    return `${name} · line ${String(start)}`;
  }
  return `${name} · lines ${String(start)}–${String(end)}`;
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link CitationCard}. */
export interface CitationCardProps {
  /** The source reference to render. */
  citation: Citation;
  /**
   * Owning repository. Without it the card renders as inert text rather than as a link,
   * because the code explorer is repository-scoped.
   */
  repositoryId?: UUID;
  /** Zero-based position in the answer's source list, rendered as `[1]`, `[2]`, … */
  index?: number;
  /** Render the snippet preview. Default `true`. */
  showSnippet?: boolean;
  className?: string;
}

export function CitationCard({
  citation,
  repositoryId,
  index,
  showSnippet = true,
  className,
}: CitationCardProps): React.JSX.Element {
  const label = citationLabel(citation);
  const startLine =
    typeof citation.start_line === "number" && citation.start_line > 0 ? citation.start_line : 1;
  const snippet = citation.snippet ?? "";
  const hasSnippet = showSnippet && snippet.trim() !== "";
  const href =
    repositoryId === undefined
      ? undefined
      : codeExplorerPath(repositoryId, {
          path: citation.file_path,
          line: citation.start_line,
        });
  const openLabel = `Open ${label} in the code explorer`;

  return (
    <div
      className={cn(
        "overflow-hidden rounded-md border border-border bg-card/60 transition-colors hover:border-border/80",
        className,
      )}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 px-2.5 py-1.5">
        {index === undefined ? null : (
          <span
            aria-hidden="true"
            className="shrink-0 rounded bg-muted px-1 font-mono text-[10px] leading-4 text-muted-foreground"
          >
            {index + 1}
          </span>
        )}

        <FileCode2 aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />

        {href === undefined ? (
          <span
            title={citation.file_path}
            className="min-w-0 truncate font-mono text-xs text-foreground"
          >
            {label}
          </span>
        ) : (
          <Link
            to={href}
            title={openLabel}
            className="min-w-0 truncate rounded font-mono text-xs text-primary transition-colors hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {label}
          </Link>
        )}

        {citation.symbol == null || citation.symbol === "" ? null : (
          <SimpleTooltip label={citation.symbol}>
            <Badge variant="outline" className="max-w-[14rem] cursor-help font-mono text-[10px]">
              <span className="truncate">{truncateMiddle(citation.symbol, 36)}</span>
            </Badge>
          </SimpleTooltip>
        )}

        {typeof citation.score === "number" && citation.score > 0 ? (
          <SimpleTooltip label="Retrieval relevance for this source">
            <span className="ml-auto shrink-0 cursor-help font-mono text-[10px] tabular-nums text-muted-foreground">
              {formatPercent(citation.score, 0)}
            </span>
          </SimpleTooltip>
        ) : null}
      </div>

      {hasSnippet ? (
        <CodeSnippet
          code={snippet}
          language={languageFromPath(citation.file_path)}
          fileName={citation.file_path}
          startLine={startLine}
          maxHeight={220}
          maxLines={60}
          openHref={href}
          openLabel={openLabel}
          className="rounded-none border-0 border-t"
        />
      ) : (
        <p className="border-t border-border px-2.5 py-1.5 text-xs text-muted-foreground">
          {`No preview was returned for ${citation.file_path}.`}
        </p>
      )}
    </div>
  );
}
CitationCard.displayName = "CitationCard";

/* -------------------------------------------------------------------------- */
/* List                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link CitationList}. */
export interface CitationListProps {
  /** The answer's sources. `undefined`, `null` and `[]` all render the "no sources" note. */
  citations?: Citation[] | null;
  /** Owning repository, forwarded to every card so each one links into the explorer. */
  repositoryId?: UUID;
  /** Heading text. Default `"Sources"`. */
  title?: string;
  /** Render the snippet previews. Default `true`. */
  showSnippets?: boolean;
  className?: string;
}

/**
 * An answer's sources, headed and counted — or an explicit note that it had none.
 *
 * The empty branch is the point of this component existing separately from
 * {@link CitationCard}: it is the one place that guarantees an ungrounded answer cannot look
 * like a grounded one.
 */
export function CitationList({
  citations,
  repositoryId,
  title = "Sources",
  showSnippets = true,
  className,
}: CitationListProps): React.JSX.Element {
  const sources = citations ?? [];

  if (sources.length === 0) {
    return (
      <div
        className={cn(
          "flex items-start gap-2 rounded-md border border-dashed border-border bg-muted/30 px-2.5 py-2",
          className,
        )}
      >
        <SearchX aria-hidden="true" className="mt-px size-3.5 shrink-0 text-muted-foreground" />
        <p className="text-xs leading-relaxed text-muted-foreground">
          <span className="font-medium text-foreground">No sources cited.</span>{" "}
          Retrieval returned nothing for this question, so the answer above is not grounded in
          this repository&apos;s code — read it as a suggestion, not as a fact about the codebase.
        </p>
      </div>
    );
  }

  return (
    <section className={cn("space-y-1.5", className)} aria-label={title}>
      <h4 className="flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-muted-foreground">
        <Quote aria-hidden="true" className="size-3.5" />
        {`${title} (${String(sources.length)})`}
      </h4>
      <ul className="space-y-1.5">
        {sources.map((citation, index) => (
          <li key={`${citation.file_path}:${String(citation.start_line ?? 0)}:${String(index)}`}>
            <CitationCard
              citation={citation}
              repositoryId={repositoryId}
              index={index}
              showSnippet={showSnippets}
            />
          </li>
        ))}
      </ul>
    </section>
  );
}
CitationList.displayName = "CitationList";

export default CitationCard;
