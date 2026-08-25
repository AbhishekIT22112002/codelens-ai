import * as React from "react";
import { Check, Minus } from "lucide-react";

import { cn } from "@/lib/utils";

export interface CheckboxProps extends Omit<React.InputHTMLAttributes<HTMLInputElement>, "type"> {
  /**
   * Render the mixed state (a dash) — for a "select all" header whose rows are
   * only partly selected. Sets the DOM `indeterminate` property, so assistive
   * tech reports `aria-checked="mixed"` without any extra wiring.
   */
  indeterminate?: boolean;
  /** Convenience callback receiving the new checked state; fires after `onChange`. */
  onCheckedChange?: (checked: boolean) => void;
  /** Classes for the box itself. `className` styles the wrapper (layout, size). */
  inputClassName?: string;
}

/**
 * Checkbox for filter panels and bulk selection.
 *
 * Built on a real `<input type="checkbox">` rather than a Radix primitive
 * (`@radix-ui/react-checkbox` is not a dependency of this app): it keeps native
 * form submission, the indeterminate property and keyboard behaviour for free.
 *
 * The wrapper carries `className` so layout utilities behave as expected
 * (`<Checkbox className="mt-0.5" />`); the input fills it and takes
 * `inputClassName`.
 */
export const Checkbox = React.forwardRef<HTMLInputElement, CheckboxProps>(
  (
    {
      className,
      inputClassName,
      indeterminate = false,
      onCheckedChange,
      onChange,
      disabled,
      ...props
    },
    forwardedRef,
  ) => {
    const innerRef = React.useRef<HTMLInputElement | null>(null);

    const setRef = React.useCallback(
      (node: HTMLInputElement | null) => {
        innerRef.current = node;
        if (typeof forwardedRef === "function") {
          forwardedRef(node);
        } else if (forwardedRef !== null && forwardedRef !== undefined) {
          (forwardedRef as React.MutableRefObject<HTMLInputElement | null>).current = node;
        }
      },
      [forwardedRef],
    );

    // `indeterminate` exists only as a DOM property, never as an attribute.
    React.useEffect(() => {
      const node = innerRef.current;
      if (node !== null) {
        node.indeterminate = indeterminate;
      }
    }, [indeterminate]);

    const handleChange = (event: React.ChangeEvent<HTMLInputElement>): void => {
      onChange?.(event);
      onCheckedChange?.(event.currentTarget.checked);
    };

    return (
      <span
        className={cn(
          "relative inline-flex size-4 shrink-0 items-center justify-center",
          "has-[:disabled]:cursor-not-allowed has-[:disabled]:opacity-50",
          className,
        )}
      >
        <input
          ref={setRef}
          type="checkbox"
          disabled={disabled}
          onChange={handleChange}
          className={cn(
            "peer absolute inset-0 m-0 size-full cursor-pointer appearance-none rounded-sm border border-input bg-background shadow-sm transition-colors",
            "checked:border-primary checked:bg-primary indeterminate:border-primary indeterminate:bg-primary",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background",
            "disabled:cursor-not-allowed",
            inputClassName,
          )}
          {...props}
        />
        {/* Both marks are centred on top of the box; `indeterminate` sorts after
            `checked` in Tailwind's variant order, so mixed state wins. */}
        <Check
          aria-hidden="true"
          strokeWidth={3}
          className="pointer-events-none absolute inset-0 m-auto size-3 text-primary-foreground opacity-0 transition-opacity peer-checked:opacity-100 peer-indeterminate:opacity-0"
        />
        <Minus
          aria-hidden="true"
          strokeWidth={3}
          className="pointer-events-none absolute inset-0 m-auto size-3 text-primary-foreground opacity-0 transition-opacity peer-indeterminate:opacity-100"
        />
      </span>
    );
  },
);
Checkbox.displayName = "Checkbox";
