/// <reference types="node" />
import { fileURLToPath, URL } from "node:url";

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
 * Split heavy third-party libraries into their own vendor chunks so the initial
 * dashboard payload stays small: Monaco, React Flow and Recharts are each only
 * needed on a couple of routes.
 */
function manualChunks(id: string): string | undefined {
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
  if (name.startsWith("@radix-ui/")) {
    return "vendor-radix";
  }
  if (name === "@tanstack/react-query") {
    return "vendor-query";
  }
  if (
    name === "react" ||
    name === "react-dom" ||
    name === "react-router" ||
    name === "react-router-dom" ||
    name === "scheduler"
  ) {
    return "vendor-react";
  }
  return "vendor";
}

const config: UserConfig & { test: TestConfig } = {
  plugins: [react()],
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
