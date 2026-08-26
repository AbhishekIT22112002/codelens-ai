import "@testing-library/jest-dom/vitest";

import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

/**
 * Global test environment for CodeLens AI.
 *
 * jsdom implements neither `ResizeObserver`, `IntersectionObserver`,
 * `matchMedia` nor the Pointer Capture API, all of which Radix UI, React Flow
 * and Recharts touch on mount. Without these polyfills component tests fail
 * with opaque `not a function` errors rather than real assertions.
 */

class ResizeObserverStub implements ResizeObserver {
  observe(): void {
    /* no-op: jsdom never lays out, so no entries are ever produced. */
  }

  unobserve(): void {
    /* no-op */
  }

  disconnect(): void {
    /* no-op */
  }
}

class IntersectionObserverStub implements IntersectionObserver {
  readonly root: Element | Document | null = null;
  readonly rootMargin: string = "0px";
  // Added to the DOM spec (and to TypeScript's lib) after this stub was written; the
  // interface requires it, so a stub that omits it no longer satisfies the contract.
  readonly scrollMargin: string = "0px";
  readonly thresholds: ReadonlyArray<number> = [0];

  observe(): void {
    /* no-op */
  }

  unobserve(): void {
    /* no-op */
  }

  disconnect(): void {
    /* no-op */
  }

  takeRecords(): IntersectionObserverEntry[] {
    return [];
  }
}

function createMatchMedia(query: string): MediaQueryList {
  return {
    matches: false,
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  } as unknown as MediaQueryList;
}

function installGlobals(): void {
  const globalScope = globalThis as typeof globalThis & {
    ResizeObserver?: typeof ResizeObserver;
    IntersectionObserver?: typeof IntersectionObserver;
  };

  if (globalScope.ResizeObserver === undefined) {
    globalScope.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver;
  }
  if (globalScope.IntersectionObserver === undefined) {
    globalScope.IntersectionObserver =
      IntersectionObserverStub as unknown as typeof IntersectionObserver;
  }

  if (typeof window === "undefined") {
    return;
  }

  if (typeof window.matchMedia !== "function") {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      configurable: true,
      value: vi.fn(createMatchMedia),
    });
  }

  if (typeof window.scrollTo !== "function") {
    Object.defineProperty(window, "scrollTo", {
      writable: true,
      configurable: true,
      value: vi.fn(),
    });
  }

  // Radix Select / DropdownMenu rely on these; jsdom ships none of them.
  const elementProto = window.Element.prototype as Element & {
    hasPointerCapture?: (pointerId: number) => boolean;
    setPointerCapture?: (pointerId: number) => void;
    releasePointerCapture?: (pointerId: number) => void;
    scrollIntoView?: () => void;
  };

  if (typeof elementProto.hasPointerCapture !== "function") {
    elementProto.hasPointerCapture = () => false;
  }
  if (typeof elementProto.setPointerCapture !== "function") {
    elementProto.setPointerCapture = () => undefined;
  }
  if (typeof elementProto.releasePointerCapture !== "function") {
    elementProto.releasePointerCapture = () => undefined;
  }
  if (typeof elementProto.scrollIntoView !== "function") {
    elementProto.scrollIntoView = () => undefined;
  }

  // React Flow measures the viewport before it will render any node.
  if (typeof window.DOMRect === "undefined") {
    Object.defineProperty(window, "DOMRect", {
      writable: true,
      configurable: true,
      value: class DOMRectStub {
        constructor(
          public x = 0,
          public y = 0,
          public width = 0,
          public height = 0,
        ) {}

        get top(): number {
          return this.y;
        }

        get left(): number {
          return this.x;
        }

        get right(): number {
          return this.x + this.width;
        }

        get bottom(): number {
          return this.y + this.height;
        }

        toJSON(): Record<string, number> {
          return {
            x: this.x,
            y: this.y,
            width: this.width,
            height: this.height,
          };
        }
      },
    });
  }
}

installGlobals();

afterEach(() => {
  cleanup();
});
