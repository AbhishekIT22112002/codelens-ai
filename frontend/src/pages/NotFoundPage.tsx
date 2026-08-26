/**
 * 404, inside the shell.
 *
 * It renders as a child of `AppShell`, so the rail, the bars and ⌘K are all still there — a
 * mistyped URL should cost one click, not a trip back through the browser's history. The
 * offered destinations are therefore concrete: the dashboard, the repository list, and the
 * repository the visitor was last reading, which is very often what they meant.
 */

import { ArrowLeft, Compass, FolderGit2, LayoutDashboard, SearchX } from "lucide-react";
import * as React from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Kbd, KbdGroup } from "@/components/ui/kbd";
import { PALETTE_SHORTCUT_KEYS } from "@/components/layout/CommandPalette";
import { useLastRepositoryId, useUiStore } from "@/stores/uiStore";

export default function NotFoundPage(): React.JSX.Element {
  const location = useLocation();
  const navigate = useNavigate();
  const lastRepositoryId = useLastRepositoryId();
  const setCommandPaletteOpen = useUiStore((state) => state.setCommandPaletteOpen);

  return (
    <div className="flex min-h-full items-center justify-center p-6">
      <div className="w-full max-w-lg space-y-5">
        <div className="flex items-start gap-3">
          <span
            aria-hidden="true"
            className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-md bg-muted text-muted-foreground"
          >
            <SearchX className="size-5" />
          </span>
          <div className="min-w-0 space-y-1">
            <h1 className="text-lg font-semibold tracking-tight text-foreground">
              Nothing at this address
            </h1>
            <p className="text-sm text-muted-foreground">
              CodeLens has no view for this path. If you followed a link from a pull request, the
              repository may have been disconnected.
            </p>
          </div>
        </div>

        <p className="overflow-x-auto rounded-md border border-border bg-muted/40 px-3 py-2 font-mono text-xs text-muted-foreground">
          {location.pathname}
          {location.search}
        </p>

        <div className="flex flex-wrap gap-2">
          <Button asChild>
            <Link to="/">
              <LayoutDashboard aria-hidden="true" />
              Dashboard
            </Link>
          </Button>
          <Button variant="outline" asChild>
            <Link to="/repositories">
              <FolderGit2 aria-hidden="true" />
              Repositories
            </Link>
          </Button>
          {lastRepositoryId === null ? null : (
            <Button variant="outline" asChild>
              <Link to={`/repositories/${lastRepositoryId}`}>
                <Compass aria-hidden="true" />
                Last repository
              </Link>
            </Button>
          )}
          <Button
            variant="ghost"
            onClick={() => {
              void navigate(-1);
            }}
          >
            <ArrowLeft aria-hidden="true" />
            Back
          </Button>
        </div>

        <p className="text-sm text-muted-foreground">
          Or search for what you were after —{" "}
          <button
            type="button"
            onClick={() => {
              setCommandPaletteOpen(true);
            }}
            className="rounded font-medium text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            open the command palette
          </button>{" "}
          <KbdGroup aria-hidden="true">
            {PALETTE_SHORTCUT_KEYS.map((key) => (
              <Kbd key={key}>{key}</Kbd>
            ))}
          </KbdGroup>
        </p>
      </div>
    </div>
  );
}
