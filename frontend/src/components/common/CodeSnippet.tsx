import * as React from "react";
import { ExternalLink } from "lucide-react";

import { CopyButton } from "@/components/common/CopyButton";
import { LanguageDot } from "@/components/common/LanguageDot";
import { buttonVariants } from "@/components/ui/button";
import { truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";

/**
 * A cheap, read-only code block with line numbers and highlighted lines.
 *
 * ## Deliberately not Monaco
 *
 * This renders *inline*, many times per page — once per finding, once per citation, once per
 * fenced block in an assistant answer. Monaco is a whole editor: a worker, a model, a layout
 * pass. Twenty of them in a findings list would make the page crawl. So this is a `<pre>` of
 * plain rows, with no tokenizer and no syntax colouring; the full editor belongs in the code
 * explorer, where there is exactly one of it.
 *
 * ## Line numbers are absolute
 *
 * `startLine` is the real line number of the first line of `code`, and `highlightLines` uses
 * that same numbering — so a snippet cut from lines 118–126 of a file takes
 * `startLine={118} highlightLines={[121]}`, exactly as the API reports them on a
 * `Finding` (`line`, `end_line`) or a `Citation` (`start_line`, `end_line`).
 *
 * @example
 * <CodeSnippet
 *   code={citation.snippet ?? ""}
 *   language={file.language}
 *   fileName={citation.file_path}
 *   startLine={citation.start_line ?? 1}
 *   highlightLines={finding.line === null ? undefined : [finding.line]}
 *   onOpen={() => navigateToExplorer(citation.file_path, citation.start_line)}
 * />
 */
export interface CodeSnippetProps extends Omit<React.HTMLAttributes<HTMLDivElement>, "children"> {
  /** The source text. Trailing newlines are trimmed so no blank final row is drawn. */
  code: string | null | undefined;
  /** `Language` value from the API; drives the dot and the label in the header. */
  language?: string | null;
  /** Real line number of the first line. Default `1`. */
  startLine?: number;
  /** Absolute line numbers to emphasise, in the same numbering as `startLine`. */
  highlightLines?: readonly number[];
  /** Repository-relative path, shown in the header. */
  fileName?: string;
  /** Render the gutter. Default `true`. */
  showLineNumbers?: boolean;
  /** Soft-wrap long lines instead of scrolling sideways. Default `false`. */
  wrap?: boolean;
  /** Height in px after which the block scrolls. `0` disables. Default `320`. */
  maxHeight?: number;
  /** Stop after this many lines and say how many were dropped. Default `500`. */
  maxLines?: number;
  /** Render an "open in explorer" link to this route. Takes precedence over `onOpen`. */
  openHref?: string;
  /** Render an "open in explorer" button calling this. */
  onOpen?: () => void;
  /** Text for that control. Default `"Open in explorer"`. */
  openLabel?: string;
  /** Hide the copy button. Default `false`. */
  hideCopy?: boolean;
  /** Force the header on or off. Defaults to "on when there is something to put in it". */
  showHeader?: boolean;
}

/** Split into lines without inventing a trailing empty one. */
function toLines(code: string): string[] {
  const normalised = code.replace(/\r\n|\r/g, "\n").replace(/\n+$/, "");
  return normalised === "" ? [] : normalised.split("\n");
}

export const CodeSnippet = React.forwardRef<HTMLDivElement, CodeSnippetProps>(
  (
    {
      code,
      language,
      startLine = 1,
      highlightLines,
      fileName,
      showLineNumbers = true,
      wrap = false,
      maxHeight = 320,
      maxLines = 500,
      openHref,
      onOpen,
      openLabel = "Open in explorer",
      hideCopy = false,
      showHeader,
      className,
      ...props
    },
    ref,
  ) => {
    const source = typeof code === "string" ? code : "";
    const allLines = React.useMemo(() => toLines(source), [source]);
    const limit = Math.max(1, Math.floor(maxLines));
    const lines = allLines.length > limit ? allLines.slice(0, limit) : allLines;
    const droppedLines = allLines.length - lines.length;

    const highlighted = React.useMemo(
      () => new Set(highlightLines ?? []),
      [highlightLines],
    );

    const firstLine = Number.isFinite(startLine) ? Math.max(1, Math.floor(startLine)) : 1;
    const lastLine = firstLine + Math.max(0, lines.length - 1);
    // Enough room for the widest number, so the code column does not shift down the block.
    const gutterChars = String(lastLine).length;

    const hasOpen = openHref !== undefined || onOpen !== undefined;
    const headerVisible =
      showHeader ??
      (fileName !== undefined ||
        (typeof language === "string" && language !== "") ||
        !hideCopy ||
        hasOpen);

    if (lines.length === 0) {
      return (
        <div
          ref={ref}
          className={cn(
            "rounded-md border border-dashed border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground",
            className,
          )}
          {...props}
        >
          No source available.
        </div>
      );
    }

    return (
      <div
        ref={ref}
        className={cn("overflow-hidden rounded-md border border-border bg-card", className)}
        {...props}
      >
        {headerVisible ? (
          <div className="flex items-center gap-2 border-b border-border bg-muted/40 px-2 py-1">
            {typeof language === "string" && language !== "" ? (
              <LanguageDot language={language} />
            ) : null}

            {fileName !== undefined ? (
              <span
                title={fileName}
                className="min-w-0 truncate font-mono text-[11px] text-muted-foreground"
              >
                {truncateMiddle(fileName, 64)}
              </span>
            ) : null}

            <span className="ml-auto shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground/70">
              {lines.length === 1
                ? `L${String(firstLine)}`
                : `L${String(firstLine)}–L${String(lastLine)}`}
            </span>

            {hasOpen ? (
              openHref !== undefined ? (
                <a
                  href={openHref}
                  aria-label={openLabel}
                  title={openLabel}
                  className={cn(buttonVariants({ variant: "ghost", size: "icon" }), "size-7")}
                >
                  <ExternalLink aria-hidden="true" />
                </a>
              ) : (
                <button
                  type="button"
                  onClick={onOpen}
                  aria-label={openLabel}
                  title={openLabel}
                  className={cn(buttonVariants({ variant: "ghost", size: "icon" }), "size-7")}
                >
                  <ExternalLink aria-hidden="true" />
                </button>
              )
            ) : null}

            {hideCopy ? null : <CopyButton value={source} label="Copy code" />}
          </div>
        ) : null}

        <div
          className={cn(wrap ? "overflow-y-auto" : "overflow-auto")}
          style={maxHeight > 0 ? { maxHeight } : undefined}
        >
          <pre className={cn("py-1 font-mono text-xs leading-[1.65]", wrap ? "w-full" : "min-w-max")}>
            <code>
              {lines.map((line, index) => {
                const lineNumber = firstLine + index;
                const isHighlighted = highlighted.has(lineNumber);
                return (
                  <span
                    key={lineNumber}
                    // A 2px rail on the row itself, so the marker survives horizontal scroll.
                    className={cn(
                      "flex border-l-2",
                      isHighlighted
                        ? "border-primary bg-primary/10"
                        : "border-transparent",
                    )}
                  >
                    {showLineNumbers ? (
                      <span
                        aria-hidden="true"
                        // Sticky so the numbers stay put while the code scrolls sideways.
                        className={cn(
                          "sticky left-0 shrink-0 select-none border-r border-border/70 px-2 text-right tabular-nums",
                          isHighlighted
                            ? "bg-primary/10 text-foreground"
                            : "bg-card text-muted-foreground/60",
                        )}
                        style={{ minWidth: `${String(gutterChars + 2)}ch` }}
                      >
                        {lineNumber}
                      </span>
                    ) : null}
                    <span
                      className={cn(
                        "px-3 text-foreground/90",
                        wrap ? "whitespace-pre-wrap break-words" : "whitespace-pre",
                      )}
                    >
                      {/* A zero-width space keeps an empty line at full row height. */}
                      {line === "" ? "​" : line}
                    </span>
                  </span>
                );
              })}
            </code>
          </pre>
        </div>

        {droppedLines > 0 ? (
          <div className="border-t border-border bg-muted/30 px-3 py-1 text-[11px] text-muted-foreground">
            {droppedLines} more {droppedLines === 1 ? "line" : "lines"} not shown.
          </div>
        ) : null}
      </div>
    );
  },
);
CodeSnippet.displayName = "CodeSnippet";
