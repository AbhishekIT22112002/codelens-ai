/* eslint-disable react-refresh/only-export-components -- the cva variant map is exported alongside the component by design, so other surfaces can reuse the exact styles. */
import * as React from "react";
import * as AvatarPrimitive from "@radix-ui/react-avatar";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils";

/** Avatar sizes. `xs`/`sm` are for inline rows, `default` for lists, `lg` for headers. */
export const avatarVariants = cva(
  "relative flex shrink-0 overflow-hidden rounded-full border border-border bg-muted",
  {
    variants: {
      size: {
        xs: "size-5 text-[10px]",
        sm: "size-6 text-[10px]",
        default: "size-8 text-xs",
        lg: "size-10 text-sm",
      },
    },
    defaultVariants: {
      size: "default",
    },
  },
);

export interface AvatarProps
  extends
    React.ComponentPropsWithoutRef<typeof AvatarPrimitive.Root>,
    VariantProps<typeof avatarVariants> {}

/**
 * GitHub-style user avatar.
 *
 * Compose it as `<Avatar><AvatarImage src={user.avatar_url} alt="" /><AvatarFallback>AB</AvatarFallback></Avatar>`.
 * Give the image an empty `alt` when the username is already rendered next to
 * it, so screen readers do not read the name twice.
 */
export const Avatar = React.forwardRef<React.ElementRef<typeof AvatarPrimitive.Root>, AvatarProps>(
  ({ className, size, ...props }, ref) => (
    <AvatarPrimitive.Root
      ref={ref}
      className={cn(avatarVariants({ size }), className)}
      {...props}
    />
  ),
);
Avatar.displayName = "Avatar";

export const AvatarImage = React.forwardRef<
  React.ElementRef<typeof AvatarPrimitive.Image>,
  React.ComponentPropsWithoutRef<typeof AvatarPrimitive.Image>
>(({ className, ...props }, ref) => (
  <AvatarPrimitive.Image ref={ref} className={cn("size-full object-cover", className)} {...props} />
));
AvatarImage.displayName = "AvatarImage";

/** Shown while the image loads and whenever it fails — usually 1–2 initials. */
export const AvatarFallback = React.forwardRef<
  React.ElementRef<typeof AvatarPrimitive.Fallback>,
  React.ComponentPropsWithoutRef<typeof AvatarPrimitive.Fallback>
>(({ className, ...props }, ref) => (
  <AvatarPrimitive.Fallback
    ref={ref}
    className={cn(
      "flex size-full items-center justify-center bg-muted font-medium uppercase text-muted-foreground",
      className,
    )}
    {...props}
  />
));
AvatarFallback.displayName = "AvatarFallback";
