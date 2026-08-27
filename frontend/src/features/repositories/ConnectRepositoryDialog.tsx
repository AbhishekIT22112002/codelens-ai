/**
 * Connecting a repository, both ways the API supports.
 *
 * `POST /repositories` takes **exactly one** of `full_name` (resolved through a GitHub App
 * installation) or `clone_url` (any URL git can clone, no credentials involved). Those are two
 * genuinely different journeys, so they are two tabs rather than one field with a mode switch:
 *
 * **From GitHub** — `GET /github/installations` lists the App installations this organization
 * has, and `GET /repositories?installation_id=…&include_inactive=true` is the set CodeLens
 * already knows about for one of them. *Refresh from GitHub*
 * (`POST /github/installations/{id}/sync`) reconciles that set with GitHub: it connects
 * newly-covered repositories and deactivates ones the installation no longer sees. Because the
 * sync is what writes those rows, the list below it is simply the repository list — refetched
 * after a sync — and every row is therefore already connected. The row action that remains is
 * *Reconnect*, for a repository that was disconnected and whose indexed history is still on
 * disk.
 *
 * **By URL** — `owner/name` or a clone URL, typed. This is not a fallback: it is how the
 * product works with no GitHub credentials at all (build-contract section 15), and it is also
 * the fastest path for a public repository you just want to look at.
 *
 * ## `github_not_configured` is a mode, not an error
 *
 * When the deployment has no App credentials, `GET /github/install` answers
 * `503 github_not_configured`. The **From GitHub** tab is then hidden outright — not shown
 * disabled, not shown broken — and the dialog opens on **By URL** with one line saying why.
 * `GET /github/installations` cannot be used for this test: it deliberately answers 200 with an
 * empty list in that mode (see `InstallationBanner`).
 */

import {
  AlertTriangle,
  CheckCircle2,
  Info,
  Link2,
  Lock,
  Plus,
  Search,
} from "lucide-react";
import { GithubMark } from "@/components/common/GithubMark";
import * as React from "react";

import { LanguageDot } from "@/components/common/LanguageDot";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  useAvailableRepositories,
  useConnectRepository,
  useInstallations,
  useInstallUrl,
  useSyncInstallation,
} from "@/hooks/useRepositories";
import { formatCount } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { GitHubRepositorySummary, Installation, Repository, UUID } from "@/types";

import { InstallationBanner, isGithubNotConfigured } from "./InstallationBanner";

/** Which path the dialog is showing. */
export type ConnectRepositoryTab = "installation" | "manual";

/** Props for {@link ConnectRepositoryDialog}. */
export interface ConnectRepositoryDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Rendered as the dialog trigger. Omit when the caller drives `open` itself. */
  trigger?: React.ReactNode;
  /** Called after a successful `POST /repositories`. */
  onConnected?: (repository: Repository) => void;
  /** Which tab opens first, when the GitHub tab is available. Default `"installation"`. */
  defaultTab?: ConnectRepositoryTab;
}

/** How many repositories to pull per installation. The server caps `page_size` at 100. */
/* -------------------------------------------------------------------------- */
/* Parsing what the user typed                                                */
/* -------------------------------------------------------------------------- */

/** A `owner/name` pair, with the character set GitHub actually allows. */
const FULL_NAME_PATTERN = /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\/[A-Za-z0-9._-]+$/;

/** `git@github.com:owner/name.git` and friends. */
const SCP_PATTERN = /^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s]+$/;

/** What the identifier field resolves to. Exactly one of the two request bodies, or nothing. */
type ParsedTarget =
  | { kind: "empty" }
  | { kind: "full_name"; full_name: string; note: string }
  | { kind: "clone_url"; clone_url: string; note: string }
  | { kind: "invalid"; reason: string };

/** Drop a trailing `.git` from a repository path segment. */
function withoutGitSuffix(value: string): string {
  return value.endsWith(".git") ? value.slice(0, -4) : value;
}

/**
 * Turn one typed line into the `RepositoryCreate` body it means.
 *
 * A `github.com` web or clone URL is reduced to `owner/name`, because that is the form the
 * server can resolve through an installation — sending the URL instead would silently give up
 * private-repository access even when the App could see it. Any other host stays a `clone_url`.
 */
function parseTarget(raw: string): ParsedTarget {
  const value = raw.trim();
  if (value === "") {
    return { kind: "empty" };
  }

  if (FULL_NAME_PATTERN.test(value)) {
    return {
      kind: "full_name",
      full_name: withoutGitSuffix(value),
      note: "Resolved through GitHub — or from the public clone URL when the App is not configured.",
    };
  }

  if (value.startsWith("http://") || value.startsWith("https://")) {
    let url: URL;
    try {
      url = new URL(value);
    } catch {
      return { kind: "invalid", reason: "That is not a URL git can clone." };
    }
    const host = url.hostname.toLowerCase().replace(/^www\./, "");
    const segments = url.pathname.split("/").filter((segment) => segment !== "");
    const owner = segments[0];
    const name = segments[1];
    if (host === "github.com" && segments.length === 2 && owner !== undefined && name !== undefined) {
      return {
        kind: "full_name",
        full_name: `${owner}/${withoutGitSuffix(name)}`,
        note: "Recognised as a GitHub repository, so it is connected by name rather than by URL.",
      };
    }
    return {
      kind: "clone_url",
      clone_url: value,
      note: `Cloned directly from ${url.hostname}. No GitHub credentials are involved, so the repository must be publicly readable.`,
    };
  }

  if (value.startsWith("ssh://") || value.startsWith("git://") || SCP_PATTERN.test(value)) {
    return {
      kind: "clone_url",
      clone_url: value,
      note: "Cloned over SSH. The API container needs a key that can read it.",
    };
  }

  return {
    kind: "invalid",
    reason: "Enter owner/name, or a full clone URL starting with https:// or git@.",
  };
}

/* -------------------------------------------------------------------------- */
/* One row of the installation's repository list                               */
/* -------------------------------------------------------------------------- */

function InstallationRepositoryRow({
  repository,
  onImport,
  isImporting,
}: {
  repository: GitHubRepositorySummary;
  onImport: (repository: GitHubRepositorySummary) => void;
  isImporting: boolean;
}): React.JSX.Element {

  return (
    <li className="flex items-center gap-3 border-b border-border px-3 py-2 last:border-b-0">
      <div className="min-w-0 flex-1">
        <div className="flex min-w-0 items-center gap-2">
          <span className="min-w-0 truncate text-sm text-foreground">
            <span className="text-muted-foreground">{repository.owner}</span>
            <span className="text-muted-foreground/60">/</span>
            <span className="font-medium">{repository.name}</span>
          </span>
          {repository.private ? (
            <Lock
              role="img"
              aria-label="Private repository"
              className="size-3 shrink-0 text-muted-foreground"
            />
          ) : null}
        </div>
        <div className="mt-0.5 flex items-center gap-2.5">
          <LanguageDot language={repository.language} showLabel />
          <span className="truncate font-mono text-[11px] text-muted-foreground">
            {repository.default_branch ?? "main"}
          </span>
        </div>
      </div>

      {repository.is_connected ? (
        <Badge variant="success" className="shrink-0 gap-1">
          <CheckCircle2 aria-hidden />
          Imported
        </Badge>
      ) : (
        <Button
          variant="outline"
          size="sm"
          loading={isImporting}
          onClick={() => {
            onImport(repository);
          }}
        >
          {isImporting ? null : <Plus aria-hidden />}
          Import
        </Button>
      )}
    </li>
  );
}

/* -------------------------------------------------------------------------- */
/* Tab A — from a GitHub App installation                                      */
/* -------------------------------------------------------------------------- */

function InstallationTab({
  installations,
  isLoadingInstallations,
  onConnected,
  onSwitchToManual,
}: {
  installations: readonly Installation[];
  isLoadingInstallations: boolean;
  onConnected?: (repository: Repository) => void;
  onSwitchToManual: () => void;
}): React.JSX.Element {
  const [selectedId, setSelectedId] = React.useState<UUID | null>(null);
  const [term, setTerm] = React.useState("");

  const first = installations[0];
  const selected =
    installations.find((installation) => installation.id === selectedId) ?? first ?? null;

  // What GitHub has, not what CodeLens already imported.
  //
  // This used to read /repositories filtered by installation, which could only ever
  // show repositories that were already connected -- fine when installing the App
  // imported all of them, and useless once it does not. Importing is now a decision
  // made here, per repository, so the list has to come from GitHub.
  const repositoriesQuery = useAvailableRepositories(selected?.id, {
    enabled: selected !== null,
  });

  const sync = useSyncInstallation();
  const connect = useConnectRepository({
    onSuccess: (repository) => {
      onConnected?.(repository);
    },
  });

  const items = repositoriesQuery.data ?? [];
  const needle = term.trim().toLowerCase();
  const filtered =
    needle === ""
      ? items
      : items.filter((repository) => repository.full_name.toLowerCase().includes(needle));

  const connectedCount = items.filter((repository) => repository.is_connected).length;
  const importable = filtered.filter((repository) => !repository.is_connected);

  if (isLoadingInstallations) {
    return (
      <div className="space-y-3" aria-busy aria-label="Loading installations">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-40 w-full rounded-lg" />
      </div>
    );
  }

  if (installations.length === 0 || selected === null) {
    return <InstallationBanner compact onConnectByUrl={onSwitchToManual} />;
  }

  return (
    <div className="space-y-3">
      {/* Which installation ------------------------------------------------ */}
      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-[12rem] flex-1 space-y-1.5">
          {installations.length === 1 ? (
            <>
              <span className="block text-sm font-medium leading-none text-foreground">
                GitHub account
              </span>
              <div className="flex h-9 items-center gap-2 rounded-md border border-input bg-muted/40 px-3 text-sm">
                <GithubMark className="size-4 shrink-0 text-muted-foreground" aria-hidden />
                <span className="truncate">{selected.account_login}</span>
                <span className="ml-auto shrink-0 text-xs text-muted-foreground">
                  {selected.account_type}
                </span>
              </div>
            </>
          ) : (
            <>
              <Label htmlFor="connect-installation">GitHub account</Label>
              <Select
                value={selected.id}
                onValueChange={(next) => {
                  setSelectedId(next);
                }}
              >
                <SelectTrigger id="connect-installation">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {installations.map((installation) => (
                    <SelectItem key={installation.id} value={installation.id}>
                      {installation.account_login}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </>
          )}
        </div>

        {/*
          One action, honestly named. It was "Refresh from GitHub", which described the
          mechanism rather than the effect -- it imports every repository the App can
          see. Now that importing is a deliberate choice per repository, the bulk version
          has to say what it does.
        */}
        <Button
          variant="outline"
          size="default"
          loading={sync.isPending}
          disabled={importable.length === 0}
          onClick={() => {
            sync.mutate({ installationId: selected.id });
          }}
        >
          {sync.isPending ? null : <Plus aria-hidden />}
          {importable.length === 0
            ? "All imported"
            : `Import all (${String(importable.length)})`}
        </Button>
      </div>

      {selected.suspended_at === null || selected.suspended_at === undefined ? null : (
        <Alert variant="warning">
          <AlertTriangle aria-hidden />
          <AlertTitle>This installation is suspended</AlertTitle>
          <AlertDescription>
            GitHub is not delivering its webhooks, so pull requests will not be analysed until it
            is un-suspended in the account&apos;s GitHub settings.
          </AlertDescription>
        </Alert>
      )}

      {sync.isError && sync.error.isForbidden ? (
        <Alert variant="warning">
          <AlertTriangle aria-hidden />
          <AlertTitle>Only an admin or owner can refresh an installation</AlertTitle>
          <AlertDescription>
            A refresh can also disconnect repositories the installation no longer covers, so it
            needs an elevated role. The list below is still current as of the last refresh.
          </AlertDescription>
        </Alert>
      ) : null}

      {/* Search ----------------------------------------------------------- */}
      <div className="relative">
        <Search
          className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
          aria-hidden
        />
        <Input
          type="search"
          value={term}
          onChange={(event) => {
            setTerm(event.target.value);
          }}
          placeholder="Filter these repositories…"
          aria-label="Filter the installation's repositories"
          className="pl-9"
        />
      </div>

      {/* The list --------------------------------------------------------- */}
      {repositoriesQuery.isError ? (
        <Alert variant="destructive">
          <AlertTriangle aria-hidden />
          <AlertTitle>Could not load this installation&apos;s repositories</AlertTitle>
          <AlertDescription className="space-y-2">
            <p>{repositoriesQuery.error.message}</p>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                void repositoriesQuery.refetch();
              }}
            >
              Try again
            </Button>
          </AlertDescription>
        </Alert>
      ) : repositoriesQuery.isPending ? (
        <div
          className="space-y-2 rounded-lg border border-border p-3"
          aria-busy
          aria-label="Loading repositories"
        >
          {[0, 1, 2, 3].map((index) => (
            <Skeleton key={index} className="h-9 w-full" />
          ))}
        </div>
      ) : items.length === 0 ? (
        <div className="rounded-lg border border-dashed border-border bg-card/40 px-4 py-8 text-center">
          <p className="text-sm font-medium text-foreground">
            This installation can not see any repositories
          </p>
          <p className="mx-auto mt-1 max-w-sm text-sm text-muted-foreground">
            Grant the App access to a repository in its GitHub settings and it will appear
            here. Nothing is imported until you choose it, and nothing is indexed until you
            run an analysis.
          </p>
        </div>
      ) : filtered.length === 0 ? (
        <div className="rounded-lg border border-dashed border-border bg-card/40 px-4 py-8 text-center text-sm text-muted-foreground">
          No repository here matches <span className="font-medium text-foreground">{term}</span>.
        </div>
      ) : (
        <ScrollArea className="max-h-64 rounded-lg border border-border">
          <ul className="list-none">
            {filtered.map((repository) => (
              <InstallationRepositoryRow
                key={repository.id}
                repository={repository}
                isImporting={
                  connect.isPending && connect.variables?.full_name === repository.full_name
                }
                onImport={(target) => {
                  connect.mutate({
                    full_name: target.full_name,
                    installation_id: selected.id,
                  });
                }}
              />
            ))}
          </ul>
        </ScrollArea>
      )}

      <p className="text-xs text-muted-foreground">
        {formatCount(connectedCount, "repository", "repositories")} imported of {items.length}{" "}
        visible to {selected.account_login}. Importing does not index anything — run an
        analysis when you are ready.
      </p>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Tab B — by owner/name or clone URL                                          */
/* -------------------------------------------------------------------------- */

function ManualTab({
  githubConfigured,
  onConnected,
  onDone,
}: {
  githubConfigured: boolean;
  onConnected?: (repository: Repository) => void;
  onDone: () => void;
}): React.JSX.Element {
  const [identifier, setIdentifier] = React.useState("");
  const [branch, setBranch] = React.useState("");
  const [analysisEnabled, setAnalysisEnabled] = React.useState(true);
  const [showValidation, setShowValidation] = React.useState(false);

  const parsed = parseTarget(identifier);
  const connect = useConnectRepository({
    onSuccess: (repository) => {
      setIdentifier("");
      setBranch("");
      setShowValidation(false);
      onConnected?.(repository);
      onDone();
    },
  });

  const canSubmit = parsed.kind === "full_name" || parsed.kind === "clone_url";

  const submit = (event: React.FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    if (!canSubmit) {
      setShowValidation(true);
      return;
    }
    const trimmedBranch = branch.trim();
    connect.mutate({
      ...(parsed.kind === "full_name"
        ? { full_name: parsed.full_name }
        : { clone_url: parsed.clone_url }),
      ...(trimmedBranch === "" ? {} : { default_branch: trimmedBranch }),
      analysis_enabled: analysisEnabled,
    });
  };

  return (
    <form className="space-y-4" onSubmit={submit} noValidate>
      {githubConfigured ? null : (
        <Alert role="note">
          <Info aria-hidden />
          <AlertTitle>This deployment has no GitHub App</AlertTitle>
          <AlertDescription>
            So this is the way in: any repository git can clone without credentials can be
            connected, indexed and explored. Webhook-driven pull-request reviews are the only
            thing that needs the App.
          </AlertDescription>
        </Alert>
      )}

      <div className="space-y-1.5">
        <Label htmlFor="connect-identifier" required>
          Repository
        </Label>
        <Input
          id="connect-identifier"
          value={identifier}
          autoComplete="off"
          spellCheck={false}
          placeholder="octocat/hello-world  ·  https://github.com/octocat/hello-world.git"
          className="font-mono text-sm"
          invalid={showValidation && parsed.kind !== "full_name" && parsed.kind !== "clone_url"}
          aria-describedby="connect-identifier-hint"
          onChange={(event) => {
            setIdentifier(event.target.value);
            setShowValidation(false);
          }}
        />
        <p
          id="connect-identifier-hint"
          className={cn(
            "flex items-start gap-1.5 text-xs",
            parsed.kind === "invalid" ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {parsed.kind === "full_name" ? (
            <>
              <GithubMark className="mt-px size-3.5 shrink-0" aria-hidden />
              <span>
                <span className="font-mono text-foreground">{parsed.full_name}</span> — {parsed.note}
              </span>
            </>
          ) : parsed.kind === "clone_url" ? (
            <>
              <Link2 className="mt-px size-3.5 shrink-0" aria-hidden />
              <span>{parsed.note}</span>
            </>
          ) : parsed.kind === "invalid" ? (
            <>
              <AlertTriangle className="mt-px size-3.5 shrink-0" aria-hidden />
              <span>{parsed.reason}</span>
            </>
          ) : (
            <span>
              Either <span className="font-mono">owner/name</span> or a clone URL. Both connect the
              repository; neither indexes it yet.
            </span>
          )}
        </p>
      </div>

      <div className="space-y-1.5">
        <Label htmlFor="connect-branch">Default branch</Label>
        <Input
          id="connect-branch"
          value={branch}
          autoComplete="off"
          spellCheck={false}
          placeholder="Detected from GitHub, or main"
          className="font-mono text-sm"
          onChange={(event) => {
            setBranch(event.target.value);
          }}
        />
        <p className="text-xs text-muted-foreground">
          Optional. The branch every index and every pull-request baseline is taken from.
        </p>
      </div>

      <div className="flex items-start justify-between gap-4 rounded-lg border border-border p-3">
        <div className="min-w-0">
          <Label htmlFor="connect-analysis-enabled">Analyse automatically</Label>
          <p className="mt-1 text-xs text-muted-foreground">
            Index on push and review every pull request. Turn it off to connect the repository now
            and analyse it by hand.
          </p>
        </div>
        <Switch
          id="connect-analysis-enabled"
          checked={analysisEnabled}
          onCheckedChange={setAnalysisEnabled}
        />
      </div>

      {connect.isError ? (
        <Alert variant="destructive">
          <AlertTriangle aria-hidden />
          <AlertTitle>
            {connect.error.status === 409
              ? "That repository is already connected"
              : "Could not connect the repository"}
          </AlertTitle>
          <AlertDescription>{connect.error.message}</AlertDescription>
        </Alert>
      ) : null}

      <DialogFooter>
        <Button type="button" variant="ghost" onClick={onDone}>
          Cancel
        </Button>
        <Button type="submit" loading={connect.isPending} disabled={!canSubmit}>
          {connect.isPending ? null : <Plus aria-hidden />}
          Connect repository
        </Button>
      </DialogFooter>
    </form>
  );
}

/* -------------------------------------------------------------------------- */
/* The dialog                                                                 */
/* -------------------------------------------------------------------------- */

export function ConnectRepositoryDialog({
  open,
  onOpenChange,
  trigger,
  onConnected,
  defaultTab = "installation",
}: ConnectRepositoryDialogProps): React.JSX.Element {
  // Only asked for while the dialog is open: this is the one call that distinguishes "not
  // installed yet" from "no App on this deployment", and it costs a request.
  const installUrl = useInstallUrl("/repositories", { enabled: open });
  const installationsQuery = useInstallations({ include_deleted: false }, { enabled: open });

  const githubConfigured = !isGithubNotConfigured(installUrl.error);
  const installations = (installationsQuery.data ?? []).filter(
    (installation) => installation.deleted_at === null || installation.deleted_at === undefined,
  );

  const [tab, setTab] = React.useState<ConnectRepositoryTab>(defaultTab);

  // The install-url probe settles a moment after the dialog opens; if it says there is no App,
  // the GitHub tab disappears and the manual tab has to become the active one.
  React.useEffect(() => {
    if (!githubConfigured) {
      setTab("manual");
    }
  }, [githubConfigured]);

  const close = React.useCallback(() => {
    onOpenChange(false);
  }, [onOpenChange]);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {trigger === undefined ? null : <DialogTrigger asChild>{trigger}</DialogTrigger>}

      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>Connect a repository</DialogTitle>
          <DialogDescription>
            Connecting registers the repository. Indexing is a separate, explicit step, so
            nothing is cloned until you ask for it.
          </DialogDescription>
        </DialogHeader>

        {githubConfigured ? (
          <Tabs
            value={tab}
            onValueChange={(next) => {
              setTab(next === "manual" ? "manual" : "installation");
            }}
          >
            <TabsList variant="underline">
              <TabsTrigger value="installation">
                <GithubMark aria-hidden />
                From GitHub
              </TabsTrigger>
              <TabsTrigger value="manual">
                <Link2 aria-hidden />
                By URL
              </TabsTrigger>
            </TabsList>

            <TabsContent value="installation">
              <InstallationTab
                installations={installations}
                isLoadingInstallations={installationsQuery.isPending}
                onConnected={onConnected}
                onSwitchToManual={() => {
                  setTab("manual");
                }}
              />
            </TabsContent>

            <TabsContent value="manual">
              <ManualTab githubConfigured onConnected={onConnected} onDone={close} />
            </TabsContent>
          </Tabs>
        ) : (
          <ManualTab githubConfigured={false} onConnected={onConnected} onDone={close} />
        )}
      </DialogContent>
    </Dialog>
  );
}
