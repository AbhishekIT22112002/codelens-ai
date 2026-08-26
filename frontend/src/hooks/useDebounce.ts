/**
 * Debouncing — the difference between search-as-you-type and a denial-of-service on your
 * own API.
 *
 * Two shapes, because two things need debouncing:
 *
 * - {@link useDebounce} trails a **value**. Feed it a controlled input's state and hand the
 *   result to a query key, so the input stays instant while the request waits for the
 *   typist to pause. This is the one the command palette and every filter box wants.
 * - {@link useDebouncedCallback} trails a **call**, for the cases where there is no value
 *   to watch — a resize handler, a scroll-position write, an autosave.
 *
 * The default delay is `SEARCH_DEBOUNCE_MS` (250 ms): long enough to swallow a burst of
 * keystrokes, short enough that the results feel like they are keeping up.
 *
 * @example
 * const [term, setTerm] = React.useState("");
 * const debouncedTerm = useDebounce(term);
 * const { data } = useQuery({
 *   queryKey: queryKeys.search(repoId, { q: debouncedTerm }),
 *   queryFn: () => api.search.search(repoId, { q: debouncedTerm }),
 *   enabled: debouncedTerm.length >= 2,
 * });
 */

import * as React from "react";

import { SEARCH_DEBOUNCE_MS } from "@/lib/constants";

/**
 * The value, `delayMs` after it last changed.
 *
 * The first render returns `value` itself rather than a placeholder, so a view that opens
 * with a pre-filled query does not sit empty for a quarter of a second. Passing `0` (or a
 * negative delay) still defers by one tick, which is enough to coalesce a burst of
 * synchronous updates.
 *
 * @param value - The live value, typically controlled input state.
 * @param delayMs - Quiet period before the value is published.
 */
export function useDebounce<T>(value: T, delayMs: number = SEARCH_DEBOUNCE_MS): T {
  const [debounced, setDebounced] = React.useState<T>(value);

  React.useEffect(() => {
    const timer = window.setTimeout(
      () => {
        setDebounced(value);
      },
      Math.max(0, delayMs),
    );
    return () => {
      window.clearTimeout(timer);
    };
  }, [value, delayMs]);

  return debounced;
}

/** A debounced function, with manual control over the pending call. */
export interface DebouncedCallback<Args extends unknown[]> {
  /** Schedule the call, replacing any call still pending. */
  (...args: Args): void;
  /** Drop the pending call. Called automatically on unmount. */
  cancel: () => void;
  /** Run the pending call now, if there is one. */
  flush: () => void;
  /** Whether a call is waiting. */
  pending: () => boolean;
}

/**
 * A debounced wrapper around `callback`.
 *
 * The latest `callback` is always the one invoked — it is held in a ref — so the returned
 * function is stable for the life of the component and safe to pass to a memoised child or
 * list in an effect's dependency array without rescheduling anything.
 *
 * @param callback - What to run once the calls stop.
 * @param delayMs - Quiet period before running it.
 */
export function useDebouncedCallback<Args extends unknown[]>(
  callback: (...args: Args) => void,
  delayMs: number = SEARCH_DEBOUNCE_MS,
): DebouncedCallback<Args> {
  const callbackRef = React.useRef(callback);
  const delayRef = React.useRef(delayMs);
  const timerRef = React.useRef<number | null>(null);
  const argsRef = React.useRef<Args | null>(null);

  // Assigned during render rather than in an effect so a call fired from an event handler
  // in the same commit uses the current closure, not the previous one.
  callbackRef.current = callback;
  delayRef.current = delayMs;

  const debounced = React.useMemo<DebouncedCallback<Args>>(() => {
    const clear = (): void => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };

    const run = (...args: Args): void => {
      clear();
      argsRef.current = args;
      timerRef.current = window.setTimeout(
        () => {
          timerRef.current = null;
          const pendingArgs = argsRef.current;
          argsRef.current = null;
          if (pendingArgs !== null) {
            callbackRef.current(...pendingArgs);
          }
        },
        Math.max(0, delayRef.current),
      );
    };

    const wrapped = run as DebouncedCallback<Args>;

    wrapped.cancel = (): void => {
      clear();
      argsRef.current = null;
    };

    wrapped.flush = (): void => {
      const pendingArgs = argsRef.current;
      clear();
      argsRef.current = null;
      if (pendingArgs !== null) {
        callbackRef.current(...pendingArgs);
      }
    };

    wrapped.pending = (): boolean => timerRef.current !== null;

    return wrapped;
  }, []);

  React.useEffect(() => debounced.cancel, [debounced]);

  return debounced;
}

export default useDebounce;
