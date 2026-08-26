/**
 * `components/common/RiskBadge` — the chip that must never disagree with GitHub.
 *
 * Two rules carry the weight here and both are asserted directly:
 *
 * 1. **The API's `risk_level` wins.** The frontend never re-scores anything; it only falls
 *    back to `riskLevelFromScore` when the server sent no level. A badge derived from the
 *    score while the server said something else would contradict the check run on the PR.
 * 2. **No score is not "Low".** `risk_score` and `risk_level` are both nullable until an
 *    analysis has run, and rendering a green "Low" for an unanalysed PR would read as a pass.
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { RiskBadge } from "@/components/common/RiskBadge";
import { RISK_COLORS, RISK_LEVELS } from "@/lib/constants";

describe("RiskBadge", () => {
  it("renders the canonical label and tint for every risk level", () => {
    for (const level of RISK_LEVELS) {
      const { container, unmount } = render(<RiskBadge level={level} />);
      const badge = container.firstElementChild;

      expect(badge).not.toBeNull();
      expect(badge).toHaveTextContent(RISK_COLORS[level].label);
      // The full badge class string from `lib/constants`, so the chip and the charts agree.
      for (const className of RISK_COLORS[level].badge.split(" ")) {
        expect(badge).toHaveClass(className);
      }
      unmount();
    }
  });

  it("shows the score beside the label when one is given", () => {
    const { container } = render(<RiskBadge level="high" score={76} />);

    expect(container.firstElementChild).toHaveTextContent("High");
    expect(container.firstElementChild).toHaveTextContent("76");
    // Announced as a rating, not a bare number.
    expect(screen.getByText("Risk:")).toBeInTheDocument();
    expect(screen.getByText("out of 100")).toBeInTheDocument();
  });

  it("hides the score when showScore is false", () => {
    const { container } = render(<RiskBadge level="high" score={76} showScore={false} />);

    expect(container).toHaveTextContent("High");
    expect(container).not.toHaveTextContent("76");
  });

  it("keeps the API's level even when the score would classify differently", () => {
    // 12 would classify as "low"; the server said "critical", so "critical" is what shows.
    render(<RiskBadge level="critical" score={12} />);

    expect(screen.getByText("Critical")).toBeInTheDocument();
    expect(screen.queryByText("Low")).not.toBeInTheDocument();
  });

  it("derives the level from the score only when the API sent none", () => {
    const { container: low } = render(<RiskBadge score={30} />);
    expect(low).toHaveTextContent("Low");

    const { container: medium } = render(<RiskBadge score={31} />);
    expect(medium).toHaveTextContent("Medium");

    const { container: critical } = render(<RiskBadge score={81} />);
    expect(critical).toHaveTextContent("Critical");
    expect(critical.firstElementChild).toHaveClass("text-risk-critical");
  });

  it("says the PR is not scored rather than implying a pass", () => {
    const { container } = render(<RiskBadge level={null} score={null} />);
    const badge = container.firstElementChild;

    expect(badge).toHaveTextContent("Not scored");
    expect(badge).toHaveClass("text-muted-foreground");
    expect(badge).not.toHaveClass("text-risk-low");
  });

  it("accepts a custom unscored label", () => {
    render(<RiskBadge unscoredLabel="Analysis pending" />);
    expect(screen.getByText("Analysis pending")).toBeInTheDocument();
  });

  it("treats a non-finite score as no score at all", () => {
    const { container } = render(<RiskBadge score={Number.NaN} />);
    expect(container).toHaveTextContent("Not scored");
  });

  it("degrades an unrecognised level from a newer API to the low ramp", () => {
    // Forward compatibility: an unstyled chip would be worse than a wrong-but-legible one.
    const { container } = render(<RiskBadge level="catastrophic" />);
    expect(container).toHaveTextContent("Low");
    expect(container.firstElementChild).toHaveClass("text-risk-low");
  });

  it("renders the status dot only when asked, and scales it with the badge", () => {
    const { container: plain } = render(<RiskBadge level="high" />);
    expect(plain.querySelector(".rounded-full")).toBeNull();

    const { container: dotted } = render(<RiskBadge level="high" showDot size="sm" />);
    const dot = dotted.querySelector(".rounded-full");
    expect(dot).not.toBeNull();
    expect(dot).toHaveClass("bg-risk-high", "size-1");
    expect(dot).toHaveAttribute("aria-hidden", "true");
  });

  it("applies the size scale and forwards extra props", () => {
    const { container } = render(
      <RiskBadge level="medium" size="lg" className="ml-2" data-testid="risk" />,
    );
    const badge = container.firstElementChild;

    expect(badge).toHaveClass("text-sm", "ml-2");
    expect(badge).toHaveAttribute("data-testid", "risk");
  });

  it("formats a score through lib/format rather than string concatenation", () => {
    render(<RiskBadge level="critical" score={1234} />);
    expect(screen.getByText("1,234")).toBeInTheDocument();
  });
});
