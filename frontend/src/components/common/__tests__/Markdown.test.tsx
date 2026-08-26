/**
 * `components/common/Markdown` — the untrusted-input renderer.
 *
 * Everything this component renders is model output, and some of it quotes code that came from
 * an untrusted pull request. A prompt-injected model can emit whatever it likes, so the first
 * group of tests is not about Markdown at all: it is about **nothing in the source becoming
 * markup**. `<script>` must survive as visible text, `javascript:` must not become an `href`,
 * and an image must not cause the browser to fetch a remote host.
 *
 * The rest covers the two block types that actually carry weight in an assistant answer —
 * fenced code and GFM tables — because a broken table is where the model's "3 callers, 2
 * updated" comparison lives.
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Markdown } from "@/components/common/Markdown";

describe("Markdown — untrusted input", () => {
  it("escapes a <script> tag into visible text instead of executing it", () => {
    const { container } = render(
      <Markdown content={'Before\n\n<script>window.__pwned = true;</script>\n\nAfter'} />,
    );

    // No element was created…
    expect(container.querySelector("script")).toBeNull();
    // …and the source is still readable on the page, tag and all.
    expect(container.textContent).toContain("<script>window.__pwned = true;</script>");
    expect(
      (globalThis as typeof globalThis & { __pwned?: boolean }).__pwned,
    ).toBeUndefined();
  });

  it("escapes inline HTML rather than parsing it", () => {
    const { container } = render(
      <Markdown content={'<img src=x onerror="window.__pwned = true">'} />,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain('<img src=x onerror="window.__pwned = true">');
  });

  it("refuses a javascript: link target and keeps the label visible", () => {
    const { container } = render(<Markdown content="[click me](javascript:alert(1))" />);

    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("click me")).toBeInTheDocument();
    expect(screen.getByTitle("Link removed: unsupported URL scheme.")).toBeInTheDocument();
  });

  it("refuses a data: link target", () => {
    const { container } = render(
      <Markdown content="[report](data:text/html;base64,PHNjcmlwdD4=)" />,
    );

    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("report")).toBeInTheDocument();
  });

  it("renders a Markdown image as a link, never as an <img>", () => {
    // A dashboard must not fetch an arbitrary host because a model wrote a URL: that leaks
    // the reader's IP and the fact they opened this PR.
    const { container } = render(
      <Markdown content="![architecture](https://tracker.example.com/pixel.png)" />,
    );

    expect(container.querySelector("img")).toBeNull();
    const link = screen.getByRole("link", { name: "architecture" });
    expect(link).toHaveAttribute("href", "https://tracker.example.com/pixel.png");
  });

  it("allows http, mailto and relative targets, opening only external ones in a new tab", () => {
    render(
      <Markdown
        content={
          "[docs](https://example.com/a) and [mail](mailto:dev@example.com) and [local](/repositories)"
        }
      />,
    );

    const external = screen.getByRole("link", { name: "docs" });
    expect(external).toHaveAttribute("target", "_blank");
    expect(external).toHaveAttribute("rel", expect.stringContaining("noopener"));

    expect(screen.getByRole("link", { name: "mail" })).toHaveAttribute(
      "href",
      "mailto:dev@example.com",
    );

    const internal = screen.getByRole("link", { name: "local" });
    expect(internal).toHaveAttribute("href", "/repositories");
    expect(internal).not.toHaveAttribute("target");
  });
});

describe("Markdown — code fences", () => {
  it("renders a fenced block through CodeSnippet, preserving the source verbatim", () => {
    const source = [
      "Here is the handler:",
      "",
      "```python",
      "def calculate_draft(cargo, vessel):",
      "    return cargo.weight / vessel.area",
      "```",
    ].join("\n");

    const { container } = render(<Markdown content={source} />);

    const block = container.querySelector("pre");
    expect(block).not.toBeNull();
    expect(block?.textContent).toContain("def calculate_draft(cargo, vessel):");
    expect(block?.textContent).toContain("return cargo.weight / vessel.area");
    // CodeSnippet's header contributes the copy control, so every block is copyable.
    expect(screen.getByRole("button", { name: "Copy code" })).toBeInTheDocument();
  });

  it("does not interpret Markdown inside a fence", () => {
    const source = ["```", "**not bold** and <script>x</script>", "```"].join("\n");
    const { container } = render(<Markdown content={source} />);

    expect(container.querySelector("strong")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(container.textContent).toContain("**not bold** and <script>x</script>");
  });

  it("closes an unterminated fence at the end of the document", () => {
    const { container } = render(<Markdown content={"```ts\nconst a = 1;"} />);

    expect(container.querySelector("pre")?.textContent).toContain("const a = 1;");
  });
});

describe("Markdown — tables", () => {
  it("renders a GFM pipe table with header scope and every row", () => {
    const source = [
      "| Caller | Updated | Line |",
      "| --- | :-: | ---: |",
      "| `finalize_voyage` | no | 88 |",
      "| `post_draft` | yes | 31 |",
    ].join("\n");

    render(<Markdown content={source} />);

    const table = screen.getByRole("table");
    expect(table).toBeInTheDocument();

    const headers = screen.getAllByRole("columnheader");
    expect(headers.map((cell) => cell.textContent)).toEqual(["Caller", "Updated", "Line"]);
    expect(headers[0]).toHaveAttribute("scope", "col");

    // Header row plus two body rows.
    expect(screen.getAllByRole("row")).toHaveLength(3);
    expect(screen.getByText("finalize_voyage")).toBeInTheDocument();
    expect(screen.getByText("post_draft")).toBeInTheDocument();

    // Delimiter alignment reaches the cells.
    expect(headers[1]).toHaveStyle({ textAlign: "center" });
    expect(headers[2]).toHaveStyle({ textAlign: "right" });
  });

  it("keeps a wide table inside its own horizontal scroller", () => {
    // The page body must never scroll sideways; the table's wrapper does instead.
    const { container } = render(
      <Markdown content={"| a | b |\n| --- | --- |\n| 1 | 2 |"} />,
    );

    const wrapper = container.querySelector("table")?.parentElement;
    expect(wrapper?.className).toContain("overflow-x-auto");
  });
});

describe("Markdown — the rest of the block model", () => {
  it("renders headings, emphasis, inline code, lists and quotes", () => {
    const source = [
      "## Risk",
      "",
      "`calculate_draft` is **breaking** and *urgent*.",
      "",
      "- three callers",
      "- two updated",
      "",
      "> Treat it as a lead.",
    ].join("\n");

    const { container } = render(<Markdown content={source} />);

    expect(screen.getByRole("heading", { level: 2, name: "Risk" })).toBeInTheDocument();
    expect(container.querySelector("code")?.textContent).toBe("calculate_draft");
    expect(container.querySelector("strong")?.textContent).toBe("breaking");
    expect(container.querySelector("em")?.textContent).toBe("urgent");
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(container.querySelector("blockquote")?.textContent).toContain("Treat it as a lead.");
  });

  it("renders an ordered list starting at the number given", () => {
    const { container } = render(<Markdown content={"3. third\n4. fourth"} />);

    const list = container.querySelector("ol");
    expect(list).toHaveAttribute("start", "3");
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
  });

  it("renders nothing at all for blank content unless emptyText is given", () => {
    // Braces, not a bare JSX string: `content="\n"` would pass the two literal characters
    // `\` and `n`, which is real content and would render a paragraph.
    const { container } = render(<Markdown content={"   \n  "} />);
    expect(container).toBeEmptyDOMElement();

    render(<Markdown content={null} emptyText="No summary yet." />);
    expect(screen.getByText("No summary yet.")).toBeInTheDocument();
  });
});
