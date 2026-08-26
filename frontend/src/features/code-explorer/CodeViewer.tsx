/**
 * Monaco, read-only, wired to the explorer.
 *
 * ## Monaco must never reach the network
 *
 * `@monaco-editor/react` delegates loading to `@monaco-editor/loader`, whose default is to
 * pull the AMD build of `monaco-editor` from a CDN at runtime. That is unacceptable here: the
 * dashboard has to work on an air-gapped network, behind a corporate proxy and in the
 * offline-first local stack (docker-compose, no egress). `loader.config({ paths: { vs } })`
 * only relocates that fetch — it cannot remove it — so the fix is the other branch of the
 * loader's contract: hand it an already-imported monaco.
 *
 * `import * as monaco from "monaco-editor"` resolves to `esm/vs/index.js` in
 * `node_modules`, which Vite bundles like any other module — `vite.config.ts` already routes
 * both `monaco-editor` and `@monaco-editor/react` into the `vendor-monaco` chunk, and
 * `pages/CodeExplorerPage.tsx` is the only lazy route that pulls it, so the bytes are paid for
 * on this screen and nowhere else. `loader.config({ monaco })` then makes `init()` resolve
 * with that instance instead of injecting a script tag.
 *
 * **Workers.** monaco's ESM entry registers the Monarch *grammars* (which tokenize on the
 * main thread) but not the worker-backed language services — `monaco.typescript.register()`
 * and friends are opt-in in monaco 0.56, and this viewer deliberately never calls them. With
 * suggestions, hovers, links and word-based completion all switched off in `EDITOR_OPTIONS`,
 * nothing asks for a web worker, so no `MonacoEnvironment.getWorker` is needed and no worker
 * bundle is fetched. If a future feature does want one, monaco falls back to running the
 * worker code on the main thread with a console warning rather than reaching for the CDN.
 *
 * ## Decoration styles
 *
 * Monaco styles decorations by CSS class, and `src/index.css` is shared and owned elsewhere,
 * so the three classes this file needs are injected once into `<head>` by
 * {@link ensureDecorationStyles}. They are written entirely in terms of the design-system
 * variables, so both themes work and nothing here hardcodes a colour.
 */

import Editor, { loader, type OnMount } from "@monaco-editor/react";
import { AlertTriangle, FileCode2 } from "lucide-react";
import type { editor } from "monaco-editor";
import * as monaco from "monaco-editor";
import * as React from "react";

import { CopyButton } from "@/components/common/CopyButton";
import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { LanguageDot } from "@/components/common/LanguageDot";
import { Skeleton } from "@/components/ui/skeleton";
import { symbolAtLine } from "@/features/code-explorer/SymbolOutline";
import { useTheme } from "@/hooks/useTheme";
import { LANGUAGE_LABELS, MONACO_LANGUAGES, type LanguageValue } from "@/lib/constants";
import { formatNumber, formatSha } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CodeSymbol, FileContent, UUID } from "@/types";

/* ========================================================================== */
/* Loader                                                                     */
/* ========================================================================== */

// Runs once, when this module is first evaluated — which is before any `<Editor>` can mount,
// because the component below is the only thing that renders one. See the note at the top.
loader.config({ monaco });

/* ========================================================================== */
/* Decoration styles                                                          */
/* ========================================================================== */

const DECORATION_STYLE_ID = "codelens-monaco-decorations";

const DECORATION_CSS = `
.codelens-symbol-glyph {
  background: hsl(var(--muted-foreground) / 0.55);
  width: 3px !important;
  margin-left: 6px;
  border-radius: 2px;
}
.codelens-symbol-glyph-endpoint {
  background: hsl(var(--chart-3));
}
.codelens-symbol-glyph-test {
  background: hsl(var(--chart-2));
}
.codelens-symbol-line {
  border-left: 2px solid hsl(var(--border));
  margin-left: 2px;
}
.codelens-target-line {
  background: hsl(var(--primary) / 0.14);
}
.codelens-target-line-gutter {
  background: hsl(var(--primary));
  width: 3px !important;
  margin-left: 2px;
}
`;

/**
 * Add the decoration classes to the document, at most once per page.
 *
 * Called from an effect rather than at module scope so a non-DOM environment (the vitest
 * jsdom setup imports modules eagerly) never touches `document` during evaluation.
 */
function ensureDecorationStyles(): void {
  if (typeof document === "undefined" || document.getElementById(DECORATION_STYLE_ID) !== null) {
    return;
  }
  const style = document.createElement("style");
  style.id = DECORATION_STYLE_ID;
  style.textContent = DECORATION_CSS;
  document.head.append(style);
}

/* ========================================================================== */
/* Editor options                                                             */
/* ========================================================================== */

/**
 * Read-only viewer options.
 *
 * Everything worker-backed is off (see the module note): `quickSuggestions`,
 * `suggestOnTriggerCharacters`, `wordBasedSuggestions`, `hover`, `links`, `parameterHints`,
 * `codeLens`. What is left — Monarch tokenization, folding by indentation, the minimap, the
 * gutter — is all main-thread and is what a reader actually uses.
 */
const EDITOR_OPTIONS: editor.IStandaloneEditorConstructionOptions = {
  readOnly: true,
  domReadOnly: true,
  automaticLayout: true,
  glyphMargin: true,
  lineNumbers: "on",
  lineNumbersMinChars: 4,
  renderLineHighlight: "line",
  renderWhitespace: "selection",
  scrollBeyondLastLine: false,
  smoothScrolling: false,
  cursorBlinking: "solid",
  fontSize: 12.5,
  lineHeight: 19,
  fontFamily:
    "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace",
  fontLigatures: false,
  minimap: { enabled: true, renderCharacters: false, maxColumn: 90 },
  folding: true,
  foldingStrategy: "indentation",
  bracketPairColorization: { enabled: true },
  guides: { indentation: true, bracketPairs: false },
  scrollbar: { verticalScrollbarSize: 10, horizontalScrollbarSize: 10, useShadows: false },
  overviewRulerLanes: 2,
  contextmenu: false,
  // Worker-backed features, all off.
  quickSuggestions: false,
  suggestOnTriggerCharacters: false,
  wordBasedSuggestions: "off",
  parameterHints: { enabled: false },
  hover: { enabled: "off" },
  links: false,
  codeLens: false,
  occurrencesHighlight: "off",
  inlayHints: { enabled: "off" },
  unicodeHighlight: { ambiguousCharacters: false, invisibleCharacters: false },
};

/** Narrow an API `Language` to the Monaco language id, defaulting to plain text. */
function monacoLanguage(language: string | null | undefined): string {
  const known = (language ?? "unknown") as LanguageValue;
  return MONACO_LANGUAGES[known] ?? "plaintext";
}

/** Human label for a `Language`, falling back to the raw value. */
function languageLabel(language: string | null | undefined): string {
  const known = (language ?? "unknown") as LanguageValue;
  return LANGUAGE_LABELS[known] ?? (language ?? "Unknown");
}

/** Stable stand-in for "this file has no symbols", so effects do not re-run on identity. */
const NO_SYMBOLS: CodeSymbol[] = [];

/* ========================================================================== */
/* Skeleton                                                                    */
/* ========================================================================== */

/**
 * What the editor's footprint looks like before it exists.
 *
 * Monaco is a large chunk and a layout pass; a spinner would say "something is happening",
 * while a gutter and code-shaped lines say "the file is arriving here", which is true.
 */
function EditorSkeleton({ label }: { label: string }): React.JSX.Element {
  const widths = [
    "w-[46%]", "w-[72%]", "w-[38%]", "w-[64%]", "w-[55%]", "w-[80%]",
    "w-[42%]", "w-[68%]", "w-[50%]", "w-[76%]", "w-[34%]", "w-[60%]",
    "w-[70%]", "w-[44%]", "w-[58%]", "w-[66%]",
  ];
  return (
    <div className="flex h-full min-h-0 w-full" aria-busy="true" aria-live="polite">
      <span className="sr-only">{label}</span>
      <div className="w-12 shrink-0 border-r border-border bg-muted/30 py-2">
        {widths.map((_, index) => (
          <div key={index} className="flex h-[19px] items-center justify-end pr-2">
            <Skeleton className="h-2 w-4" />
          </div>
        ))}
      </div>
      <div className="min-w-0 flex-1 py-2 pl-3">
        {widths.map((width, index) => (
          <div key={index} className="flex h-[19px] items-center">
            <Skeleton className={cn("h-2", width)} />
          </div>
        ))}
      </div>
    </div>
  );
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Props for {@link CodeViewer}. */
export interface CodeViewerProps {
  /** Repository-relative path of the open file. `null` renders the "pick a file" state. */
  path?: string | null;
  /** `GET /repositories/{id}/files/content` for `path`. */
  file?: FileContent;
  isLoading?: boolean;
  /** A request failure. Renders {@link ErrorState}. */
  error?: unknown;
  onRetry?: () => void;
  /** 1-based line to reveal and highlight — the `?line=` deep link. */
  targetLine?: number | null;
  /** The selected symbol, whose span gets a brighter gutter marker. */
  selectedSymbolId?: UUID | null;
  /**
   * A symbol was chosen in the editor — a click on a line inside it, or on its gutter marker.
   * The go-to-definition gesture, inverted: instead of jumping away, it selects the symbol
   * under the caret in `SymbolPanel`.
   */
  onSelectSymbol?: (symbol: CodeSymbol) => void;
  /** The caret moved. Drives the outline's "you are here" marker. */
  onActiveLineChange?: (line: number) => void;
  className?: string;
}

export function CodeViewer({
  path,
  file,
  isLoading = false,
  error,
  onRetry,
  targetLine,
  selectedSymbolId,
  onSelectSymbol,
  onActiveLineChange,
  className,
}: CodeViewerProps): React.JSX.Element {
  const { resolvedTheme } = useTheme();
  const editorRef = React.useRef<editor.IStandaloneCodeEditor | null>(null);
  const symbolDecorations = React.useRef<editor.IEditorDecorationsCollection | null>(null);
  const lineDecorations = React.useRef<editor.IEditorDecorationsCollection | null>(null);
  const [isEditorReady, setEditorReady] = React.useState(false);

  // Memoised so the fallback is one stable reference: a fresh `[]` per render would make the
  // decoration effect below re-run — and rebuild every gutter marker — on every keystroke.
  const symbols = React.useMemo(() => file?.symbols ?? NO_SYMBOLS, [file]);

  // Handlers are read through refs inside monaco's own listeners, which are registered once
  // on mount and would otherwise capture the first render's closures forever.
  const selectHandler = React.useRef(onSelectSymbol);
  selectHandler.current = onSelectSymbol;
  const lineHandler = React.useRef(onActiveLineChange);
  lineHandler.current = onActiveLineChange;
  const symbolsRef = React.useRef<CodeSymbol[]>(symbols);
  symbolsRef.current = symbols;

  React.useEffect(() => {
    ensureDecorationStyles();
  }, []);

  /* ---- Mount ---------------------------------------------------------- */

  const handleMount = React.useCallback<OnMount>((instance) => {
    editorRef.current = instance;
    symbolDecorations.current = instance.createDecorationsCollection([]);
    lineDecorations.current = instance.createDecorationsCollection([]);
    setEditorReady(true);

    instance.onMouseDown((event) => {
      const position = event.target.position;
      if (position === null) {
        return;
      }
      const symbol = symbolAtLine(symbolsRef.current, position.lineNumber);
      if (symbol !== null) {
        selectHandler.current?.(symbol);
      }
    });

    instance.onDidChangeCursorPosition((event) => {
      lineHandler.current?.(event.position.lineNumber);
    });
  }, []);

  React.useEffect(
    () => () => {
      // The collections belong to the disposed editor; drop the handles so a late effect
      // cannot write through them.
      symbolDecorations.current = null;
      lineDecorations.current = null;
      editorRef.current = null;
    },
    [],
  );

  /* ---- Symbol gutter markers ------------------------------------------ */

  React.useEffect(() => {
    const collection = symbolDecorations.current;
    if (collection === null || !isEditorReady) {
      return;
    }
    const lineCount = editorRef.current?.getModel()?.getLineCount() ?? Number.MAX_SAFE_INTEGER;

    const decorations: editor.IModelDeltaDecoration[] = [];
    for (const symbol of symbols) {
      const start = symbol.start_line ?? 0;
      if (start <= 0 || start > lineCount) {
        continue;
      }
      const end = Math.min(Math.max(symbol.end_line ?? start, start), lineCount);
      const isSelected = symbol.id === selectedSymbolId;
      decorations.push({
        range: new monaco.Range(start, 1, end, 1),
        options: {
          glyphMarginClassName: cn(
            "codelens-symbol-glyph",
            symbol.type === "api_endpoint" && "codelens-symbol-glyph-endpoint",
            symbol.is_test === true && "codelens-symbol-glyph-test",
          ),
          glyphMarginHoverMessage: {
            value: `**${symbol.name}** · ${symbol.type}${
              symbol.signature === null || symbol.signature === undefined
                ? ""
                : `\n\n\`${symbol.signature}\``
            }`,
          },
          linesDecorationsClassName: isSelected ? "codelens-symbol-line" : undefined,
          overviewRuler: isSelected
            ? { color: "hsl(var(--primary))", position: monaco.editor.OverviewRulerLane.Left }
            : undefined,
        },
      });
    }
    collection.set(decorations);
  }, [isEditorReady, selectedSymbolId, symbols]);

  /* ---- Deep-linked line ------------------------------------------------ */

  React.useEffect(() => {
    const instance = editorRef.current;
    const collection = lineDecorations.current;
    if (instance === null || collection === null || !isEditorReady) {
      return;
    }
    if (targetLine === null || targetLine === undefined || targetLine <= 0) {
      collection.clear();
      return;
    }
    const lineCount = instance.getModel()?.getLineCount() ?? 0;
    if (lineCount === 0) {
      return;
    }
    const line = Math.min(targetLine, lineCount);
    collection.set([
      {
        range: new monaco.Range(line, 1, line, 1),
        options: {
          isWholeLine: true,
          className: "codelens-target-line",
          linesDecorationsClassName: "codelens-target-line-gutter",
        },
      },
    ]);
    instance.revealLineInCenter(line);
    instance.setPosition({ lineNumber: line, column: 1 });
  }, [isEditorReady, targetLine, file?.path, file?.sha]);

  /* ---- States --------------------------------------------------------- */

  if (path === null || path === undefined || path === "") {
    return (
      <div className={cn("flex min-h-0 min-w-0 items-center justify-center bg-card", className)}>
        <EmptyState
          icon={FileCode2}
          bordered={false}
          title="Choose a file"
          description="Pick a file from the tree, or search for a symbol, to read it here. Links from a finding or a pull request open at the exact line."
        />
      </div>
    );
  }

  if (error !== undefined && error !== null) {
    return (
      <div className={cn("flex min-h-0 min-w-0 items-center justify-center bg-card p-4", className)}>
        <ErrorState error={error} title="This file could not be read" onRetry={onRetry} />
      </div>
    );
  }

  const language = file?.language;

  return (
    <div className={cn("flex min-h-0 min-w-0 flex-col bg-card", className)}>
      {/* Header ---------------------------------------------------------- */}
      <div className="flex h-9 shrink-0 items-center gap-2 border-b border-border px-3">
        <LanguageDot language={language} size="md" className="shrink-0" />
        <span className="min-w-0 flex-1 truncate font-mono text-xs text-foreground" title={path}>
          {path}
        </span>
        <div className="flex shrink-0 items-center gap-2 font-mono text-[10px] tabular-nums text-muted-foreground">
          <span>{languageLabel(language)}</span>
          {file === undefined || file.loc === undefined || file.loc === 0 ? null : (
            <>
              <span aria-hidden="true">·</span>
              <span>{formatNumber(file.loc)} LOC</span>
            </>
          )}
          {file === undefined ? null : (
            <>
              <span aria-hidden="true">·</span>
              <span title={file.sha}>{formatSha(file.sha)}</span>
            </>
          )}
        </div>
        <CopyButton
          value={path}
          label="Copy the file path"
          variant="ghost"
          size="icon"
          className="size-7 shrink-0"
        />
      </div>

      {/* Truncation ------------------------------------------------------ */}
      {file?.truncated === true ? (
        <div
          role="status"
          className="flex shrink-0 items-start gap-2 border-b border-risk-medium/30 bg-risk-medium/10 px-3 py-1.5 text-[11px] leading-relaxed text-risk-medium"
        >
          <AlertTriangle aria-hidden="true" className="mt-px size-3.5 shrink-0" />
          <span>
            This file exceeds the server's size cap, so only the first part of it was returned.
            Line numbers below the cut-off will not match the repository.
          </span>
        </div>
      ) : null}

      {/* Editor ---------------------------------------------------------- */}
      <div className="relative min-h-0 flex-1">
        {isLoading || file === undefined ? (
          <EditorSkeleton label="Loading file…" />
        ) : (
          <Editor
            // `path` keys monaco's model cache, so revisiting a file restores its scroll
            // position instead of re-tokenizing from the top.
            path={path}
            language={monacoLanguage(language)}
            value={file.content}
            theme={resolvedTheme === "dark" ? "vs-dark" : "light"}
            options={EDITOR_OPTIONS}
            onMount={handleMount}
            loading={<EditorSkeleton label="Loading the editor…" />}
            saveViewState
            keepCurrentModel={false}
            height="100%"
            width="100%"
          />
        )}
      </div>
    </div>
  );
}

export default CodeViewer;
