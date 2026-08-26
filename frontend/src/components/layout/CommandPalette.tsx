/* eslint-disable react-refresh/only-export-components -- the shortcut chips and the code-explorer deep-link builder are exported beside the palette because they are the same contract seen from the outside; TopBar renders the chips and every surface that links into the editor uses the builder. */
/**
 * ⌘K — the keyboard spine.
 *
 * One dialog answers four different questions, chosen by what is typed and what is open:
 *
 * | Group          | Source                                          | When                         |
 * | -------------- | ----------------------------------------------- | ---------------------------- |
 * | Repositories   | `GET /repositories?q=`                          | always                       |
 * | Pull requests  | `GET /repositories/{id}/pull-requests`          | a repository is open         |
 * | Symbols        | `GET /repositories/{id}/search?kind=symbol`     | a repository is open, ≥2 chars |
 * | Go to / Theme  | local                                           | always                       |
 *
 * ## Why `shouldFilter={false}`
 *
 * Two of those groups are ranked by the server — the symbol search is scored, and the
 * repository list is filtered by `q` in SQL. Letting `cmdk` re-filter them client-side would
 * quietly drop hits it did not recognise as matches and reorder the ones it kept, so
 * filtering is turned off and the local groups do their own matching through
 * {@link matchesQuery}. The server's order is the order shown.
 *
 * ## Why the query is debounced but the input is not
 *
 * The input is plain controlled state, so typing never waits. Only `debouncedQuery` — the
 * value that reaches a query key — trails by `SEARCH_DEBOUNCE_MS`. Holding a key down
 * therefore costs one request, not thirty.
 *
 * Every failure here is silenced (`meta.silenceError`): a palette that throws toasts while
 * you type would be unusable, and the dialog reports its own trouble inline instead.
 */

import { useQuery } from "@tanstack/react-query";
import {
  Braces,
  Code2,
  FileCode2,
  FolderGit2,
  GitPullRequest,
  Monitor,
  Moon,
  Sun,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { useNavigate } from "react-router-dom";

import {
  pullRequests as pullRequestsApi,
  repositories as repositoriesApi,
  search as searchApi,
} from "@/api";
import { queryKeys } from "@/app/query-keys";
import {
  PRIMARY_NAV,
  REPOSITORY_SECTIONS,
  repositorySectionPath,
} from "@/components/layout/Sidebar";
import { Badge } from "@/components/ui/badge";
import {
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandLoading,
  CommandSeparator,
  CommandShortcut,
} from "@/components/ui/command";
import { useDebounce } from "@/hooks/useDebounce";
import { SEARCH_DEBOUNCE_MS, SYMBOL_TYPE_LABELS } from "@/lib/constants";
import { formatRelativeTime, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useUiStore, type ThemePreference } from "@/stores/uiStore";
import type { Repository, SearchHit, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Shortcut                                                                   */
/* -------------------------------------------------------------------------- */

/**
 * Whether to draw the shortcut as `⌘ K` or `Ctrl K`.
 *
 * `navigator.platform` is deprecated but is still the only reliable Apple signal that does
 * not need permission; `userAgentData` is Chromium-only. Getting it wrong costs a slightly
 * wrong key hint, so a best-effort sniff is proportionate.
 */
function detectApplePlatform(): boolean {
  if (typeof navigator === "undefined") {
    return false;
  }
  const source = `${navigator.platform} ${navigator.userAgent}`;
  return /mac|iphone|ipad|ipod/i.test(source);
}

/**
 * The palette's shortcut, as key chips. Also rendered by `TopBar`'s search trigger, so both
 * always agree about which modifier this machine uses.
 */
export const PALETTE_SHORTCUT_KEYS: readonly string[] = detectApplePlatform()
  ? ["⌘", "K"]
  : ["Ctrl", "K"];

/* -------------------------------------------------------------------------- */
/* Deep links                                                                 */
/* -------------------------------------------------------------------------- */

/**
 * Link into the code explorer at a specific file, line and symbol.
 *
 * **Shared contract.** These three query parameters are how every surface deep-links into
 * `CodeExplorerPage`: `path` is the repository-relative file path, `line` is a 1-based line
 * to reveal, and `symbol` is the symbol UUID to select. All three are optional; the explorer
 * should treat unknown values as "just open the tree".
 */
export const codeExplorerPath = (
  repositoryId: UUID,
  options: { path?: string | null; line?: number | null; symbolId?: UUID | null } = {},
): string => {
  const params = new URLSearchParams();
  if (options.path !== null && options.path !== undefined && options.path !== "") {
    params.set("path", options.path);
  }
  if (options.line !== null && options.line !== undefined && options.line > 0) {
    params.set("line", String(options.line));
  }
  if (options.symbolId !== null && options.symbolId !== undefined && options.symbolId !== "") {
    params.set("symbol", options.symbolId);
  }
  const query = params.toString();
  const base = repositorySectionPath(repositoryId, "code");
  return query === "" ? base : `${base}?${query}`;
};

/* -------------------------------------------------------------------------- */
/* Local matching                                                             */
/* -------------------------------------------------------------------------- */

/** Case-insensitive substring match across several fields. An empty query matches all. */
function matchesQuery(query: string, ...fields: (string | number | null | undefined)[]): boolean {
  const needle = query.trim().toLowerCase();
  if (needle === "") {
    return true;
  }
  return fields.some(
    (field) =>
      field !== null && field !== undefined && String(field).toLowerCase().includes(needle),
  );
}

/** How many server-side rows each group asks for. Enough to choose from, few enough to scan. */
const GROUP_LIMIT = 8;

/** Open pull requests fetched for local filtering — the palette never paginates. */
const PULL_REQUEST_POOL = 30;

/** Shortest query worth a symbol search: one character matches most of a codebase. */
const MIN_SYMBOL_QUERY = 2;

const THEME_OPTIONS: readonly { value: ThemePreference; label: string; icon: LucideIcon }[] = [
  { value: "light", label: "Light", icon: Sun },
  { value: "dark", label: "Dark", icon: Moon },
  { value: "system", label: "System", icon: Monitor },
];

/* -------------------------------------------------------------------------- */
/* Row                                                                        */
/* -------------------------------------------------------------------------- */

interface RowProps {
  value: string;
  icon: React.ReactNode;
  title: string;
  subtitle?: string | null;
  trailing?: React.ReactNode;
  onSelect: () => void;
}

function Row({ value, icon, title, subtitle, trailing, onSelect }: RowProps): React.JSX.Element {
  return (
    <CommandItem value={value} onSelect={onSelect} className="gap-2.5">
      <span className="flex size-4 shrink-0 items-center justify-center" aria-hidden="true">
        {icon}
      </span>
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate">{title}</span>
        {subtitle === null || subtitle === undefined || subtitle === "" ? null : (
          <span className="truncate font-mono text-[11px] text-muted-foreground">{subtitle}</span>
        )}
      </span>
      {trailing}
    </CommandItem>
  );
}

/* -------------------------------------------------------------------------- */
/* Palette                                                                    */
/* -------------------------------------------------------------------------- */

export interface CommandPaletteProps {
  /** Repository in the current URL. Scopes the PR and symbol groups. */
  repositoryId?: UUID | undefined;
  /** The loaded repository, for the group heading. */
  repository?: Repository | null | undefined;
}

export function CommandPalette({
  repositoryId,
  repository,
}: CommandPaletteProps): React.JSX.Element {
  const navigate = useNavigate();
  const open = useUiStore((state) => state.commandPaletteOpen);
  const setOpen = useUiStore((state) => state.setCommandPaletteOpen);
  const toggleOpen = useUiStore((state) => state.toggleCommandPalette);
  const setTheme = useUiStore((state) => state.setTheme);
  const setLastRepositoryId = useUiStore((state) => state.setLastRepositoryId);

  const [query, setQuery] = React.useState("");
  const debouncedQuery = useDebounce(query, SEARCH_DEBOUNCE_MS);
  const trimmed = debouncedQuery.trim();

  // ⌘K / Ctrl-K, from anywhere. Bound on the document rather than a container so it works
  // while focus sits in a Monaco editor or a graph canvas.
  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.defaultPrevented) {
        return;
      }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        toggleOpen();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [toggleOpen]);

  const handleOpenChange = React.useCallback(
    (next: boolean) => {
      setOpen(next);
      if (!next) {
        setQuery("");
      }
    },
    [setOpen],
  );

  /** Navigate and dismiss — every row ends this way. */
  const go = React.useCallback(
    (to: string) => {
      handleOpenChange(false);
      void navigate(to);
    },
    [handleOpenChange, navigate],
  );

  /* ---- Server data -------------------------------------------------- */

  const repositoryParams = {
    q: trimmed === "" ? undefined : trimmed,
    page_size: GROUP_LIMIT,
  };

  const repositoriesQuery = useQuery({
    queryKey: queryKeys.repositories.list(repositoryParams),
    queryFn: () => repositoriesApi.list(repositoryParams),
    enabled: open,
    meta: { silenceError: true },
  });

  const pullRequestParams = { status: "open" as const, page_size: PULL_REQUEST_POOL };

  const pullRequestsQuery = useQuery({
    queryKey: queryKeys.pullRequests.list(repositoryId ?? "", pullRequestParams),
    queryFn: () => pullRequestsApi.list(repositoryId ?? "", pullRequestParams),
    enabled: open && repositoryId !== undefined,
    meta: { silenceError: true },
  });

  const symbolParams = { q: trimmed, kind: "symbol" as const, limit: GROUP_LIMIT };

  const symbolsQuery = useQuery({
    queryKey: queryKeys.search(repositoryId ?? "", symbolParams),
    queryFn: () => searchApi.search(repositoryId ?? "", symbolParams),
    enabled: open && repositoryId !== undefined && trimmed.length >= MIN_SYMBOL_QUERY,
    meta: { silenceError: true },
  });

  /* ---- Derived lists ------------------------------------------------ */

  const repositoryRows = repositoriesQuery.data?.items ?? [];

  const pullRequestRows = (pullRequestsQuery.data?.items ?? [])
    .filter((pr) => matchesQuery(trimmed, pr.title, `#${String(pr.number)}`, pr.author_login))
    .slice(0, GROUP_LIMIT);

  const symbolRows: SearchHit[] = symbolsQuery.data?.items ?? [];

  const primaryRows = PRIMARY_NAV.filter((item) =>
    matchesQuery(trimmed, item.label, item.description),
  );

  const sectionRows =
    repositoryId === undefined
      ? []
      : REPOSITORY_SECTIONS.filter((section) =>
          matchesQuery(trimmed, section.label, section.description, repository?.full_name),
        );

  const themeRows = THEME_OPTIONS.filter((option) =>
    matchesQuery(trimmed, option.label, "theme", "appearance", "dark mode", "light mode"),
  );

  const isFetching =
    repositoriesQuery.isFetching || pullRequestsQuery.isFetching || symbolsQuery.isFetching;

  const hasAnyRow =
    repositoryRows.length > 0 ||
    pullRequestRows.length > 0 ||
    symbolRows.length > 0 ||
    primaryRows.length > 0 ||
    sectionRows.length > 0 ||
    themeRows.length > 0;

  const failure = repositoriesQuery.error ?? pullRequestsQuery.error ?? symbolsQuery.error;
  const repositoryLabel = repository?.full_name ?? "this repository";

  return (
    <CommandDialog
      open={open}
      onOpenChange={handleOpenChange}
      shouldFilter={false}
      title="Command palette"
      description="Jump to a repository, a pull request, a symbol, or any section."
    >
      <CommandInput
        value={query}
        onValueChange={setQuery}
        placeholder={
          repositoryId === undefined
            ? "Search repositories, or jump to a section…"
            : "Search symbols, pull requests, repositories…"
        }
        aria-label="Search"
      />

      <CommandList>
        {isFetching ? <CommandLoading>Searching…</CommandLoading> : null}

        {!hasAnyRow && !isFetching ? (
          <CommandEmpty>
            {failure === null || failure === undefined
              ? "No matches."
              : `Search failed: ${failure instanceof Error ? failure.message : "unknown error"}`}
          </CommandEmpty>
        ) : null}

        {/* Symbols — the reason a developer opens this ---------------------- */}
        {symbolRows.length === 0 ? null : (
          <CommandGroup heading={`Symbols in ${repositoryLabel}`}>
            {symbolRows.map((hit) => {
              const typeLabel =
                hit.symbol_type === null || hit.symbol_type === undefined
                  ? null
                  : SYMBOL_TYPE_LABELS[hit.symbol_type];
              const location =
                hit.start_line === null || hit.start_line === undefined
                  ? hit.file_path
                  : `${hit.file_path}:${String(hit.start_line)}`;
              return (
                <Row
                  key={`symbol-${hit.id}`}
                  value={`symbol-${hit.id}`}
                  icon={<Braces className="size-4" />}
                  title={hit.qualified_name ?? hit.name}
                  subtitle={truncateMiddle(location, 64)}
                  trailing={
                    typeLabel === null ? null : (
                      <Badge variant="outline" className="shrink-0 font-normal">
                        {typeLabel}
                      </Badge>
                    )
                  }
                  onSelect={() => {
                    if (repositoryId === undefined) {
                      return;
                    }
                    go(
                      codeExplorerPath(repositoryId, {
                        path: hit.file_path,
                        line: hit.start_line,
                        symbolId: hit.symbol_id,
                      }),
                    );
                  }}
                />
              );
            })}
          </CommandGroup>
        )}

        {/* Pull requests -------------------------------------------------- */}
        {pullRequestRows.length === 0 || repositoryId === undefined ? null : (
          <CommandGroup heading="Open pull requests">
            {pullRequestRows.map((pr) => (
              <Row
                key={`pr-${pr.id}`}
                value={`pr-${pr.id}`}
                icon={<GitPullRequest className="size-4" />}
                title={pr.title}
                subtitle={`#${String(pr.number)} · ${pr.author_login ?? "unknown"} · ${formatRelativeTime(pr.opened_at ?? pr.created_at)}`}
                onSelect={() => {
                  go(`/repositories/${repositoryId}/pulls/${pr.id}`);
                }}
              />
            ))}
          </CommandGroup>
        )}

        {/* Repositories --------------------------------------------------- */}
        {repositoryRows.length === 0 ? null : (
          <CommandGroup heading="Repositories">
            {repositoryRows.map((repo) => (
              <Row
                key={`repo-${repo.id}`}
                value={`repo-${repo.id}`}
                icon={<FolderGit2 className="size-4" />}
                title={repo.full_name}
                subtitle={
                  repo.last_indexed_at === null || repo.last_indexed_at === undefined
                    ? "never indexed"
                    : `indexed ${formatRelativeTime(repo.last_indexed_at)}`
                }
                trailing={
                  repo.primary_language === null || repo.primary_language === undefined ? null : (
                    <Badge variant="outline" className="shrink-0 font-normal">
                      {repo.primary_language}
                    </Badge>
                  )
                }
                onSelect={() => {
                  setLastRepositoryId(repo.id);
                  go(`/repositories/${repo.id}`);
                }}
              />
            ))}
          </CommandGroup>
        )}

        {/* Sections ------------------------------------------------------- */}
        {sectionRows.length === 0 || repositoryId === undefined ? null : (
          <>
            <CommandSeparator />
            <CommandGroup heading={`Go to · ${repositoryLabel}`}>
              {sectionRows.map((section) => {
                const Icon = section.icon;
                return (
                  <Row
                    key={`section-${section.key}`}
                    value={`section-${section.key}`}
                    icon={<Icon className="size-4" />}
                    title={section.label}
                    subtitle={section.description}
                    onSelect={() => {
                      go(repositorySectionPath(repositoryId, section.segment));
                    }}
                  />
                );
              })}
            </CommandGroup>
          </>
        )}

        {/* Primary nav ---------------------------------------------------- */}
        {primaryRows.length === 0 ? null : (
          <>
            <CommandSeparator />
            <CommandGroup heading="Go to">
              {primaryRows.map((item) => {
                const Icon = item.icon;
                return (
                  <Row
                    key={`nav-${item.key}`}
                    value={`nav-${item.key}`}
                    icon={<Icon className="size-4" />}
                    title={item.label}
                    subtitle={item.description}
                    onSelect={() => {
                      go(item.to);
                    }}
                  />
                );
              })}
            </CommandGroup>
          </>
        )}

        {/* Theme ---------------------------------------------------------- */}
        {themeRows.length === 0 ? null : (
          <>
            <CommandSeparator />
            <CommandGroup heading="Appearance">
              {themeRows.map((option) => {
                const Icon = option.icon;
                return (
                  <CommandItem
                    key={`theme-${option.value}`}
                    value={`theme-${option.value}`}
                    className="gap-2.5"
                    onSelect={() => {
                      setTheme(option.value);
                      handleOpenChange(false);
                    }}
                  >
                    <Icon className="size-4" aria-hidden="true" />
                    <span className="flex-1">{option.label} theme</span>
                  </CommandItem>
                );
              })}
            </CommandGroup>
          </>
        )}

        {/* Hint ----------------------------------------------------------- */}
        {repositoryId !== undefined && trimmed.length > 0 && trimmed.length < MIN_SYMBOL_QUERY ? (
          <div className="px-3 py-2 text-xs text-muted-foreground">
            Type {MIN_SYMBOL_QUERY} characters or more to search symbols.
          </div>
        ) : null}
      </CommandList>

      {/* Footer ----------------------------------------------------------- */}
      <div
        className={cn(
          "flex items-center justify-between gap-3 border-t border-border px-3 py-2",
          "text-[11px] text-muted-foreground",
        )}
      >
        <span className="flex items-center gap-1.5">
          {repositoryId === undefined ? (
            <>
              <FolderGit2 className="size-3.5" aria-hidden="true" />
              Open a repository to search its code
            </>
          ) : (
            <>
              <Code2 className="size-3.5" aria-hidden="true" />
              Searching {repositoryLabel}
            </>
          )}
        </span>
        <CommandShortcut className="ml-0 flex items-center gap-2 tracking-normal">
          <span className="flex items-center gap-1">
            <FileCode2 className="size-3.5" aria-hidden="true" />
            enter to open
          </span>
          <span aria-hidden="true">·</span>
          <span>esc to close</span>
        </CommandShortcut>
      </div>
    </CommandDialog>
  );
}

export default CommandPalette;
