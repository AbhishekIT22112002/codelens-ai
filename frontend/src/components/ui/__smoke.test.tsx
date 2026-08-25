import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as React from "react";
import { describe, expect, it, vi } from "vitest";

import { Alert, AlertDescription, AlertTitle } from "./alert";
import { Avatar, AvatarFallback } from "./avatar";
import { Badge } from "./badge";
import { Button } from "./button";
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "./card";
import { Checkbox } from "./checkbox";
import { Input } from "./input";
import { Kbd, KbdGroup } from "./kbd";
import { Label } from "./label";
import { Progress } from "./progress";
import { Separator } from "./separator";
import { Skeleton, SkeletonCard, SkeletonText } from "./skeleton";
import { Switch } from "./switch";
import { Textarea } from "./textarea";

describe("Button", () => {
  it("defaults to type=button and fires onClick", async () => {
    const onClick = vi.fn();
    render(<Button onClick={onClick}>Analyse</Button>);
    const button = screen.getByRole("button", { name: "Analyse" });
    expect(button).toHaveAttribute("type", "button");
    await userEvent.click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it("blocks interaction and announces busy while loading", async () => {
    const onClick = vi.fn();
    render(
      <Button loading onClick={onClick}>
        Analyse
      </Button>,
    );
    const button = screen.getByRole("button", { name: "Analyse" });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(button.querySelector("svg")).not.toBeNull();
    await userEvent.click(button);
    expect(onClick).not.toHaveBeenCalled();
  });

  it("renders the child element with asChild, keeping the spinner", () => {
    render(
      <Button asChild loading variant="outline" size="sm">
        <a href="/repositories">Open</a>
      </Button>,
    );
    const link = screen.getByRole("link", { name: "Open" });
    expect(link).toHaveAttribute("aria-disabled", "true");
    expect(link.querySelector("svg")).not.toBeNull();
    expect(link).toHaveTextContent("Open");
  });
});

describe("Progress", () => {
  it("clamps the value and translates the indicator", () => {
    render(<Progress value={150} aria-label="Analysis progress" />);
    const bar = screen.getByRole("progressbar", { name: "Analysis progress" });
    const indicator = bar.firstElementChild as HTMLElement | null;
    expect(bar).toHaveAttribute("aria-valuenow", "100");
    expect(indicator?.style.transform).toBe("translateX(-0%)");
  });

  it("tints the indicator with the colour prop", () => {
    render(<Progress value={40} color="hsl(var(--risk-high))" aria-label="Risk" />);
    const indicator = screen.getByRole("progressbar").firstElementChild as HTMLElement | null;
    expect(indicator?.style.transform).toBe("translateX(-60%)");
    expect(indicator?.style.backgroundColor).toBe("hsl(var(--risk-high))");
  });

  it("falls back to the indeterminate state for a null value", () => {
    render(<Progress value={null} aria-label="Queued" />);
    const bar = screen.getByRole("progressbar", { name: "Queued" });
    expect(bar).not.toHaveAttribute("aria-valuenow");
    expect(bar.firstElementChild?.className).toContain("shimmer");
  });
});

describe("Checkbox", () => {
  it("reports the new state through onCheckedChange", async () => {
    const onCheckedChange = vi.fn();
    render(<Checkbox aria-label="Only critical" onCheckedChange={onCheckedChange} />);
    const box = screen.getByRole("checkbox", { name: "Only critical" });
    await userEvent.click(box);
    expect(onCheckedChange).toHaveBeenCalledWith(true);
    expect(box).toBeChecked();
  });

  it("sets the DOM indeterminate property", () => {
    render(<Checkbox indeterminate aria-label="Select all" />);
    const box = screen.getByRole("checkbox", { name: "Select all" }) as HTMLInputElement;
    expect(box.indeterminate).toBe(true);
  });

  it("forwards its ref to the input", () => {
    const ref = React.createRef<HTMLInputElement>();
    render(<Checkbox ref={ref} aria-label="Ref" />);
    expect(ref.current).toBeInstanceOf(HTMLInputElement);
  });
});

describe("Switch", () => {
  it("toggles", async () => {
    const onCheckedChange = vi.fn();
    render(<Switch aria-label="Auto analyse" onCheckedChange={onCheckedChange} />);
    await userEvent.click(screen.getByRole("switch", { name: "Auto analyse" }));
    expect(onCheckedChange).toHaveBeenCalledWith(true);
  });
});

describe("Skeletons", () => {
  it("renders the requested number of lines under a status role", () => {
    const { container } = render(<SkeletonText lines={4} />);
    expect(screen.getByRole("status", { name: "Loading" })).toBeInTheDocument();
    expect(container.querySelectorAll(".shimmer")).toHaveLength(4);
  });

  it("renders a card placeholder with media and body lines", () => {
    const { container } = render(<SkeletonCard media lines={2} label="Loading repositories" />);
    expect(screen.getByRole("status", { name: "Loading repositories" })).toBeInTheDocument();
    expect(container.querySelectorAll(".shimmer")).toHaveLength(5);
  });

  it("clamps a zero line count to one", () => {
    const { container } = render(<SkeletonText lines={0} />);
    expect(container.querySelectorAll(".shimmer")).toHaveLength(1);
  });

  it("hides bare skeletons from assistive tech", () => {
    const { container } = render(<Skeleton className="h-8 w-24" />);
    expect(container.firstElementChild).toHaveAttribute("aria-hidden", "true");
  });
});

describe("Composition", () => {
  it("renders a card, alert, badge, avatar, label, inputs and separators", () => {
    render(
      <Card>
        <CardHeader>
          <CardTitle>codelens/api</CardTitle>
          <CardDescription>Risk overview</CardDescription>
        </CardHeader>
        <CardContent>
          <Alert variant="warning">
            <AlertTitle>Degraded</AlertTitle>
            <AlertDescription>Static analysis was skipped.</AlertDescription>
          </Alert>
          <Badge variant="success">Low</Badge>
          <Avatar size="sm">
            <AvatarFallback>AB</AvatarFallback>
          </Avatar>
          <Separator className="my-2" />
          <Label htmlFor="q" required>
            Query
          </Label>
          <Input id="q" invalid placeholder="Search symbols" />
          <Textarea aria-label="Notes" invalid />
          <KbdGroup>
            <Kbd>⌘</Kbd>
            <Kbd>K</Kbd>
          </KbdGroup>
        </CardContent>
        <CardFooter>
          <Button variant="ghost" size="sm">
            Dismiss
          </Button>
        </CardFooter>
      </Card>,
    );

    expect(screen.getByRole("heading", { name: "codelens/api" })).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Degraded");
    expect(screen.getByText("AB")).toBeInTheDocument();
    expect(screen.getByLabelText(/Query/)).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText("Notes")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
  });
});
