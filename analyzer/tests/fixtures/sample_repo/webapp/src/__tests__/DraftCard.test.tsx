/** Component specs for `DraftCard`. */

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { DraftCard, formatWeight } from "../components/DraftCard";

describe("DraftCard", () => {
  it("renders the draft identifier", () => {
    render(<DraftCard draft={{ id: "d-1", weightKg: 12, distanceKm: 4 }} />);
    expect(screen.getByText("d-1")).toBeTruthy();
  });

  it("formats the weight", () => {
    expect(formatWeight(12)).toBe("12.0 kg");
  });
});
