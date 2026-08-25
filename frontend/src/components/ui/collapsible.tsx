import * as CollapsiblePrimitive from "@radix-ui/react-collapsible";
import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * Single show/hide region built on `@radix-ui/react-collapsible`.
 *
 * The unstyled sibling of `Accordion`: use it for one-off disclosures such as
 * a diff hunk, a stack trace, or the raw JSON behind a finding. The animated
 * `CollapsibleContent` uses the `collapsible-down` / `collapsible-up`
 * keyframes from `tailwind.config.js`, which read
 * `--radix-collapsible-content-height`.
 *
 * @example
 * <Collapsible>
 *   <CollapsibleTrigger asChild><Button variant="ghost" size="sm">Evidence</Button></CollapsibleTrigger>
 *   <CollapsibleContent><CodeSnippet …/></CollapsibleContent>
 * </Collapsible>
 */
const Collapsible = CollapsiblePrimitive.Root;

const CollapsibleTrigger = CollapsiblePrimitive.CollapsibleTrigger;

/** Props for {@link CollapsibleContent}. */
export interface CollapsibleContentProps
  extends React.ComponentPropsWithoutRef<typeof CollapsiblePrimitive.CollapsibleContent> {
  /**
   * Animate the height transition. Defaults to `true`. Turn it off for content
   * whose height is unknown until after paint (Monaco, React Flow), where the
   * measured-height animation would flash.
   */
  animated?: boolean;
}

const CollapsibleContent = React.forwardRef<
  React.ElementRef<typeof CollapsiblePrimitive.CollapsibleContent>,
  CollapsibleContentProps
>(({ className, animated = true, ...props }, ref) => (
  <CollapsiblePrimitive.CollapsibleContent
    ref={ref}
    className={cn(
      animated &&
        "overflow-hidden data-[state=closed]:animate-collapsible-up data-[state=open]:animate-collapsible-down",
      className,
    )}
    {...props}
  />
));
CollapsibleContent.displayName = CollapsiblePrimitive.CollapsibleContent.displayName;

export { Collapsible, CollapsibleContent, CollapsibleTrigger };
