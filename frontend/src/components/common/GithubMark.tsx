import { type LucideProps } from "lucide-react";
import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * The GitHub mark, as a local inline SVG.
 *
 * ## Why this file exists
 *
 * `lucide-react` carried a `Github` icon until v1, which removed **every** brand icon —
 * there are 6098 exports in the current release and not one logo among them. CodeLens is a
 * GitHub App: "Continue with GitHub", the installation banner and the repository cards all
 * need the actual mark, because substituting a generic `GitBranch` glyph on a sign-in button
 * makes it read as decoration rather than as the provider you are about to authenticate
 * with. So the mark lives here instead of in a dependency.
 *
 * The path is GitHub's published mark. It is used only to identify GitHub as the provider
 * being linked to and to label the integration, which is what GitHub's logo guidance
 * permits; it is not altered, recoloured beyond `currentColor`, or presented as CodeLens
 * branding.
 *
 * ## Why `forwardRef` and `LucideProps`
 *
 * Six components in this codebase type an icon slot as `LucideIcon`
 * (`Section`, `EmptyState`, `ErrorState`, `StatCard`, `Sidebar`, `CommandPalette`).
 * Taking `LucideProps` and forwarding a ref makes this structurally *a lucide icon*, so it
 * drops into any of those slots with no widening of their prop types — which is the whole
 * point of keeping the shape identical rather than inventing a second icon contract.
 */
export const GithubMark = React.forwardRef<SVGSVGElement, LucideProps>(function GithubMark(
  { className, size = "1em", ...props },
  ref,
) {
  return (
    <svg
      ref={ref}
      role="img"
      aria-hidden={props["aria-label"] === undefined ? true : undefined}
      viewBox="0 0 16 16"
      width={size}
      height={size}
      fill="currentColor"
      className={cn("shrink-0", className)}
      {...props}
    >
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A7.995 7.995 0 0 0 16 8c0-4.42-3.58-8-8-8Z" />
    </svg>
  );
});
