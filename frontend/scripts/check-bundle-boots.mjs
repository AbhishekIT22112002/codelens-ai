/**
 * Does the built bundle actually boot?
 *
 * `npm run lint`, `npm run typecheck`, `npm run test` and `npm run build` can all pass on a
 * bundle that dies on the first line the browser evaluates. That is not hypothetical: this
 * project shipped one. `build.rollupOptions.output.manualChunks` had split React, Radix and
 * the catch-all vendor chunk into a three-way import cycle, so the first chunk to evaluate
 * saw `React` as `undefined` and threw
 *
 *     TypeError: Cannot read properties of undefined (reading 'forwardRef')
 *
 * inside `@radix-ui/react-slot`. Rollup does not warn about circular *chunk* imports and
 * `vite build` exits 0. Unit tests never see it either, because vitest imports the source
 * modules, not the chunked output. The only way to catch it is to evaluate the real built
 * entry — which is what this script does.
 *
 * It loads `dist/assets/index-*.js` in Node under a jsdom DOM and asserts that the app
 * mounted: `main.tsx` removes the `#app-boot` placeholder and renders into `#root`, so a
 * bundle that boots leaves no placeholder and a non-empty root.
 *
 * This is a smoke test for *module evaluation*, not a browser test. It deliberately does not
 * assert on rendered output: no API is running, so the app is expected to land on its login
 * route or an error state. Either is a pass. Only a throw, or a root that never got
 * populated, is a failure.
 *
 * Usage:  node scripts/check-bundle-boots.mjs        (run `vite build` first)
 * Exit:   0 the bundle boots · 1 it does not · 2 it could not be checked
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { JSDOM } from "jsdom";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

// Defaults to this checkout's own `dist/`. An explicit path lets you check an artifact built
// somewhere else — one pulled out of the web image with `docker cp`, or a CI `web-dist`
// download — which matters because the image bakes in a different `VITE_API_URL` and is
// therefore not byte-identical to a local build.
const ASSETS = process.argv[2]
  ? path.resolve(process.argv[2].replace(/[/\\]assets[/\\]?$/, ""), "assets")
  : path.join(ROOT, "dist", "assets");

function fail(message, code = 1) {
  console.error(`\nBUNDLE BOOT CHECK FAILED\n\n${message}\n`);
  process.exit(code);
}

if (!fs.existsSync(ASSETS)) {
  fail(`No build output at ${ASSETS}. Run \`npm run build\` first.`, 2);
}

const entry = fs.readdirSync(ASSETS).find((f) => /^index-.*\.js$/.test(f));
if (entry === undefined) {
  fail(`No index-*.js entry chunk in ${ASSETS}. Was the build interrupted?`, 2);
}

// A DOM shaped like the real index.html: the boot placeholder inside the mount point, so we
// can tell "mounted" from "never got there".
const dom = new JSDOM(
  '<!doctype html><html><head></head><body>' +
    '<div id="root"><div id="app-boot"><span>Loading CodeLens AI…</span></div></div>' +
    "</body></html>",
  { url: "http://localhost:5173/", pretendToBeVisual: true },
);

const { window: w } = dom;

// Mirror every browser global jsdom implements onto globalThis. An allowlist was the first
// attempt and it produced a false failure — Monaco reads `UIEvent` while initialising, which
// exists in any real browser but was simply missing from the list. Forwarding the whole
// window surface means a missing global can no longer be mistaken for a broken bundle.
// `globalThis` wins where it already has a value, so Node's own built-ins are left alone.
for (const key of Object.getOwnPropertyNames(w)) {
  if (key === "window" || key === "globalThis" || key === "self" || key === "top") continue;
  if (Object.prototype.hasOwnProperty.call(globalThis, key)) continue;
  let value;
  try {
    value = w[key];
  } catch {
    continue; // some jsdom accessors throw when read outside a real browsing context
  }
  if (value === undefined) continue;
  try {
    globalThis[key] = typeof value === "function" && !value.prototype ? value.bind(w) : value;
  } catch {
    // read-only or non-configurable on globalThis; harmless to skip
  }
}
globalThis.window ??= w;

// jsdom implements none of these, and a missing one throws during module init.
globalThis.matchMedia ??= (query) => ({
  matches: false,
  media: query,
  onchange: null,
  addEventListener() {},
  removeEventListener() {},
  addListener() {},
  removeListener() {},
  dispatchEvent: () => false,
});
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
globalThis.IntersectionObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords() {
    return [];
  }
};
globalThis.EventSource ??= class {
  close() {}
  addEventListener() {}
  removeEventListener() {}
};

const entryUrl = pathToFileURL(path.join(ASSETS, entry)).href;
console.log(`checking ${entry} …`);

try {
  await import(entryUrl);
} catch (error) {
  const stack = String(error?.stack ?? error)
    .split("\n")
    .slice(0, 12)
    .join("\n");
  fail(
    `The entry chunk threw while its modules were initialising, so the app never mounted.\n` +
      `In a browser this shows as the page sitting on "Loading CodeLens AI…" forever.\n\n` +
      `${stack}\n\n` +
      `A "reading '<something>' of undefined" here usually means manualChunks in\n` +
      `vite.config.ts put two chunks in an import cycle. See the comment on manualChunks.`,
  );
}

// React renders asynchronously under StrictMode; give it a turn or two to commit.
await new Promise((resolve) => setTimeout(resolve, 250));

const placeholder = w.document.getElementById("app-boot");
const rootHtml = w.document.getElementById("root")?.innerHTML ?? "";

if (placeholder !== null) {
  fail(
    'The bundle evaluated without throwing, but the "#app-boot" placeholder is still in the\n' +
      "document. main.tsx removes it before rendering, so it being present means the entry\n" +
      "returned early or main.tsx never ran.",
  );
}

if (rootHtml.trim() === "") {
  fail(
    "The bundle evaluated and removed the placeholder, but #root is empty — React mounted\n" +
      "nothing. Check App.tsx, app/providers.tsx and app/router.tsx.",
  );
}

console.log(`OK — bundle boots and mounted ${rootHtml.length} chars into #root.`);

// `pretendToBeVisual` starts a requestAnimationFrame loop, which keeps the event loop (and
// a handle on dist/) alive after this script logically finishes. Close it so the process
// exits promptly and a following `vite build` can replace dist/ on Windows.
w.close();
process.exit(0);
