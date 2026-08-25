import * as TooltipPrimitive from "@radix-ui/react-tooltip";
import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * Hover/focus hint built on `@radix-ui/react-tooltip`.
 *
 * `TooltipProvider` must wrap the app once (the shell mounts it) so that the
 * open/close delays are shared: after the first tooltip opens, neighbouring
 * ones appear instantly, which is what makes dense toolbars feel calm.
 *
 * A tooltip is never the only source of an accessible name. Icon-only buttons
 * still need their own `aria-label`.
 *
 * @example
 * <Tooltip>
 *   <TooltipTrigger asChild>
 *     <Button size="icon" aria-label="Re-run analysis"><RefreshCw /></Button>
 *   </TooltipTrigger>
 *   <TooltipContent>Re-run analysis</TooltipContent>
 * </Tooltip>
 */
const TooltipProvider = TooltipPrimitive.Provider;

const Tooltip = TooltipPrimitive.Root;

const TooltipTrigger = TooltipPrimitive.Trigger;

const TooltipPortal = TooltipPrimitive.Portal;

const TooltipContent = React.forwardRef<
  React.ElementRef<typeof TooltipPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Content>
>(({ className, sideOffset = 6, collisionPadding = 8, ...props }, ref) => (
  <TooltipPrimitive.Portal>
    <TooltipPrimitive.Content
      ref={ref}
      sideOffset={sideOffset}
      collisionPadding={collisionPadding}
      className={cn(
        "z-50 max-w-xs overflow-hidden rounded-md border border-border bg-popover px-2.5 py-1.5",
        "text-xs leading-relaxed text-popover-foreground shadow-panel",
        "data-[state=delayed-open]:animate-in data-[state=instant-open]:animate-in",
        "data-[state=delayed-open]:fade-in-0 data-[state=instant-open]:fade-in-0",
        "data-[state=delayed-open]:zoom-in-95 data-[state=instant-open]:zoom-in-95",
        "data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95",
        "data-[side=bottom]:slide-in-from-top-1 data-[side=left]:slide-in-from-right-1",
        "data-[side=right]:slide-in-from-left-1 data-[side=top]:slide-in-from-bottom-1",
        className,
      )}
      {...props}
    />
  </TooltipPrimitive.Portal>
));
TooltipContent.displayName = TooltipPrimitive.Content.displayName;

const TooltipArrow = React.forwardRef<
  React.ElementRef<typeof TooltipPrimitive.Arrow>,
  React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Arrow>
>(({ className, ...props }, ref) => (
  <TooltipPrimitive.Arrow ref={ref} className={cn("fill-popover", className)} {...props} />
));
TooltipArrow.displayName = TooltipPrimitive.Arrow.displayName;

/** Props for {@link SimpleTooltip}. */
export interface SimpleTooltipProps
  extends Pick<
    React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Content>,
    "side" | "align" | "sideOffset"
  > {
  /** Hint text. When `undefined` the child renders untouched. */
  label?: React.ReactNode;
  /** Delay before the tooltip opens, in ms. */
  delayDuration?: number;
  /** The trigger. Must forward a ref and accept DOM props. */
  children: React.ReactNode;
  /** Extra classes for the content surface. */
  className?: string;
}

/**
 * One-liner form of the four-component composition, for the common case of
 * "label this icon button". Renders `children` unwrapped when `label` is empty
 * so callers do not need a conditional.
 */
function SimpleTooltip({
  label,
  children,
  delayDuration,
  className,
  ...contentProps
}: SimpleTooltipProps) {
  if (label === undefined || label === null || label === "") {
    return <>{children}</>;
  }
  return (
    <Tooltip delayDuration={delayDuration}>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent className={className} {...contentProps}>
        {label}
      </TooltipContent>
    </Tooltip>
  );
}
SimpleTooltip.displayName = "SimpleTooltip";

export {
  SimpleTooltip,
  Tooltip,
  TooltipArrow,
  TooltipContent,
  TooltipPortal,
  TooltipProvider,
  TooltipTrigger,
};
