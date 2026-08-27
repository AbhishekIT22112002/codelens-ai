/**
 * Per-page help: the ? button in the top bar, or the `?` key.
 *
 * Mounted once in `AppShell`, so every page gets it without opting in. What it shows is
 * chosen from the current route by {@link helpForPath}; a page with no entry simply says
 * so rather than rendering an empty panel.
 *
 * ## Why `?` and not Ctrl+H or F1
 *
 * Ctrl+H is Chrome's history shortcut and Cmd+H hides the window on macOS -- taking
 * either means the app fights the browser and the OS for a key the user already has a
 * meaning for. F1 is captured by Windows and by screen readers.
 *
 * A bare `?` is the convention GitHub, Gmail and Linear all use for exactly this, it
 * collides with nothing, and it is discoverable because it is the character people
 * already press when they want help. It is ignored while typing, so it never eats a
 * question mark in a search box or the assistant.
 */

import { HelpCircle } from "lucide-react";
import * as React from "react";
import { useLocation } from "react-router-dom";

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Kbd } from "@/components/ui/kbd";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import { helpForPath } from "@/lib/help-content";

export interface HelpDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/** True when focus is somewhere that a bare keystroke belongs to. */
function isTyping(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false;
  }
  const tag = target.tagName;
  return (
    tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable
  );
}

/**
 * Bind the `?` key to a toggle.
 *
 * Exported so `AppShell` owns the open state and the dialog stays a controlled
 * component, which keeps it testable without simulating key events.
 */
export function useHelpShortcut(toggle: () => void): void {
  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      // A bare "?" only. With a modifier it belongs to the browser or the OS.
      if (event.key !== "?" || event.metaKey || event.ctrlKey || event.altKey) {
        return;
      }
      if (isTyping(event.target)) {
        return;
      }
      event.preventDefault();
      toggle();
    };

    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [toggle]);
}

export function HelpDialog({ open, onOpenChange }: HelpDialogProps): React.JSX.Element {
  const location = useLocation();
  const topic = helpForPath(location.pathname);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <HelpCircle className="size-4 text-muted-foreground" aria-hidden="true" />
            {topic === null ? "How to read this page" : topic.title}
          </DialogTitle>
          <DialogDescription>
            {topic === null
              ? "There is no guide for this page yet."
              : topic.summary}
          </DialogDescription>
        </DialogHeader>

        {topic === null ? null : (
          <ScrollArea className="max-h-[60vh] pr-3">
            <dl className="space-y-4">
              {topic.entries.map((entry) => (
                <div key={entry.term}>
                  <dt className="text-sm font-medium text-foreground">{entry.term}</dt>
                  <dd className="mt-1 text-sm leading-relaxed text-muted-foreground">
                    {entry.body}
                  </dd>
                </div>
              ))}
            </dl>

            {topic.caveats === undefined || topic.caveats.length === 0 ? null : (
              <>
                <Separator className="my-4" />
                <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                  Worth knowing
                </p>
                <ul className="mt-2 space-y-1.5">
                  {topic.caveats.map((caveat) => (
                    <li
                      key={caveat}
                      className="text-sm leading-relaxed text-muted-foreground before:mr-2 before:content-['—']"
                    >
                      {caveat}
                    </li>
                  ))}
                </ul>
              </>
            )}
          </ScrollArea>
        )}

        <p className="text-xs text-muted-foreground">
          Press <Kbd>?</Kbd> on any page to open this.
        </p>
      </DialogContent>
    </Dialog>
  );
}
