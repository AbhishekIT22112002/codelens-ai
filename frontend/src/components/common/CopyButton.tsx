import * as React from "react";
import { Check, Copy } from "lucide-react";

import { Button, type ButtonProps } from "@/components/ui/button";
import { toast } from "@/components/ui/toast";
import { cn } from "@/lib/utils";

/**
 * Copy a string, and say so.
 *
 * The icon flipping to a tick *is* the confirmation — a toast for every copied SHA would be
 * noise in a tool where copying is constant. Screen readers get the same news through a live
 * region, since a swapped icon announces nothing. A genuine failure (no clipboard permission,
 * an insecure origin with no `execCommand`) does get a toast, because then nothing happened.
 *
 * The hover hint is a native `title`, not a Radix tooltip, so this works outside the app
 * shell — inside a code block, a login page, or a test.
 *
 * @example
 * <CopyButton value={pullRequest.head_sha} label="Copy commit SHA" />
 * <CopyButton value={finding.message} size="sm" variant="outline">Copy</CopyButton>
 */
export interface CopyButtonProps
  extends Omit<ButtonProps, "onClick" | "value" | "children" | "loading" | "asChild"> {
  /** The text to place on the clipboard. */
  value: string;
  /** Accessible name and hover hint. Default `"Copy to clipboard"`. */
  label?: string;
  /** Visible text beside the icon. Omit for an icon-only button. */
  children?: React.ReactNode;
  /** How long the tick stays, in ms. Default `1600`. */
  resetMs?: number;
  /** Runs after a successful copy. */
  onCopied?: (value: string) => void;
}

/**
 * Write to the clipboard, falling back for origins where the async API is unavailable.
 *
 * `navigator.clipboard` needs a secure context; a developer running the dashboard over plain
 * HTTP on a LAN address does not have one, and the hidden-textarea route still works there.
 */
async function writeToClipboard(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard !== undefined) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Permission denied or an insecure context — try the fallback below.
    }
  }

  if (typeof document === "undefined") {
    return false;
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.setAttribute("aria-hidden", "true");
  area.style.position = "fixed";
  area.style.top = "-9999px";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();

  let copied = false;
  try {
    // Deprecated, and still the only synchronous path on a non-secure origin.
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  } finally {
    document.body.removeChild(area);
  }
  return copied;
}

export const CopyButton = React.forwardRef<HTMLButtonElement, CopyButtonProps>(
  (
    {
      value,
      label = "Copy to clipboard",
      children,
      resetMs = 1600,
      onCopied,
      size,
      variant = "ghost",
      className,
      ...props
    },
    ref,
  ) => {
    const [copied, setCopied] = React.useState(false);
    const timerRef = React.useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

    // A copy near the end of a component's life must not set state after it unmounts.
    React.useEffect(
      () => () => {
        if (timerRef.current !== undefined) {
          clearTimeout(timerRef.current);
        }
      },
      [],
    );

    const handleClick = (): void => {
      void (async () => {
        const ok = await writeToClipboard(value);
        if (!ok) {
          toast.error("Could not copy to the clipboard.");
          return;
        }
        setCopied(true);
        onCopied?.(value);
        if (timerRef.current !== undefined) {
          clearTimeout(timerRef.current);
        }
        timerRef.current = setTimeout(() => {
          setCopied(false);
        }, resetMs);
      })();
    };

    const Icon = copied ? Check : Copy;
    const resolvedSize = size ?? (children === undefined ? "icon" : "sm");

    return (
      <>
        <Button
          ref={ref}
          type="button"
          variant={variant}
          size={resolvedSize}
          onClick={handleClick}
          aria-label={children === undefined ? label : undefined}
          title={label}
          className={cn(
            resolvedSize === "icon" && "size-7",
            copied && "text-risk-low",
            className,
          )}
          {...props}
        >
          <Icon aria-hidden="true" />
          {children}
        </Button>
        {/*
         * The icon swap is invisible to a screen reader, so the outcome is announced here
         * instead. Rendered outside the button so the button's own name never changes.
         */}
        <span aria-live="polite" className="sr-only">
          {copied ? "Copied to clipboard" : ""}
        </span>
      </>
    );
  },
);
CopyButton.displayName = "CopyButton";
