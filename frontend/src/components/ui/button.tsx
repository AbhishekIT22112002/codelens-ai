/* eslint-disable react-refresh/only-export-components -- the cva variant map is exported alongside the component by design, so other surfaces can reuse the exact styles. */
import * as React from "react";
import { Slot, Slottable } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { Loader2 } from "lucide-react";

import { cn } from "@/lib/utils";

/**
 * Button styles.
 *
 * Exported so that other surfaces (links styled as buttons, dropdown triggers,
 * pagination controls) can reuse the exact same geometry without re-declaring
 * it: `cn(buttonVariants({ variant: "ghost", size: "icon" }), className)`.
 */
export const buttonVariants = cva(
  [
    "inline-flex shrink-0 items-center justify-center gap-2 whitespace-nowrap rounded-md",
    "text-sm font-medium ring-offset-background transition-colors",
    "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
    "disabled:pointer-events-none disabled:opacity-50",
    "aria-disabled:pointer-events-none aria-disabled:opacity-50",
    "[&_svg]:pointer-events-none [&_svg]:size-4 [&_svg]:shrink-0",
  ],
  {
    variants: {
      variant: {
        default: "bg-primary text-primary-foreground shadow-sm hover:bg-primary/90",
        secondary: "bg-secondary text-secondary-foreground hover:bg-secondary/80",
        outline:
          "border border-border bg-transparent text-foreground hover:bg-accent hover:text-accent-foreground",
        ghost: "text-foreground hover:bg-accent hover:text-accent-foreground",
        link: "text-primary underline-offset-4 hover:underline",
        destructive: "bg-destructive text-destructive-foreground shadow-sm hover:bg-destructive/90",
      },
      size: {
        sm: "h-7 rounded-md px-2.5 text-xs",
        default: "h-9 px-3.5 py-2",
        lg: "h-10 rounded-md px-6",
        icon: "size-9",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  },
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>, VariantProps<typeof buttonVariants> {
  /**
   * Render the child element instead of a `<button>`, merging props onto it.
   * Use it to style a router `<Link>` as a button.
   */
  asChild?: boolean;
  /**
   * Show a spinner, mark the control busy and block interaction. The spinner is
   * injected as a sibling of `children`, so it also works with `asChild`.
   */
  loading?: boolean;
}

/**
 * The primary action control.
 *
 * Defaults to `type="button"` — an explicit `type="submit"` is required inside
 * forms, which avoids accidental submits from toolbar buttons.
 */
export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  (
    {
      className,
      variant,
      size,
      asChild = false,
      loading = false,
      disabled,
      type,
      children,
      ...props
    },
    ref,
  ) => {
    const Comp = asChild ? Slot : "button";
    const isDisabled = disabled === true || loading;
    // `disabled` / `type` are only valid on a real <button>; when `asChild` is
    // set the child may be an <a>, so we fall back to aria-disabled alone.
    const nativeProps: React.ButtonHTMLAttributes<HTMLButtonElement> = asChild
      ? {}
      : { type: type ?? "button", disabled: isDisabled };

    return (
      <Comp
        ref={ref}
        className={cn(buttonVariants({ variant, size }), className)}
        aria-disabled={isDisabled || undefined}
        aria-busy={loading || undefined}
        data-loading={loading ? "true" : undefined}
        {...nativeProps}
        {...props}
      >
        {loading ? <Loader2 aria-hidden="true" className="size-4 animate-spin" /> : null}
        <Slottable>{children}</Slottable>
      </Comp>
    );
  },
);
Button.displayName = "Button";
