/* eslint-disable react-refresh/only-export-components -- the row's model type and the
   test-path predicate are exported beside it on purpose: `FileTree` builds the models this
   component renders, so the shape belongs with the renderer that defines it. */
/**
 * One row of the file tree.
 *
 * ## Naming
 *
 * The module is `FileTreeNode.tsx` because that is the node it renders, but the exported
 * component is {@link FileTreeNodeRow}: `FileTreeNode` is already the name of the API type
 * (`@/types`), and a component that shadowed it would make every `import type` in this
 * feature ambiguous. The row's *data* is a {@link FileTreeRow}, which `FileTree` produces by
 * flattening the tree; this file only paints it.
 *
 * ## Why a real `<button>` per row
 *
 * The ARIA tree pattern allows a `<div role="treeitem">` with `aria-activedescendant` on the
 * container, but a button gives keyboard activation, the platform focus ring and the right
 * hit target for free. Focus roves: exactly one row carries `tabIndex={0}`, the rest carry
 * `-1`, and `FileTree` moves focus with the arrow keys. `role="treeitem"` on a button is
 * legal and is what VS Code's own web tree does.
 *
 * ## Why `is_test` is computed here
 *
 * `FileTreeNode` in the API carries `name`, `path`, `type`, `language`, `size_bytes` and
 * `loc` — but **not** `is_test`, which only exists on `FileRead`. The badge matters (a test
 * file is not production risk), so {@link isTestPath} mirrors
 * `codelens_analyzer.languages.is_test_path` exactly, patterns and directory list included,
 * so the tree and the analyzer never disagree about what a test is.
 */

import { ChevronRight, FileCode2, Folder, FolderOpen } from "lucide-react";
import * as React from "react";

import { LanguageDot } from "@/components/common/LanguageDot";
import { formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { FileTreeNode } from "@/types";

/* ========================================================================== */
/* Test detection                                                             */
/* ========================================================================== */

/**
 * Directory names that mark everything beneath them as test code.
 *
 * Mirrors `_TEST_DIRS` in `analyzer/codelens_analyzer/languages.py`.
 */
const TEST_DIRECTORIES: ReadonlySet<string> = new Set([
  "test",
  "tests",
  "__tests__",
  "__test__",
  "spec",
  "specs",
  "e2e",
  "cypress",
  "playwright",
  "testing",
  "integration-tests",
  "integration_tests",
]);

/** File-name patterns that mark a file as test code. Mirrors `_TEST_FILE_RES`. */
const TEST_FILE_PATTERNS: readonly RegExp[] = [
  /^test_.+\.py$/,
  /^.+_test\.py$/,
  /^conftest\.py$/,
  /^.+\.(test|spec)\.(js|jsx|mjs|cjs|ts|tsx|mts|cts)$/,
  /^.+[._-]test\.(js|jsx|ts|tsx)$/,
  /^test[._-].+\.(js|jsx|ts|tsx)$/,
  /^.+\.(cy|e2e)\.(js|jsx|ts|tsx)$/,
];

/**
 * Whether a repository-relative path looks like automated test code.
 *
 * The client-side twin of `codelens_analyzer.languages.is_test_path`, needed because the
 * file-tree response does not carry `is_test`.
 */
export function isTestPath(path: string): boolean {
  const segments = path.split("/").filter((segment) => segment !== "");
  if (segments.length === 0) {
    return false;
  }
  for (let index = 0; index < segments.length - 1; index += 1) {
    const segment = segments[index];
    if (segment !== undefined && TEST_DIRECTORIES.has(segment.toLowerCase())) {
      return true;
    }
  }
  const name = (segments[segments.length - 1] ?? "").toLowerCase();
  return TEST_FILE_PATTERNS.some((pattern) => pattern.test(name));
}

/* ========================================================================== */
/* Row model                                                                  */
/* ========================================================================== */

/**
 * One visible row, as produced by `FileTree`'s flattening pass.
 *
 * Precomputed rather than derived in the row, so a tree of a few thousand rows does no work
 * per render beyond painting.
 */
export interface FileTreeRow {
  /** The API node this row stands for. */
  readonly node: FileTreeNode;
  /** Nesting level; `0` at the repository root. Drives the indent only. */
  readonly depth: number;
  /** `node.type === "dir"`. */
  readonly isDirectory: boolean;
  /** A directory with at least one child. Childless directories get no twisty. */
  readonly hasChildren: boolean;
  /** Whether this directory's children are showing. Always `false` for files. */
  readonly isExpanded: boolean;
  /** {@link isTestPath} of `node.path`. */
  readonly isTest: boolean;
  /** Immediate children, for a directory's "12 files" hint. */
  readonly childCount: number;
}

/* ========================================================================== */
/* Row                                                                        */
/* ========================================================================== */

/** Props for {@link FileTreeNodeRow}. */
export interface FileTreeNodeRowProps {
  /** What to render. */
  row: FileTreeRow;
  /** This row's path is the one open in the editor. */
  isSelected: boolean;
  /** This row is the tree's single tab stop (roving tabindex). */
  isActive: boolean;
  /** Ancestor of the selected file — drawn slightly brighter so the trail is visible. */
  isOnSelectedPath?: boolean;
  /** Highlight this substring in the name, for filter matches. */
  highlight?: string;
  /** Open a file, or toggle a directory. */
  onActivate: (row: FileTreeRow) => void;
  /** Registers the DOM node so the tree can move focus onto it. */
  registerRef: (path: string, element: HTMLButtonElement | null) => void;
  /** Row height in px, so the tree and the row agree without a magic class. */
  height: number;
}

/** Split a label around the first case-insensitive occurrence of `needle`. */
function splitHighlight(
  label: string,
  needle: string | undefined,
): { before: string; match: string; after: string } | null {
  if (needle === undefined || needle === "") {
    return null;
  }
  const index = label.toLowerCase().indexOf(needle.toLowerCase());
  if (index === -1) {
    return null;
  }
  return {
    before: label.slice(0, index),
    match: label.slice(index, index + needle.length),
    after: label.slice(index + needle.length),
  };
}

const INDENT_PX = 12;

function FileTreeNodeRowImpl({
  row,
  isSelected,
  isActive,
  isOnSelectedPath = false,
  highlight,
  onActivate,
  registerRef,
  height,
}: FileTreeNodeRowProps): React.JSX.Element {
  const { node, depth, isDirectory, hasChildren, isExpanded, isTest, childCount } = row;

  const setRef = React.useCallback(
    (element: HTMLButtonElement | null) => {
      registerRef(node.path, element);
    },
    [node.path, registerRef],
  );

  const handleClick = React.useCallback(() => {
    onActivate(row);
  }, [onActivate, row]);

  const parts = splitHighlight(node.name, highlight);
  const FolderIcon = isExpanded ? FolderOpen : Folder;

  return (
    <button
      ref={setRef}
      type="button"
      role="treeitem"
      aria-level={depth + 1}
      aria-selected={isSelected}
      aria-expanded={isDirectory && hasChildren ? isExpanded : undefined}
      tabIndex={isActive ? 0 : -1}
      data-path={node.path}
      onClick={handleClick}
      style={{ paddingLeft: 6 + depth * INDENT_PX, height }}
      className={cn(
        "flex w-full items-center gap-1.5 rounded-sm pr-2 text-left text-[13px] leading-none",
        "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
        isSelected
          ? "bg-accent text-accent-foreground"
          : isOnSelectedPath
            ? "text-foreground hover:bg-accent/50"
            : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
      )}
    >
      {/* Twisty — a glyph, not a nested button: the whole row toggles a directory. */}
      <span className="flex size-3.5 shrink-0 items-center justify-center" aria-hidden="true">
        {isDirectory && hasChildren ? (
          <ChevronRight
            className={cn(
              "size-3.5 transition-transform duration-150",
              isExpanded && "rotate-90",
            )}
          />
        ) : null}
      </span>

      {/* Kind: folder glyph for directories, language dot for files. */}
      {isDirectory ? (
        <FolderIcon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
      ) : node.language === null || node.language === undefined ? (
        <FileCode2 aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
      ) : (
        <LanguageDot language={node.language} size="md" className="shrink-0" />
      )}

      <span className={cn("min-w-0 flex-1 truncate", isDirectory && "font-medium")}>
        {parts === null ? (
          node.name
        ) : (
          <>
            {parts.before}
            <mark className="bg-transparent font-semibold text-foreground">{parts.match}</mark>
            {parts.after}
          </>
        )}
      </span>

      {isTest ? (
        <span
          className="shrink-0 rounded-sm border border-chart-2/30 bg-chart-2/10 px-1 py-px font-mono text-[10px] uppercase leading-none tracking-wide text-chart-2"
          title="Test file"
        >
          test
        </span>
      ) : null}

      {isDirectory ? (
        childCount > 0 && !isExpanded ? (
          <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground/70">
            {formatNumber(childCount)}
          </span>
        ) : null
      ) : node.loc === null || node.loc === undefined || node.loc === 0 ? null : (
        <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground/70">
          {formatNumber(node.loc)}
        </span>
      )}
    </button>
  );
}

/**
 * One file-tree row.
 *
 * Memoised: a tree with a few hundred open rows re-renders on every selection change and on
 * every keystroke in the filter box, and only the two or three rows whose props actually
 * moved should pay for it. `FileTree` therefore hands it a stable `registerRef` and
 * `onActivate` and a `row` object it only rebuilds when the tree's shape changes.
 */
export const FileTreeNodeRow = React.memo(FileTreeNodeRowImpl);
FileTreeNodeRow.displayName = "FileTreeNodeRow";

export default FileTreeNodeRow;
