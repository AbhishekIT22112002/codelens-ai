import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * A single keyboard-key chip, e.g. the `⌘ K` hint on the command palette
 * trigger or the shortcut column of a keyboard-shortcut sheet.
 *
 * Purely presentational: the key is already announced by the control it labels,
 * so wrap groups in {@link KbdGroup} rather than adding aria to each chip.
 *
 * @example
 * <KbdGroup><Kbd>⌘</Kbd><Kbd>K</Kbd></KbdGroup>
 */
export const Kbd = React.forwardRef<HTMLElement, React.HTMLAttributes<HTMLElement>>(
  ({ className, ...props }, ref) => (
    <kbd
      ref={ref}
      className={cn(
        "inline-flex h-5 min-w-[1.25rem] select-none items-center justify-center rounded border border-border bg-muted px-1.5",
        "font-mono text-[10px] font-medium leading-none text-muted-foreground",
        className,
      )}
      {...props}
    />
  ),
);
Kbd.displayName = "Kbd";

/** Lays out a key sequence with consistent spacing. */
export const KbdGroup = React.forwardRef<HTMLSpanElement, React.HTMLAttributes<HTMLSpanElement>>(
  ({ className, ...props }, ref) => (
    <span ref={ref} className={cn("inline-flex items-center gap-1", className)} {...props} />
  ),
);
KbdGroup.displayName = "KbdGroup";
