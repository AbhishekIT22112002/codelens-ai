/**
 * Browser entry point.
 *
 * Two stylesheets are imported here rather than in the components that need them, because
 * both must be in the document before any component that depends on them mounts:
 *
 * - `./index.css` — Tailwind's layers plus the design tokens. First, so that everything
 *   after it can override it.
 * - `@xyflow/react/dist/style.css` — React Flow v12 ships unstyled otherwise, and a graph
 *   rendered without it is a pile of unpositioned divs. `index.css` re-themes the library's
 *   `--xy-*` variables in its `@layer components`, so this import has to come after it or
 *   the defaults win.
 *
 * The `#app-boot` placeholder in `index.html` paints a "loading" state before the bundle
 * arrives. `createRoot().render()` replaces the container's children, but it is removed
 * explicitly first so that a hydration warning or an early render error cannot leave the
 * two overlapping.
 */

import * as React from "react";
import { createRoot } from "react-dom/client";

import { App } from "@/App";

import "./index.css";
import "@xyflow/react/dist/style.css";

const container = document.getElementById("root");

if (container === null) {
  throw new Error('CodeLens could not start: no element with id "root" in the document.');
}

document.getElementById("app-boot")?.remove();

createRoot(container).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
