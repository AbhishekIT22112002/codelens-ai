import * as React from "react";

import { CodeSnippet } from "@/components/common/CodeSnippet";
import { cn } from "@/lib/utils";

/**
 * A small, safe Markdown renderer for LLM output.
 *
 * ## The input is untrusted
 *
 * Everything this component renders is model output — `AssistantResponse.answer`,
 * `Message.content`, `PRAnalysis.summary_markdown`, `Finding.explanation`. It may quote code
 * that came from an untrusted pull request, and a prompt-injected model may emit whatever it
 * likes. So:
 *
 * - **`dangerouslySetInnerHTML` is never used.** The parser produces React elements, and
 *   React escapes every text child, so any raw HTML in the source renders as visible literal
 *   text rather than markup. There is no path from model output to parsed HTML.
 * - **Link targets go through an allowlist** ({@link safeHref}): `http:`, `https:`, `mailto:`,
 *   `tel:`, and same-document or relative paths. A `javascript:`, `data:` or unknown-scheme
 *   URL renders as inert text with the reason in its `title`, so nothing is silently hidden.
 *   Entity tricks (`&#106;avascript:`) cannot help an attacker here: entities are only decoded
 *   by the *HTML parser*, and this value reaches the DOM as a property assignment.
 * - **Images are rendered as links, never `<img>`.** A dashboard must not fetch an arbitrary
 *   remote host because a model wrote a URL, which would leak the reader's IP and the fact
 *   they opened this PR.
 * - **Nesting is capped** at {@link MAX_NESTING_DEPTH}: the parser recurses for nested lists
 *   and blockquotes, and adversarial input must not be able to exhaust the stack.
 *
 * ## What it supports
 *
 * ATX headings, paragraphs, `**bold**`, `*italic*`, `~~strikethrough~~`, `` `inline code` ``,
 * fenced code blocks (rendered through {@link CodeSnippet}, so every block gets a copy
 * button), links, autolinked bare URLs, bullet and numbered lists — nested, and with multiple
 * blocks per item — blockquotes, GFM pipe tables, horizontal rules, backslash escapes and
 * two-space hard line breaks.
 *
 * Not supported, deliberately: raw HTML (rendered as text, by design), reference-style links,
 * footnotes, setext headings, and pipes escaped inside table cells. No Markdown library is
 * available in this project, and none of those appear in the model's output format.
 *
 * @example
 * <Markdown content={message.content} />
 * <Markdown content={analysis.summary_markdown} size="base" emptyText="No summary yet." />
 */
export interface MarkdownProps {
  /** The Markdown source. `null`/`undefined`/blank renders `emptyText`, or nothing. */
  content: string | null | undefined;
  /** Base text size. Default `"sm"`. */
  size?: "xs" | "sm" | "base";
  /** Shown when there is nothing to render. Omit to render nothing at all. */
  emptyText?: React.ReactNode;
  className?: string;
}

/* ========================================================================== */
/* Block model                                                                */
/* ========================================================================== */

type Alignment = "left" | "center" | "right";

type Block =
  | { kind: "heading"; level: number; text: string }
  | { kind: "paragraph"; text: string }
  | { kind: "code"; language: string | null; code: string }
  | { kind: "list"; ordered: boolean; start: number; items: Block[][] }
  | { kind: "quote"; blocks: Block[] }
  | { kind: "table"; header: string[]; align: Alignment[]; rows: string[][] }
  | { kind: "rule" };

/** How deep nested lists and quotes may go before the rest is treated as plain text. */
const MAX_NESTING_DEPTH = 6;

const FENCE_OPEN_RE = /^\s{0,3}(`{3,}|~{3,})\s*([\w+.#-]*)\s*$/;
const FENCE_CLOSE_RE = /^\s{0,3}(`{3,}|~{3,})\s*$/;
const HEADING_RE = /^\s{0,3}(#{1,6})\s+(.*)$/;
const RULE_RE = /^\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/;
const QUOTE_RE = /^\s{0,3}>\s?(.*)$/;
const LIST_ITEM_RE = /^(\s*)(?:([-*+])|(\d{1,9})[.)])\s+(.*)$/;
const TABLE_DELIMITER_RE = /^\s*\|?(?:\s*:?-+:?\s*\|)*\s*:?-+:?\s*\|?\s*$/;

/* ========================================================================== */
/* Block parser                                                               */
/* ========================================================================== */

function leadingSpaces(line: string): number {
  const match = /^[ \t]*/.exec(line);
  const prefix = match === null ? "" : match[0];
  // A tab counts as four columns, which is what every editor in this repo is set to.
  return prefix.length + (prefix.split("\t").length - 1) * 3;
}

/** Remove up to `amount` columns of leading whitespace. */
function stripIndent(line: string, amount: number): string {
  let removed = 0;
  let index = 0;
  while (index < line.length && removed < amount) {
    const character = line.charAt(index);
    if (character === " ") {
      removed += 1;
    } else if (character === "\t") {
      removed += 4;
    } else {
      break;
    }
    index += 1;
  }
  return line.slice(index);
}

/** Whether a line opens a block other than a paragraph. */
function startsBlock(line: string): boolean {
  return (
    FENCE_OPEN_RE.test(line) ||
    HEADING_RE.test(line) ||
    RULE_RE.test(line) ||
    QUOTE_RE.test(line) ||
    LIST_ITEM_RE.test(line)
  );
}

function splitRow(row: string): string[] {
  const trimmed = row.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((cell) => cell.trim());
}

function toAlignment(cell: string): Alignment {
  const leftMarked = cell.startsWith(":");
  const rightMarked = cell.endsWith(":");
  if (leftMarked && rightMarked) {
    return "center";
  }
  return rightMarked ? "right" : "left";
}

function isTableStart(line: string, next: string): boolean {
  return line.includes("|") && next.includes("-") && TABLE_DELIMITER_RE.test(next);
}

/**
 * Turn lines into blocks.
 *
 * Every branch advances `index`, which is what guarantees termination on any input — the one
 * invariant worth checking if this is ever edited.
 */
function parseBlocks(lines: readonly string[], depth = 0): Block[] {
  const blocks: Block[] = [];
  let index = 0;

  while (index < lines.length) {
    const line = lines[index] ?? "";

    if (line.trim() === "") {
      index += 1;
      continue;
    }

    /* -- fenced code ---------------------------------------------------- */
    const fence = FENCE_OPEN_RE.exec(line);
    if (fence !== null) {
      const marker = fence[1] ?? "```";
      const language = (fence[2] ?? "").trim();
      index += 1;

      const body: string[] = [];
      while (index < lines.length) {
        const current = lines[index] ?? "";
        const close = FENCE_CLOSE_RE.exec(current);
        const closeMarker = close === null ? "" : (close[1] ?? "");
        if (
          closeMarker !== "" &&
          closeMarker.charAt(0) === marker.charAt(0) &&
          closeMarker.length >= marker.length
        ) {
          index += 1;
          break;
        }
        body.push(current);
        index += 1;
      }

      blocks.push({
        kind: "code",
        language: language === "" ? null : language,
        code: body.join("\n"),
      });
      continue;
    }

    /* -- heading -------------------------------------------------------- */
    const heading = HEADING_RE.exec(line);
    if (heading !== null) {
      index += 1;
      blocks.push({
        kind: "heading",
        level: (heading[1] ?? "#").length,
        // `## Title ##` — the closing hashes are decoration.
        text: (heading[2] ?? "").replace(/\s+#+\s*$/, "").trim(),
      });
      continue;
    }

    /* -- horizontal rule ------------------------------------------------ */
    // Before the list rule: `- - -` matches both, and a rule is what it means.
    if (RULE_RE.test(line)) {
      index += 1;
      blocks.push({ kind: "rule" });
      continue;
    }

    /* -- blockquote ----------------------------------------------------- */
    if (QUOTE_RE.test(line) && depth < MAX_NESTING_DEPTH) {
      const inner: string[] = [];
      while (index < lines.length) {
        const current = lines[index] ?? "";
        const quoted = QUOTE_RE.exec(current);
        if (quoted !== null) {
          inner.push(quoted[1] ?? "");
          index += 1;
          continue;
        }
        if (current.trim() === "" || startsBlock(current)) {
          break;
        }
        // Lazy continuation: an unmarked line still belongs to the quoted paragraph.
        inner.push(current.trim());
        index += 1;
      }
      blocks.push({ kind: "quote", blocks: parseBlocks(inner, depth + 1) });
      continue;
    }

    /* -- table ---------------------------------------------------------- */
    if (isTableStart(line, lines[index + 1] ?? "")) {
      const header = splitRow(line);
      const align = splitRow(lines[index + 1] ?? "").map(toAlignment);
      index += 2;

      const rows: string[][] = [];
      while (index < lines.length) {
        const current = lines[index] ?? "";
        if (current.trim() === "" || !current.includes("|")) {
          break;
        }
        rows.push(splitRow(current));
        index += 1;
      }
      blocks.push({ kind: "table", header, align, rows });
      continue;
    }

    /* -- list ----------------------------------------------------------- */
    const firstItem = LIST_ITEM_RE.exec(line);
    if (firstItem !== null && depth < MAX_NESTING_DEPTH) {
      const baseIndent = leadingSpaces(firstItem[1] ?? "");
      const ordered = firstItem[3] !== undefined;
      const start = ordered ? Number.parseInt(firstItem[3] ?? "1", 10) : 1;
      const items: Block[][] = [];

      while (index < lines.length) {
        const current = lines[index] ?? "";
        const item = LIST_ITEM_RE.exec(current);
        if (item === null) {
          break;
        }
        const indent = leadingSpaces(item[1] ?? "");
        // A deeper indent is handled below as continuation; a shallower one, or a different
        // bullet kind, is a different list.
        if (indent > baseIndent + 1 || indent < baseIndent || (item[3] !== undefined) !== ordered) {
          break;
        }

        const itemLines: string[] = [item[4] ?? ""];
        index += 1;

        // Everything indented past the marker belongs to this item — including nested lists,
        // which the recursion below re-parses once the indentation is stripped.
        while (index < lines.length) {
          const next = lines[index] ?? "";

          if (next.trim() === "") {
            const following = lines[index + 1] ?? "";
            if (following.trim() !== "" && leadingSpaces(following) > baseIndent) {
              itemLines.push("");
              index += 1;
              continue;
            }
            break;
          }
          if (leadingSpaces(next) > baseIndent) {
            itemLines.push(stripIndent(next, baseIndent + 2));
            index += 1;
            continue;
          }
          if (startsBlock(next)) {
            break;
          }
          // Lazy continuation of the item's own paragraph.
          itemLines.push(next.trim());
          index += 1;
        }

        items.push(parseBlocks(itemLines, depth + 1));
      }

      blocks.push({ kind: "list", ordered, start, items });
      continue;
    }

    /* -- paragraph ------------------------------------------------------ */
    // Leading whitespace only: a trailing double space is a hard line break.
    const paragraph: string[] = [line.replace(/^[ \t]+/, "")];
    index += 1;
    while (index < lines.length) {
      const current = lines[index] ?? "";
      if (
        current.trim() === "" ||
        startsBlock(current) ||
        isTableStart(current, lines[index + 1] ?? "")
      ) {
        break;
      }
      paragraph.push(current.replace(/^[ \t]+/, ""));
      index += 1;
    }
    blocks.push({ kind: "paragraph", text: paragraph.join("\n") });
  }

  return blocks;
}

/* ========================================================================== */
/* Inline parser                                                              */
/* ========================================================================== */

const LINK_CLASS =
  "font-medium text-primary underline decoration-primary/40 underline-offset-2 transition-colors hover:decoration-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background rounded";

const SAFE_SCHEME_RE = /^(?:https?:\/\/|mailto:|tel:)/i;

/**
 * Resolve a link target, or `null` when it is not one this app will follow.
 *
 * Same-document (`#`), root-relative (`/`) and relative (`./`, `../`) targets are safe by
 * construction: they cannot introduce a scheme. Everything else must match the allowlist,
 * which rejects `javascript:`, `data:`, `vbscript:` and anything unrecognised.
 */
function safeHref(raw: string): string | null {
  const trimmed = raw.trim();
  if (trimmed === "") {
    return null;
  }
  if (/^[#/]/.test(trimmed) || trimmed.startsWith("./") || trimmed.startsWith("../")) {
    return trimmed;
  }
  return SAFE_SCHEME_RE.test(trimmed) ? trimmed : null;
}

/** An external link opens in a new tab; a relative one navigates in place. */
function renderLink(href: string, key: string, children: React.ReactNode): React.ReactElement {
  const external = SAFE_SCHEME_RE.test(href);
  return (
    <a
      key={key}
      href={href}
      className={LINK_CLASS}
      {...(external ? { target: "_blank", rel: "noreferrer noopener" } : {})}
    >
      {children}
    </a>
  );
}

function renderBlockedLink(key: string, label: string): React.ReactElement {
  return (
    <span
      key={key}
      title="Link removed: unsupported URL scheme."
      className="underline decoration-dotted decoration-muted-foreground/60 underline-offset-2"
    >
      {label}
    </span>
  );
}

interface InlineRule {
  /** Sticky, so `exec` only ever matches at the cursor. */
  readonly pattern: RegExp;
  readonly render: (match: RegExpExecArray, key: string) => React.ReactNode;
}

/**
 * Ordered inline rules; the first that matches at the cursor wins.
 *
 * Order is the precedence: code spans first so nothing inside them is interpreted, `**` before
 * `*`, images before links (an image is a link with a `!` in front).
 */
const INLINE_RULES: readonly InlineRule[] = [
  {
    // Two trailing spaces, or a trailing backslash, are a hard break.
    pattern: /(?: {2,}|\\)\n/y,
    render: (_match, key) => <br key={key} />,
  },
  {
    pattern: /(`{1,3})([\s\S]*?)\1/y,
    render: (match, key) => {
      const raw = match[2] ?? "";
      // Markdown strips one padding space from each end, so `` ` `` can hold a backtick.
      const value =
        raw.length > 1 && raw.startsWith(" ") && raw.endsWith(" ") ? raw.slice(1, -1) : raw;
      return (
        <code
          key={key}
          className="rounded border border-border bg-muted px-1 py-px font-mono text-[0.85em] text-foreground"
        >
          {value}
        </code>
      );
    },
  },
  {
    pattern: /!\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)/y,
    render: (match, key) => {
      const alt = match[1] ?? "";
      const label = alt === "" ? "image" : alt;
      const href = safeHref(match[2] ?? "");
      // A link, never an <img> — see the module docstring.
      return href === null ? renderBlockedLink(key, label) : renderLink(href, key, label);
    },
  },
  {
    pattern: /\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)/y,
    render: (match, key) => {
      const text = match[1] ?? "";
      const href = safeHref(match[2] ?? "");
      const children = renderInline(text, `${key}-t`);
      return href === null ? renderBlockedLink(key, text) : renderLink(href, key, children);
    },
  },
  {
    pattern: /\*\*([\s\S]+?)\*\*/y,
    render: (match, key) => (
      <strong key={key} className="font-semibold text-foreground">
        {renderInline(match[1] ?? "", `${key}-b`)}
      </strong>
    ),
  },
  {
    pattern: /__([\s\S]+?)__/y,
    render: (match, key) => (
      <strong key={key} className="font-semibold text-foreground">
        {renderInline(match[1] ?? "", `${key}-b`)}
      </strong>
    ),
  },
  {
    pattern: /~~([\s\S]+?)~~/y,
    render: (match, key) => (
      <del key={key} className="text-muted-foreground line-through">
        {renderInline(match[1] ?? "", `${key}-s`)}
      </del>
    ),
  },
  {
    pattern: /\*([^\s*](?:[\s\S]*?[^\s*])?)\*/y,
    render: (match, key) => (
      <em key={key} className="italic">
        {renderInline(match[1] ?? "", `${key}-i`)}
      </em>
    ),
  },
  {
    pattern: /_([^\s_](?:[\s\S]*?[^\s_])?)_/y,
    render: (match, key) => (
      <em key={key} className="italic">
        {renderInline(match[1] ?? "", `${key}-i`)}
      </em>
    ),
  },
  {
    // A bare or angle-bracketed URL. Trailing punctuation is left out of the link.
    pattern: /<?(https?:\/\/[^\s<>()[\]]*[^\s<>()[\].,;:!?'"])>?/y,
    render: (match, key) => {
      const url = match[1] ?? "";
      const href = safeHref(url);
      return href === null ? renderBlockedLink(key, url) : renderLink(href, key, url);
    },
  },
];

/**
 * Turn one span of Markdown text into React nodes.
 *
 * The rule patterns are shared, mutable `RegExp` objects, which is safe only because
 * `lastIndex` is reassigned immediately before every `exec` — a rule's `render` may recurse
 * back into this function and clobber it in between.
 */
function renderInline(text: string, keyPrefix: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  let buffer = "";
  let position = 0;
  let counter = 0;

  const flush = (): void => {
    if (buffer !== "") {
      nodes.push(buffer);
      buffer = "";
    }
  };

  while (position < text.length) {
    let matched = false;
    for (const rule of INLINE_RULES) {
      rule.pattern.lastIndex = position;
      const match = rule.pattern.exec(text);
      if (match === null || match[0] === "") {
        continue;
      }
      flush();
      counter += 1;
      nodes.push(rule.render(match, `${keyPrefix}-${String(counter)}`));
      position += match[0].length;
      matched = true;
      break;
    }
    if (matched) {
      continue;
    }

    const character = text.charAt(position);
    // `\*` renders a literal asterisk. Checked after the rules so `\` + newline stays a break.
    if (character === "\\" && position + 1 < text.length) {
      buffer += text.charAt(position + 1);
      position += 2;
      continue;
    }
    buffer += character;
    position += 1;
  }

  flush();
  return nodes;
}

/* ========================================================================== */
/* Block rendering                                                            */
/* ========================================================================== */

const HEADING_CLASSES: Record<number, string> = {
  1: "mt-5 mb-2 text-base font-semibold tracking-tight text-foreground",
  2: "mt-5 mb-2 text-sm font-semibold tracking-tight text-foreground",
  3: "mt-4 mb-1.5 text-sm font-semibold text-foreground",
  4: "mt-3 mb-1 text-sm font-medium text-foreground",
  5: "mt-3 mb-1 text-xs font-semibold uppercase tracking-wide text-muted-foreground",
  6: "mt-3 mb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground",
};

const HEADING_TAGS = ["h1", "h2", "h3", "h4", "h5", "h6"] as const;

function renderBlocks(blocks: readonly Block[], keyPrefix: string): React.ReactNode[] {
  return blocks.map((block, index) => renderBlock(block, `${keyPrefix}-${String(index)}`));
}

function renderBlock(block: Block, key: string): React.ReactNode {
  switch (block.kind) {
    case "heading": {
      const level = Math.min(6, Math.max(1, block.level));
      const Tag = HEADING_TAGS[level - 1] ?? "h3";
      return (
        <Tag key={key} className={HEADING_CLASSES[level] ?? HEADING_CLASSES[3]}>
          {renderInline(block.text, key)}
        </Tag>
      );
    }

    case "paragraph":
      return (
        <p key={key} className="my-2 leading-relaxed text-foreground/90">
          {renderInline(block.text, key)}
        </p>
      );

    case "code":
      return (
        <div key={key} className="my-3">
          <CodeSnippet
            code={block.code}
            language={block.language}
            showLineNumbers={false}
            maxHeight={400}
            wrap={false}
          />
        </div>
      );

    case "list": {
      const items = block.items.map((itemBlocks, itemIndex) => {
        const itemKey = `${key}-li${String(itemIndex)}`;
        // A single-paragraph item renders its inline content directly, so a tight list does
        // not inherit paragraph margins and end up double-spaced.
        const only = itemBlocks.length === 1 ? itemBlocks[0] : undefined;
        const content =
          only !== undefined && only.kind === "paragraph"
            ? renderInline(only.text, itemKey)
            : renderBlocks(itemBlocks, itemKey);
        return (
          <li
            key={itemKey}
            className="leading-relaxed text-foreground/90 marker:text-muted-foreground [&>*:first-child]:mt-0 [&>*:last-child]:mb-0"
          >
            {content}
          </li>
        );
      });

      return block.ordered ? (
        <ol key={key} start={block.start} className="my-2 ml-5 list-decimal space-y-1">
          {items}
        </ol>
      ) : (
        <ul key={key} className="my-2 ml-4 list-disc space-y-1">
          {items}
        </ul>
      );
    }

    case "quote":
      return (
        <blockquote
          key={key}
          className="my-3 border-l-2 border-border pl-3 text-muted-foreground [&>*:first-child]:mt-0 [&>*:last-child]:mb-0"
        >
          {renderBlocks(block.blocks, key)}
        </blockquote>
      );

    case "table":
      return (
        // Wide tables scroll inside their own container; the page must never scroll sideways.
        <div key={key} className="my-3 overflow-x-auto rounded-md border border-border">
          <table className="w-full border-collapse text-xs">
            <thead>
              <tr className="bg-muted/40">
                {block.header.map((cell, cellIndex) => (
                  <th
                    key={`${key}-h${String(cellIndex)}`}
                    scope="col"
                    style={{ textAlign: block.align[cellIndex] ?? "left" }}
                    className="whitespace-nowrap border-b border-border px-2.5 py-1.5 font-medium text-muted-foreground"
                  >
                    {renderInline(cell, `${key}-h${String(cellIndex)}`)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, rowIndex) => (
                <tr
                  key={`${key}-r${String(rowIndex)}`}
                  className="border-b border-border/60 last:border-b-0"
                >
                  {row.map((cell, cellIndex) => (
                    <td
                      key={`${key}-r${String(rowIndex)}c${String(cellIndex)}`}
                      style={{ textAlign: block.align[cellIndex] ?? "left" }}
                      className="px-2.5 py-1.5 align-top text-foreground/90"
                    >
                      {renderInline(cell, `${key}-r${String(rowIndex)}c${String(cellIndex)}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );

    case "rule":
      return <hr key={key} className="my-4 border-border" />;
  }
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

const SIZE_CLASSES: Record<"xs" | "sm" | "base", string> = {
  xs: "text-xs",
  sm: "text-sm",
  base: "text-sm sm:text-[15px]",
};

export function Markdown({ content, size = "sm", emptyText, className }: MarkdownProps) {
  const blocks = React.useMemo<Block[]>(() => {
    const source = typeof content === "string" ? content : "";
    if (source.trim() === "") {
      return [];
    }
    return parseBlocks(source.replace(/\r\n|\r/g, "\n").split("\n"));
  }, [content]);

  if (blocks.length === 0) {
    if (emptyText === undefined) {
      return null;
    }
    return <p className={cn("text-sm text-muted-foreground", className)}>{emptyText}</p>;
  }

  return (
    <div
      className={cn(
        "break-words [&>*:first-child]:mt-0 [&>*:last-child]:mb-0",
        SIZE_CLASSES[size],
        className,
      )}
    >
      {renderBlocks(blocks, "md")}
    </div>
  );
}
Markdown.displayName = "Markdown";
