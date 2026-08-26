/* eslint-disable react-refresh/only-export-components -- `fileNodeSize` and `isFileNodeId` describe the same wire convention this component renders, and the layout needs the size before the component exists. Same reasoning as `SymbolNode.tsx`. */
/**
 * One file on the architecture canvas.
 *
 * File nodes appear only when the reader turns on "show files" (`include_files=true`), and
 * they are a different *kind* of thing from a symbol: a container, not a participant. So
 * they are drawn as a container — wider than tall, dashed border, no risk tint, a folder
 * glyph and the directory above the basename — and they never carry the risk colour, which
 * belongs to code rather than to the box code sits in.
 *
 * The API sends them with `id = "file::{path}"`, `type = "file"`, `label` = the basename
 * and `qualified_name` = the path (`app/api/v1/graph.py::_file_nodes_for`); every metric
 * field is `0`, because a file has no complexity of its own. The one number worth showing
 * is therefore how many of the symbols on screen it declares, which the canvas counts from
 * the `defines` edges it already has.
 *
 * Same performance rules as {@link import("./SymbolNode").SymbolNode}: memoised, flat
 * primitive data, module-level class strings, no inline objects.
 */

import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import { FileCode2 } from "lucide-react";
import * as React from "react";

import { LANGUAGE_COLORS, type LanguageValue } from "@/lib/constants";
import { formatCompact } from "@/lib/format";
import { cn } from "@/lib/utils";

/* -------------------------------------------------------------------------- */
/* Geometry                                                                   */
/* -------------------------------------------------------------------------- */

/** File nodes are wider than symbols — a path needs the room. */
export const FILE_NODE_WIDTH = 240;

/** And shorter, because there are only two lines in them. */
export const FILE_NODE_HEIGHT = 48;

/** Pure, and exported for the same reason as `symbolNodeSize`: the layout needs it. */
export function fileNodeSize(): { width: number; height: number } {
  return { width: FILE_NODE_WIDTH, height: FILE_NODE_HEIGHT };
}

/**
 * The `type` value the API stamps on a file node, and the prefix of its id.
 *
 * Kept here rather than in `lib/constants.ts` because it is not an enum the product
 * exposes — it is a wire detail of one endpoint, mirrored from `FILE_NODE_TYPE` /
 * `FILE_NODE_PREFIX` in `app/api/v1/graph.py`.
 */
export const FILE_NODE_API_TYPE = "file";

/** `"file::"` — the prefix that distinguishes a file node id from a symbol node id. */
export const FILE_NODE_ID_PREFIX = "file::";

/** Whether a `GraphNode` id belongs to a file rather than a symbol. */
export function isFileNodeId(nodeId: string): boolean {
  return nodeId.startsWith(FILE_NODE_ID_PREFIX);
}

/* -------------------------------------------------------------------------- */
/* Data contract                                                              */
/* -------------------------------------------------------------------------- */

/** What the canvas puts on a file node. Flat primitives, for the same memo reasons. */
export interface FileNodeData extends Record<string, unknown> {
  /** Basename, e.g. `"router.py"`. */
  fileName: string;
  /** Directory, e.g. `"backend/app/api/v1"`. Empty for a repository-root file. */
  directory: string;
  /** Repository-relative path, for the tooltip. */
  filePath: string;
  /** `Language` value, for the dot. May be any string the analyzer produced. */
  language: string;
  /** Symbols from this file that are on screen, counted from the `defines` edges. */
  symbolCount: number;
  /** Part of the highlighted set. */
  isHighlighted: boolean;
  /** Outside focus mode's reachable set. */
  isDimmed: boolean;
}

/** The React Flow node type this component renders. */
export type FileFlowNode = Node<FileNodeData, "file">;

/** The `nodeTypes` key. */
export const FILE_NODE_TYPE = "file";

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

const HANDLE_CLASS = "!size-1 !min-w-0 !min-h-0 !border-0 !bg-transparent";

/** Fallback for a language `LANGUAGE_COLORS` has no entry for. */
const UNKNOWN_LANGUAGE_COLOR = "hsl(var(--muted-foreground))";

/**
 * The language dot's colour.
 *
 * `LANGUAGE_COLORS` is keyed by the `Language` enum; the API types `language` as a plain
 * string on graph nodes, so an unknown value has to degrade rather than throw.
 */
function languageColor(language: string): string {
  return LANGUAGE_COLORS[language as LanguageValue] ?? UNKNOWN_LANGUAGE_COLOR;
}

export const FileNode = React.memo(function FileNode({
  data,
  selected,
}: NodeProps<FileFlowNode>): React.JSX.Element {
  const dotColor = languageColor(data.language);

  return (
    <div
      title={`${data.filePath}\n${String(data.symbolCount)} symbols on screen`}
      className={cn(
        "flex h-full w-full flex-col justify-center gap-0.5 overflow-hidden rounded-md",
        "border border-dashed border-border bg-muted/40 px-2.5 py-1.5 transition-opacity",
        data.isHighlighted && "ring-2 ring-ring ring-offset-1 ring-offset-background",
        selected === true && "border-solid ring-2 ring-primary ring-offset-1 ring-offset-background",
        data.isDimmed && "opacity-25",
      )}
    >
      <Handle
        type="target"
        position={Position.Left}
        isConnectable={false}
        className={HANDLE_CLASS}
      />

      <div className="flex min-w-0 items-center gap-1.5">
        <FileCode2 className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate font-mono text-[11.5px] font-medium leading-tight text-foreground">
          {data.fileName}
        </span>
        {/* The one place a raw colour is unavoidable: language colours are per-language
            data, not semantic tokens, and `LANGUAGE_COLORS` already resolves to CSS vars. */}
        <span
          aria-hidden="true"
          className="size-2 shrink-0 rounded-full"
          style={{ backgroundColor: dotColor }}
        />
      </div>

      <div className="flex min-w-0 items-center gap-1.5 text-[10px] leading-tight text-muted-foreground">
        <span className="min-w-0 flex-1 truncate">
          {data.directory === "" ? "repository root" : data.directory}
        </span>
        <span className="shrink-0 tabular-nums" title="Symbols from this file on screen">
          {formatCompact(data.symbolCount)}
        </span>
      </div>

      <Handle
        type="source"
        position={Position.Right}
        isConnectable={false}
        className={HANDLE_CLASS}
      />
    </div>
  );
});

export default FileNode;
