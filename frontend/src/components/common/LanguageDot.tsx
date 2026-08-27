import * as React from "react";

import {
  LANGUAGES,
  LANGUAGE_COLORS,
  LANGUAGE_LABELS,
  type LanguageValue,
} from "@/lib/constants";
import { cn } from "@/lib/utils";

/**
 * GitHub's language dot, with an optional label.
 *
 * ## Why this one component holds literal colours
 *
 * `LANGUAGE_COLORS` in `@/lib/constants` are the linguist hex values — `#3572A5` for Python,
 * `#F1E05A` for JavaScript. They are **identity**, not theme: a developer recognises the
 * TypeScript blue at a glance, and a language whose colour shifted between light and dark
 * mode would lose exactly that. So these stay literal, and this is the only component in the
 * project that paints from a hex value rather than a semantic token.
 *
 * Everything else about the component *is* tokenised: the label uses `text-muted-foreground`,
 * and the dot gets a faint ring so a pale colour (JavaScript's yellow) still reads on a light
 * background.
 *
 * @example
 * <LanguageDot language={repository.primary_language} showLabel />
 * <LanguageDot language={file.language} size={6} />
 */
export interface LanguageDotProps extends Omit<React.HTMLAttributes<HTMLSpanElement>, "children"> {
  /** `Language` value from the API. Unknown or missing values fall back to `unknown`. */
  language?: string | null;
  /** Dot diameter: `sm` (6px), `md` (8px), `lg` (10px), or an exact pixel size. Default `md`. */
  size?: "sm" | "md" | "lg" | number;
  /** Render the human label beside the dot. Default `false`. */
  showLabel?: boolean;
  /** Override the label text. */
  label?: string;
}

const NAMED_SIZES = { sm: 6, md: 8, lg: 10 } as const;

/**
 * Narrow an arbitrary API string to a known language.
 *
 * Case-insensitively, which is load-bearing rather than defensive: `LANGUAGES` is
 * lowercase (`javascript`), while `repositories.primary_language` carries GitHub's own
 * capitalisation (`JavaScript`). An exact match therefore missed on every repository
 * and every card rendered "Unknown" despite the data being correct.
 */
function toLanguage(language: string | null | undefined): LanguageValue {
  const normalised = (language ?? "").trim().toLowerCase();
  return (LANGUAGES as readonly string[]).includes(normalised)
    ? (normalised as LanguageValue)
    : "unknown";
}

/**
 * Display text for a language value.
 *
 * GitHub reports languages this project has no grammar for -- PHP, Go, Groovy, Ruby.
 * Those are not "unknown": the repository's language is known perfectly well, it just
 * is not one CodeLens parses. Showing the real name is both truthful and more useful
 * than collapsing every one of them to the same word; only a genuinely absent value
 * falls back to "Unknown".
 */
function toLabel(language: string | null | undefined, resolved: LanguageValue): string {
  if (resolved !== "unknown") {
    return LANGUAGE_LABELS[resolved];
  }
  const raw = (language ?? "").trim();
  return raw === "" ? LANGUAGE_LABELS.unknown : raw;
}

export const LanguageDot = React.forwardRef<HTMLSpanElement, LanguageDotProps>(
  ({ language, size = "md", showLabel = false, label, className, ...props }, ref) => {
    const resolved = toLanguage(language);
    const text = label ?? toLabel(language, resolved);
    const diameter = typeof size === "number" ? Math.max(4, size) : NAMED_SIZES[size];

    const dot = (
      <span
        // When there is no visible label, the dot is the only carrier of the meaning.
        role={showLabel ? undefined : "img"}
        aria-label={showLabel ? undefined : text}
        aria-hidden={showLabel ? "true" : undefined}
        className="inline-block shrink-0 rounded-full ring-1 ring-inset ring-foreground/15"
        style={{
          width: diameter,
          height: diameter,
          backgroundColor: LANGUAGE_COLORS[resolved],
        }}
      />
    );

    if (!showLabel) {
      return (
        <span ref={ref} className={cn("inline-flex items-center", className)} {...props}>
          {dot}
        </span>
      );
    }

    return (
      <span
        ref={ref}
        className={cn("inline-flex min-w-0 items-center gap-1.5 text-xs", className)}
        {...props}
      >
        {dot}
        <span className="truncate text-muted-foreground">{text}</span>
      </span>
    );
  },
);
LanguageDot.displayName = "LanguageDot";
