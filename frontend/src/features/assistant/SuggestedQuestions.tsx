/* eslint-disable react-refresh/only-export-components -- the default question set is exported beside the component so a caller can extend it rather than fork it. */
/**
 * The empty state of a chat: what to ask.
 *
 * A blank prompt box is the worst first screen a retrieval tool can show. It gives no hint that
 * this assistant answers *structural* questions about a specific repository — where something
 * lives, what depends on what, what is risky, what is untested — rather than acting as a
 * general coding chatbot. So the empty state is a menu, and every entry is a question the
 * retrieval pipeline is actually good at: symbol search, vector search and graph traversal all
 * have something to contribute to each one.
 *
 * The questions are deliberately repository-agnostic. Nothing here interpolates a file name or
 * a symbol from the index: a suggestion that quoted a real symbol would be wrong the moment the
 * repository was re-indexed, and a wrong suggestion is worse than a generic one.
 *
 * @example
 * <SuggestedQuestions onSelect={(question) => void ask(question)} disabled={isPending} />
 */

import { GitFork, Layers, ShieldAlert, Sparkles, TestTube2, Waypoints } from "lucide-react";
import * as React from "react";

import { cn } from "@/lib/utils";

/* -------------------------------------------------------------------------- */
/* The questions                                                              */
/* -------------------------------------------------------------------------- */

/** One suggestion: the question asked verbatim, plus how to read it. */
export interface SuggestedQuestion {
  /** Sent to the assistant exactly as written. */
  readonly question: string;
  /** One line on why this question is worth asking here. */
  readonly hint: string;
  readonly icon: React.ComponentType<{ className?: string }>;
}

/**
 * The default menu.
 *
 * Ordered by how often a developer opening this page wants them: orientation first ("where is
 * X"), then risk, then architecture, then tests.
 */
export const DEFAULT_SUGGESTED_QUESTIONS: readonly SuggestedQuestion[] = [
  {
    question: "Where is authentication implemented?",
    hint: "Finds the modules, symbols and endpoints that handle identity.",
    icon: ShieldAlert,
  },
  {
    question: "What are the riskiest modules in this repository?",
    hint: "Ranks by complexity, churn and how much depends on them.",
    icon: Waypoints,
  },
  {
    question: "Which tests cover the payment flow?",
    hint: "Follows `tests` edges from the symbols on that path.",
    icon: TestTube2,
  },
  {
    question: "How does a request flow from the API layer to the database?",
    hint: "Walks the call graph from the route handlers inward.",
    icon: GitFork,
  },
  {
    question: "What would break if I changed the core data model?",
    hint: "Blast radius: direct and indirect dependents, endpoints, tests.",
    icon: Layers,
  },
  {
    question: "Which parts of this codebase have no test coverage?",
    hint: "Symbols with no linked test, ordered by how central they are.",
    icon: TestTube2,
  },
];

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link SuggestedQuestions}. */
export interface SuggestedQuestionsProps {
  /** Called with the question text, verbatim. */
  onSelect: (question: string) => void;
  /** Override the menu. Defaults to {@link DEFAULT_SUGGESTED_QUESTIONS}. */
  questions?: readonly SuggestedQuestion[];
  /** Block selection — e.g. while an answer is already in flight. */
  disabled?: boolean;
  /** Heading above the grid. Pass `null` for none. */
  title?: string | null;
  /** Sentence under the heading. Pass `null` for none. */
  description?: string | null;
  className?: string;
}

export function SuggestedQuestions({
  onSelect,
  questions = DEFAULT_SUGGESTED_QUESTIONS,
  disabled = false,
  title = "Ask about this repository",
  description = "Answers are grounded in the indexed code, and every one lists the files and lines it came from.",
  className,
}: SuggestedQuestionsProps): React.JSX.Element {
  return (
    <div className={cn("mx-auto w-full max-w-3xl space-y-4 px-1 py-6", className)}>
      {title === null && description === null ? null : (
        <div className="space-y-1.5">
          {title === null ? null : (
            <h2 className="flex items-center gap-2 text-base font-medium tracking-tight text-foreground">
              <span
                aria-hidden="true"
                className="flex size-6 items-center justify-center rounded-md border border-primary/30 bg-primary/10 text-primary"
              >
                <Sparkles className="size-3.5" />
              </span>
              {title}
            </h2>
          )}
          {description === null ? null : (
            <p className="text-sm leading-relaxed text-muted-foreground">{description}</p>
          )}
        </div>
      )}

      <ul className="grid gap-2 sm:grid-cols-2">
        {questions.map((entry) => {
          const Icon = entry.icon;
          return (
            <li key={entry.question}>
              <button
                type="button"
                disabled={disabled}
                onClick={() => {
                  onSelect(entry.question);
                }}
                className={cn(
                  "group flex h-full w-full items-start gap-2.5 rounded-lg border border-border bg-card p-3 text-left transition-colors",
                  "hover:border-primary/40 hover:bg-accent",
                  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background",
                  "disabled:pointer-events-none disabled:opacity-50",
                )}
              >
                <Icon
                  aria-hidden="true"
                  className="mt-0.5 size-4 shrink-0 text-muted-foreground transition-colors group-hover:text-primary"
                />
                <span className="min-w-0 space-y-0.5">
                  <span className="block text-sm font-medium leading-snug text-foreground">
                    {entry.question}
                  </span>
                  <span className="block text-xs leading-relaxed text-muted-foreground">
                    {entry.hint}
                  </span>
                </span>
              </button>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
SuggestedQuestions.displayName = "SuggestedQuestions";

export default SuggestedQuestions;
