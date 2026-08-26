/// <reference types="node" />
import { fileURLToPath, URL } from "node:url";

import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type UserConfig } from "vite";
import type { ViteUserConfig } from "vitest/config";

/**
 * Vitest's inline options.
 *
 * `vitest@2.1.x` still depends on `vite@^5`, so npm installs a second, nested
 * Vite. Importing `defineConfig` from `vitest/config` would therefore type this
 * file against Vite 5 while `@vitejs/plugin-react` is typed against Vite 6,
 * producing a bogus plugin type error. Taking only the `test` option type from
 * Vitest and everything else from Vite keeps both halves correct.
 */
type TestConfig = NonNullable<ViteUserConfig["test"]>;

/**
 * Resolve the npm package name that a Rollup module id belongs to.
 *
 * Handles scoped packages and pnpm's `node_modules/.pnpm/<pkg>@<version>/node_modules/<pkg>`
 * layout by always looking at the *last* `node_modules/` segment of the id.
 */
function packageNameFromId(id: string): string | undefined {
  const normalized = id.replace(/\\/g, "/");
  const marker = "node_modules/";
  const index = normalized.lastIndexOf(marker);
  if (index === -1) {
    return undefined;
  }
  const segments = normalized.slice(index + marker.length).split("/");
  const first = segments[0];
  if (first === undefined || first === "") {
    return undefined;
  }
  if (first.startsWith("@")) {
    const second = segments[1];
    return second === undefined ? first : `${first}/${second}`;
  }
  return first;
}

/**
 * Split the three heavy, route-local libraries into their own chunks so the initial
 * dashboard payload stays small: Monaco, React Flow and Recharts are each needed on only
 * a couple of routes, and all three are reached exclusively through `React.lazy` pages.
 *
 * ## Everything else goes in ONE chunk, on purpose
 *
 * An earlier version of this function also split `vendor-react` (react, react-dom,
 * react-router), `vendor-radix` (`@radix-ui/*`) and `vendor-query` out of the catch-all.
 * That shipped a bundle that **could not boot**: the built app died on
 * `Cannot read properties of undefined (reading 'forwardRef')` inside
 * `@radix-ui/react-slot`, and the page never got past its loading placeholder.
 *
 * The cause was a three-way cycle *between the chunks*:
 *
 *   vendor-react  -> vendor        (react-router imports @remix-run/router)
 *   vendor        -> vendor-radix  (cmdk imports @radix-ui/react-dialog)
 *   vendor-radix  -> vendor-react  (every primitive imports React)
 *
 * ES modules in a cycle are entered before their imports finish initialising, so whichever
 * chunk the browser evaluated first saw `React` as `undefined`. Rollup does not warn about
 * this and `vite build` exits 0, so no lint, typecheck, unit test or build check catches
 * it — only loading the bundle does. See `scripts/check-bundle-boots.mjs`, which now runs
 * as part of `npm run verify` for exactly this reason.
 *
 * A single chunk cannot cycle with itself, so grouping the interdependent React /
 * Radix / router / everything-else set together is what makes the build correct. It costs
 * nothing: the entry eagerly imported all four of those chunks anyway, so the browser
 * downloads the same bytes either way — just in one file instead of four.
 *
 * If you split anything back out of `vendor`, re-run the boot check and confirm the new
 * chunk is a *leaf* (nothing in `vendor` imports it back). The three below are leaves.
 */
function manualChunks(id: string): string | undefined {
  // Vite's dynamic-import preload helper is a *virtual* module, so it has no
  // `node_modules/` path and `packageNameFromId` cannot classify it. Left unassigned,
  // Rollup is free to put it anywhere — and it chose `vendor-monaco`. The entry calls the
  // helper for each of its four lazy routes, so the entry then had to statically import
  // that chunk just to reach it, pulling all 4.4 MB of Monaco into the *initial* payload
  // and defeating the lazy splitting completely. `vendor` is eager either way, so pinning
  // the helper there costs nothing and keeps the heavy chunks genuinely lazy.
  if (id.includes("vite/preload-helper")) {
    return "vendor";
  }
  const name = packageNameFromId(id);
  if (name === undefined) {
    return undefined;
  }
  if (name === "monaco-editor" || name === "@monaco-editor/react") {
    return "vendor-monaco";
  }
  if (name.startsWith("@xyflow/")) {
    return "vendor-graph";
  }
  if (name === "recharts" || name === "victory-vendor") {
    return "vendor-charts";
  }
  return "vendor";
}

const config: UserConfig & { test: TestConfig } = {
  // Tailwind 4 runs as a Vite plugin rather than through PostCSS; autoprefixer and
  // postcss are gone with it, since v4 handles prefixing itself.
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    host: true,
    port: 5173,
    strictPort: true,
    proxy: {
      // Lets `npm run dev` talk to the FastAPI container directly, without nginx.
      "/api": {
        target: "http://localhost:8000",
        changeOrigin: true,
        ws: true,
      },
    },
  },
  preview: {
    host: true,
    port: 4173,
  },
  build: {
    outDir: "dist",
    sourcemap: true,
    target: "es2022",
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: {
        manualChunks,
      },
    },
  },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
    exclude: ["node_modules/**", "dist/**"],
    clearMocks: true,
    restoreMocks: true,
    reporters: ["default"],
  },
};

export default defineConfig(config);
