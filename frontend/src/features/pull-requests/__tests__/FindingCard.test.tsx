/**
 * `features/pull-requests/FindingCard` — the trust surface.
 *
 * A review bot is believed or ignored on the strength of its citations, so what this card
 * *shows* is the product. These tests assert the three things a reviewer relies on:
 *
 * - the **evidence** strings are rendered verbatim, and an empty evidence list says so out
 *   loud rather than hiding the gap;
 * - the **confidence** is shown against the publishing gate it had to clear;
 * - the body **collapses**, so a findings list stays scannable and expanding one finding does
 *   not expand the rest.
 */

import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import {
  FindingCard,
  PUBLISH_CONFIDENCE_THRESHOLD,
  suppressionReason,
  wasPostedToGitHub,
} from "@/features/pull-requests/FindingCard";
import { makeFinding, makePullRequest, FIXTURE_IDS } from "@/test/mocks";
import { renderWithProviders } from "@/test/utils";

const pullRequest = makePullRequest();

/** The always-visible title button that opens and closes the body. */
function trigger(): HTMLElement {
  return screen.getByRole("button", { expanded: false });
}

describe("FindingCard — collapsing", () => {
  it("starts collapsed, showing only the header and a clamped message", () => {
    const finding = makeFinding();
    renderWithProviders(<FindingCard finding={finding} />);

    expect(screen.getByText(finding.title)).toBeInTheDocument();
    expect(trigger()).toHaveAttribute("aria-expanded", "false");
    // The evidence section belongs to the body, which has not been opened.
    expect(screen.queryByText(/^Evidence/)).not.toBeInTheDocument();
  });

  it("reveals the evidence and the confidence meter when opened, and hides them again", async () => {
    const user = userEvent.setup();
    renderWithProviders(<FindingCard finding={makeFinding()} />);

    await user.click(trigger());

    const expanded = screen.getByRole("button", { expanded: true });
    expect(expanded).toBeInTheDocument();
    expect(screen.getByText(/^Evidence/)).toBeInTheDocument();
    expect(screen.getByText("Confidence")).toBeInTheDocument();

    await user.click(expanded);
    expect(screen.getByRole("button", { expanded: false })).toBeInTheDocument();
  });

  it("honours defaultOpen for the one finding a page wants expanded", () => {
    renderWithProviders(<FindingCard finding={makeFinding()} defaultOpen />);

    expect(screen.getByRole("button", { expanded: true })).toBeInTheDocument();
    expect(screen.getByText(/^Evidence/)).toBeInTheDocument();
  });
});

describe("FindingCard — evidence", () => {
  it("lists every evidence string verbatim, with its count", () => {
    const finding = makeFinding({
      evidence: [
        "src/services/voyage.py:88 calls calculate_draft(tolerance=0.5)",
        "signature: calculate_draft(cargo, vessel)",
      ],
    });
    renderWithProviders(<FindingCard finding={finding} defaultOpen />);

    expect(screen.getByText("Evidence (2)")).toBeInTheDocument();
    for (const item of finding.evidence ?? []) {
      expect(screen.getByText(item)).toBeInTheDocument();
    }
  });

  it("says a finding cited no evidence rather than hiding the section", () => {
    // Exactly the finding a reviewer should distrust, so the card must not look complete.
    renderWithProviders(<FindingCard finding={makeFinding({ evidence: [] })} defaultOpen />);

    expect(screen.getByText("Evidence (0)")).toBeInTheDocument();
    expect(screen.getByText(/cited no evidence/i)).toBeInTheDocument();
  });

  it("renders the suggested action and suggested tests when present", () => {
    const finding = makeFinding({
      suggested_action: "Stop passing `tolerance` from finalize_voyage.",
      suggested_tests: ["tests/services/test_voyage.py::test_new_signature"],
    });
    renderWithProviders(<FindingCard finding={finding} defaultOpen />);

    expect(screen.getByText("Suggested action")).toBeInTheDocument();
    expect(
      screen.getByText("Stop passing `tolerance` from finalize_voyage."),
    ).toBeInTheDocument();
    expect(screen.getByText("Suggested tests")).toBeInTheDocument();
    expect(
      screen.getByText("tests/services/test_voyage.py::test_new_signature"),
    ).toBeInTheDocument();
  });

  it("omits the suggested-action panel when the server sent nothing", () => {
    renderWithProviders(
      <FindingCard
        finding={makeFinding({ suggested_action: null, suggested_tests: [] })}
        defaultOpen
      />,
    );

    expect(screen.queryByText("Suggested action")).not.toBeInTheDocument();
    expect(screen.queryByText("Suggested tests")).not.toBeInTheDocument();
  });
});

describe("FindingCard — confidence", () => {
  it("shows the confidence against the gate it had to clear", () => {
    renderWithProviders(<FindingCard finding={makeFinding({ confidence: 0.92 })} defaultOpen />);

    // The percentage appears twice — once on the severity chip, once on the meter — so the
    // meter's own row is what this asserts on.
    const gate = screen.getByText(/\/ 70% to post/);
    expect(gate.parentElement).toHaveTextContent("92%");

    const meter = screen.getByRole("progressbar", {
      name: /Confidence 92%, publishing threshold 70%/,
    });
    expect(meter).toHaveAttribute("aria-valuenow", "92");
  });

  it("reads a missing confidence as zero rather than crashing", () => {
    renderWithProviders(
      <FindingCard finding={makeFinding({ confidence: undefined })} defaultOpen />,
    );

    expect(screen.getByText("0%")).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "0");
  });

  it("accepts a caller-supplied threshold", () => {
    renderWithProviders(
      <FindingCard
        finding={makeFinding({ confidence: 0.55 })}
        confidenceThreshold={0.5}
        defaultOpen
      />,
    );

    expect(screen.getByText(/\/ 50% to post/)).toBeInTheDocument();
  });
});

describe("FindingCard — provenance and links", () => {
  it("labels the severity, category and producing subsystem", () => {
    renderWithProviders(
      <FindingCard
        finding={makeFinding({
          severity: "critical",
          category: "breaking_change",
          source: "graph_analysis",
          rule_id: "ruff:F401",
        })}
      />,
    );

    expect(screen.getByText("Breaking change")).toBeInTheDocument();
    expect(screen.getByText("Dependency graph")).toBeInTheDocument();
    expect(screen.getByText("ruff:F401")).toBeInTheDocument();
  });

  it("links file:line into the code explorer when the repository is known", () => {
    const finding = makeFinding({ file_path: "src/services/draft.py", line: 142 });
    renderWithProviders(
      <FindingCard finding={finding} repositoryId={FIXTURE_IDS.repository} />,
    );

    const link = screen.getByRole("link", { name: /src\/services\/draft\.py:142/ });
    expect(link).toHaveAttribute(
      "href",
      `/repositories/${FIXTURE_IDS.repository}/code?path=src%2Fservices%2Fdraft.py&line=142&symbol=${FIXTURE_IDS.symbol}`,
    );
  });

  it("renders the location as inert text without a repository id", () => {
    renderWithProviders(<FindingCard finding={makeFinding()} />);

    expect(
      screen.queryByRole("link", { name: /src\/services\/draft\.py/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("src/services/draft.py:142")).toBeInTheDocument();
  });

  it("links to the posted GitHub review comment when both halves are known", () => {
    renderWithProviders(
      <FindingCard
        finding={makeFinding({ github_comment_id: 1_744_902_113 })}
        pullRequestHtmlUrl={pullRequest.html_url}
      />,
    );

    expect(screen.getByRole("link", { name: /View on GitHub/ })).toHaveAttribute(
      "href",
      `${pullRequest.html_url}#discussion_r1744902113`,
    );
  });

  it("omits the GitHub link for a finding that was never posted", () => {
    renderWithProviders(
      <FindingCard
        finding={makeFinding({ github_comment_id: null })}
        pullRequestHtmlUrl={pullRequest.html_url}
      />,
    );

    expect(screen.queryByRole("link", { name: /View on GitHub/ })).not.toBeInTheDocument();
  });
});

describe("FindingCard — suppression", () => {
  it("explains why a suppressed finding never reached the PR", () => {
    renderWithProviders(
      <FindingCard finding={makeFinding({ status: "suppressed", confidence: 0.41 })} suppressed />,
    );

    expect(screen.getByText("Confidence below the publishing threshold.")).toBeInTheDocument();
  });

  it("says nothing about suppression for a published finding", () => {
    const { container } = renderWithProviders(<FindingCard finding={makeFinding()} />);

    expect(within(container).queryByText(/publishing threshold/)).not.toBeInTheDocument();
  });
});

describe("wasPostedToGitHub / suppressionReason — the ADR-0009 gate", () => {
  it("trusts an explicit status once the publisher has run", () => {
    expect(wasPostedToGitHub(makeFinding({ status: "published", confidence: 0.1 }))).toBe(true);
    expect(wasPostedToGitHub(makeFinding({ status: "resolved", confidence: 0.1 }))).toBe(true);
    expect(wasPostedToGitHub(makeFinding({ status: "suppressed", confidence: 0.99 }))).toBe(false);
  });

  it("judges a pending finding against the gate the publisher will apply", () => {
    const pending = { status: "pending" } as const;
    expect(
      wasPostedToGitHub(makeFinding({ ...pending, confidence: 0.9, severity: "high" })),
    ).toBe(true);
    // Below the confidence gate.
    expect(
      wasPostedToGitHub(makeFinding({ ...pending, confidence: 0.5, severity: "high" })),
    ).toBe(false);
    // Above the confidence gate but below the minimum published severity.
    expect(
      wasPostedToGitHub(makeFinding({ ...pending, confidence: 0.99, severity: "low" })),
    ).toBe(false);
    // Exactly at the gate clears it.
    expect(
      wasPostedToGitHub(
        makeFinding({ ...pending, confidence: PUBLISH_CONFIDENCE_THRESHOLD, severity: "medium" }),
      ),
    ).toBe(true);
  });

  it("names the decidable reasons and stays vague about the rest", () => {
    expect(suppressionReason(makeFinding({ confidence: 0.2 }))).toBe(
      "Confidence below the publishing threshold.",
    );
    expect(suppressionReason(makeFinding({ confidence: 0.95, severity: "info" }))).toBe(
      "Below the minimum severity published as an inline comment.",
    );
    expect(
      suppressionReason(makeFinding({ confidence: 0.95, severity: "high", evidence: [] })),
    ).toBe("The finding cited no evidence.");
    // Line scope, duplicates and the comment cap leave no trace on the row.
    expect(suppressionReason(makeFinding({ confidence: 0.95, severity: "high" }))).toBe(
      "Filtered before publishing — the exact stage is not recorded on the finding.",
    );
  });
});
