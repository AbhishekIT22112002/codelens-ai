import * as React from "react";
import { Toaster as SonnerToaster, toast, type ToasterProps } from "sonner";

import { cn } from "@/lib/utils";

/**
 * Toast notifications — a thin themed wrapper around `sonner`.
 *
 * Mount `<Toaster />` once in the app shell, then fire notifications from
 * anywhere with the re-exported `toast` helper:
 *
 * @example
 * toast.success("Analysis queued");
 * toast.error("Could not reach GitHub", { description: err.message });
 * toast.info("Re-using the cached index");
 * const id = toast.loading("Re-running analysis…");
 * toast.success("Analysis complete", { id });
 *
 * `toast.promise`, `toast.warning`, `toast.dismiss` and `toast.custom` come
 * from `sonner` unchanged.
 */

/** Subscribe to `class` changes on `<html>`, which is where the theme lives. */
function subscribeToThemeClass(onStoreChange: () => void): () => void {
  if (typeof MutationObserver === "undefined" || typeof document === "undefined") {
    return () => undefined;
  }
  const observer = new MutationObserver(onStoreChange);
  observer.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["class"],
  });
  return () => {
    observer.disconnect();
  };
}

function readThemeClass(): "light" | "dark" {
  if (typeof document === "undefined") {
    return "dark";
  }
  return document.documentElement.classList.contains("dark") ? "dark" : "light";
}

/**
 * Resolve the active theme from the `dark` class Tailwind switches on.
 *
 * Deliberately DOM-driven rather than store-driven: the toast layer has no
 * business knowing which store owns the theme, and this stays correct however
 * the class gets toggled (user preference, system change, the FOUC script).
 */
function useDocumentTheme(): "light" | "dark" {
  return React.useSyncExternalStore(subscribeToThemeClass, readThemeClass, () => "dark");
}

/**
 * Toast viewport. Mount exactly once, near the root of the app shell.
 *
 * Every surface class is prefixed with `group-[.toaster]` so it outranks the
 * stylesheet `sonner` injects at runtime; without that the default white card
 * wins in dark mode.
 */
function Toaster({
  className,
  theme,
  toastOptions,
  position = "bottom-right",
  closeButton = true,
  gap = 8,
  offset = 16,
  ...props
}: ToasterProps) {
  const documentTheme = useDocumentTheme();

  return (
    <SonnerToaster
      theme={theme ?? documentTheme}
      className={cn("toaster group", className)}
      position={position}
      closeButton={closeButton}
      gap={gap}
      offset={offset}
      toastOptions={{
        ...toastOptions,
        classNames: {
          toast: cn(
            "group toast",
            "group-[.toaster]:items-start group-[.toaster]:gap-3",
            "group-[.toaster]:rounded-lg group-[.toaster]:border group-[.toaster]:border-border",
            "group-[.toaster]:bg-popover group-[.toaster]:text-popover-foreground",
            "group-[.toaster]:shadow-panel group-[.toaster]:text-sm",
          ),
          title: "group-[.toast]:text-sm group-[.toast]:font-medium group-[.toast]:leading-tight",
          description: "group-[.toast]:text-sm group-[.toast]:text-muted-foreground",
          actionButton: cn(
            "group-[.toast]:rounded-md group-[.toast]:bg-primary",
            "group-[.toast]:text-primary-foreground group-[.toast]:text-xs group-[.toast]:font-medium",
          ),
          cancelButton: cn(
            "group-[.toast]:rounded-md group-[.toast]:bg-muted",
            "group-[.toast]:text-muted-foreground group-[.toast]:text-xs group-[.toast]:font-medium",
          ),
          closeButton: cn(
            "group-[.toast]:border-border group-[.toast]:bg-popover",
            "group-[.toast]:text-muted-foreground hover:group-[.toast]:text-foreground",
          ),
          icon: "group-[.toast]:shrink-0",
          success: "group-[.toaster]:[&_[data-icon]]:text-risk-low",
          error: "group-[.toaster]:[&_[data-icon]]:text-destructive",
          warning: "group-[.toaster]:[&_[data-icon]]:text-risk-medium",
          info: "group-[.toaster]:[&_[data-icon]]:text-severity-info",
          loading: "group-[.toaster]:[&_[data-icon]]:text-muted-foreground",
          ...toastOptions?.classNames,
        },
      }}
      {...props}
    />
  );
}
Toaster.displayName = "Toaster";

export { Toaster, toast };
export type { ToasterProps };
