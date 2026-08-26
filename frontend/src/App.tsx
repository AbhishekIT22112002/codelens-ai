/**
 * The composition root: every provider, then the router.
 *
 * Kept separate from `main.tsx` so the whole application can be mounted by a test or a
 * story with one import and no DOM bootstrapping. `main.tsx` does nothing but find
 * `#root`, wrap this in `<React.StrictMode>` and hand it to `createRoot`.
 */

import * as React from "react";
import { RouterProvider } from "react-router-dom";

import { Providers } from "@/app/providers";
import { router } from "@/app/router";

export function App(): React.JSX.Element {
  return (
    <Providers>
      <RouterProvider router={router} />
    </Providers>
  );
}

export default App;
