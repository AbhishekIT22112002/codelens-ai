/**
 * Settings — four things that are worth seeing, and one that is worth changing.
 *
 * ## Read-only is a statement, not an omission
 *
 * Three of these sections have no write endpoint in the API (`docs/openapi.json` has 39
 * paths and none of them updates a user, an organization or a risk profile), so they are
 * presented as read-only *and say so*. A settings page whose fields silently do nothing is
 * worse than one that admits where the controls live. Specifically:
 *
 * - **Profile** comes from `GET /auth/me`. Identity is edited on GitHub or by an
 *   administrator; there is no `PATCH /auth/me`.
 * - **Organization** shows what a `User` actually carries — its `organization_id` — plus the
 *   GitHub accounts the App is installed on, which is the part anyone actually wants to see.
 *   There is no organization endpoint to ask for a name or a plan.
 * - **Risk weights** mirror `backend/app/services/risk/weights.py` (`DEFAULT_WEIGHTS`,
 *   `DEFAULT_THRESHOLDS`). They are the *defaults*: a repository can point at a risk profile
 *   through `PATCH /repositories/{id}` (`risk_profile_id`), and any PR's real weights arrive
 *   with its own `RiskBreakdown.weights`. Duplicating the numbers here is deliberate — there
 *   is no endpoint that serves them, and a table of blanks explains nothing.
 *
 * **GitHub installations** and **Appearance** are the two live sections: "Import all" re-reads an
 * installation's repository list, and the theme and rail preferences are written straight to
 * `uiStore`.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Building2,
  CheckCircle2,
  ExternalLink,
  Monitor,
  Moon,
  PanelLeft,
  Plus,
  RefreshCw,
  Scale,
  ShieldCheck,
  Sun,
  UserRound,
  type LucideIcon,
} from "lucide-react";
import { GithubMark } from "@/components/common/GithubMark";
import * as React from "react";
import { Link } from "react-router-dom";

import { auth as authApi, github as githubApi } from "@/api";
import { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableEmpty,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { toast } from "@/components/ui/toast";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { useTheme } from "@/hooks/useTheme";
import { RISK_FACTORS, RISK_SCORE_BOUNDS, type RiskFactorKey } from "@/lib/constants";
import { formatDateTime, formatNumber, formatPercent, formatRelativeTime } from "@/lib/format";
import { RISK_THRESHOLDS, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import { useCurrentUser } from "@/stores/authStore";
import { THEME_PREFERENCES, useUiStore, type ThemePreference } from "@/stores/uiStore";
import type { Installation } from "@/types";

/* -------------------------------------------------------------------------- */
/* Server-side risk configuration, mirrored                                   */
/* -------------------------------------------------------------------------- */

/**
 * `DEFAULT_WEIGHTS` from `backend/app/services/risk/weights.py`. They sum to 1.0, and the
 * server enforces that at import time.
 */
const DEFAULT_RISK_WEIGHTS: Record<RiskFactorKey, number> = {
  dependency_impact: 0.25,
  complexity: 0.2,
  change_size: 0.15,
  historical_churn: 0.15,
  test_coverage: 0.15,
  security: 0.1,
};

/** Why each weight is what it is — the product's opinion, in one line each. */
const RISK_WEIGHT_RATIONALE: Record<RiskFactorKey, string> = {
  dependency_impact:
    "What a change reaches matters more than how big it is: three lines in a function forty modules depend on outrank a 600-line edit to a leaf.",
  complexity: "Dense, branch-heavy code is where review attention runs out first.",
  change_size: "Review quality is known to collapse past a few hundred changed lines.",
  historical_churn: "Files that keep changing keep breaking; the history is evidence.",
  test_coverage: "Changed-but-untested symbols are the gap between “it compiles” and “it works”.",
  security: "Findings on changed lines and newly vulnerable dependencies.",
};

const THEME_ICONS: Record<ThemePreference, LucideIcon> = {
  light: Sun,
  dark: Moon,
  system: Monitor,
};

const THEME_LABELS: Record<ThemePreference, string> = {
  light: "Light",
  dark: "Dark",
  system: "System",
};

/* -------------------------------------------------------------------------- */
/* Small building blocks                                                      */
/* -------------------------------------------------------------------------- */

/** Section wrapper: icon, title, one-line description, content. */
function Section({
  icon: Icon,
  title,
  description,
  action,
  children,
}: {
  icon: LucideIcon;
  title: string;
  description: string;
  action?: React.ReactNode;
  children: React.ReactNode;
}): React.JSX.Element {
  return (
    <Card>
      <CardHeader className="flex-row items-start justify-between gap-4 space-y-0">
        <div className="flex min-w-0 items-start gap-3">
          <span
            aria-hidden="true"
            className="mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-md bg-muted text-muted-foreground"
          >
            <Icon className="size-4" />
          </span>
          <div className="min-w-0 space-y-1">
            <CardTitle className="text-sm">{title}</CardTitle>
            <CardDescription>{description}</CardDescription>
          </div>
        </div>
        {action}
      </CardHeader>
      <CardContent>{children}</CardContent>
    </Card>
  );
}

/** One label/value row in a definition list. */
function Row({
  label,
  children,
  mono = false,
}: {
  label: string;
  children: React.ReactNode;
  mono?: boolean;
}): React.JSX.Element {
  return (
    <div className="grid grid-cols-[10rem_minmax(0,1fr)] items-baseline gap-x-4 gap-y-1 py-1.5 max-sm:grid-cols-1">
      <dt className="text-xs uppercase tracking-wide text-muted-foreground">{label}</dt>
      <dd
        className={cn("min-w-0 break-words text-sm text-foreground", mono && "font-mono text-xs")}
      >
        {children}
      </dd>
    </div>
  );
}

/** The status of one installation, as a badge. */
function InstallationStatus({ installation }: { installation: Installation }): React.JSX.Element {
  if (installation.deleted_at !== null && installation.deleted_at !== undefined) {
    return (
      <Badge variant="outline" className="border-destructive/30 bg-destructive/10 text-destructive">
        Uninstalled
      </Badge>
    );
  }
  if (installation.suspended_at !== null && installation.suspended_at !== undefined) {
    return (
      <SimpleTooltip label="Suspended installations stop delivering webhooks.">
        <Badge
          variant="outline"
          className="border-risk-medium/30 bg-risk-medium/10 text-risk-medium"
        >
          Suspended
        </Badge>
      </SimpleTooltip>
    );
  }
  return (
    <Badge variant="outline" className="border-risk-low/30 bg-risk-low/10 text-risk-low">
      Active
    </Badge>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export default function SettingsPage(): React.JSX.Element {
  const queryClient = useQueryClient();
  const storedUser = useCurrentUser();
  const { theme, setTheme, resolvedTheme } = useTheme();
  const sidebarCollapsed = useUiStore((state) => state.sidebarCollapsed);
  const setSidebarCollapsed = useUiStore((state) => state.setSidebarCollapsed);

  /* ---- Profile -------------------------------------------------------- */

  const profileQuery = useQuery({
    queryKey: queryKeys.auth.me,
    queryFn: () => authApi.me(),
    meta: { silenceError: true },
  });

  // The store's copy renders instantly on a reload; the query refreshes it.
  const user = profileQuery.data ?? storedUser;

  /* ---- Installations -------------------------------------------------- */

  const installationParams = { include_deleted: false };

  const installationsQuery = useQuery({
    queryKey: queryKeys.github.installations(installationParams),
    queryFn: () => githubApi.installations(installationParams),
    meta: { errorMessage: "Could not load your GitHub installations." },
  });

  const [syncingId, setSyncingId] = React.useState<string | null>(null);

  const sync = useMutation({
    mutationFn: (installation: Installation) => githubApi.syncInstallation(installation.id),
    onMutate: (installation) => {
      setSyncingId(installation.id);
    },
    onSuccess: (repositories, installation) => {
      toast.success(
        `${formatNumber(repositories.length)} ${repositories.length === 1 ? "repository" : "repositories"} tracked for ${installation.account_login}`,
      );
      // The sync rewrites the repository set for this installation, so every list page and
      // every repository detail derived from it is now stale.
      void queryClient.invalidateQueries({ queryKey: queryKeys.repositories.all });
      void queryClient.invalidateQueries({ queryKey: queryKeys.github.all });
    },
    meta: { errorMessage: "GitHub could not be reached. Nothing was changed." },
    onSettled: () => {
      setSyncingId(null);
    },
  });

  const install = useMutation({
    mutationFn: () => githubApi.installUrl("/settings"),
    meta: { errorMessage: "The GitHub App is not configured for this deployment." },
    onSuccess: (response) => {
      window.location.assign(response.url);
    },
  });

  const installations = installationsQuery.data ?? [];
  const installationsFailure =
    installationsQuery.error === null ? null : ApiRequestError.from(installationsQuery.error);

  const githubAccounts = installations
    .filter((entry) => entry.deleted_at === null || entry.deleted_at === undefined)
    .map((entry) => entry.account_login);

  /* ---- Render --------------------------------------------------------- */

  return (
    <div className="mx-auto w-full max-w-4xl space-y-6 p-4 sm:p-6">
      <header className="space-y-1">
        <h1 className="text-xl font-semibold tracking-tight text-foreground">Settings</h1>
        <p className="text-sm text-muted-foreground">
          Your account, the GitHub App installations that feed it, and how risk is weighted.
        </p>
      </header>

      {/* Profile ---------------------------------------------------------- */}
      <Section
        icon={UserRound}
        title="Profile"
        description="Read-only: identity comes from your GitHub account or your administrator."
      >
        {profileQuery.isLoading && user === null ? (
          <div className="flex items-center gap-4">
            <Skeleton className="size-10 rounded-full" />
            <div className="flex-1 space-y-2">
              <Skeleton className="h-4 w-40" />
              <Skeleton className="h-3 w-56" />
            </div>
          </div>
        ) : user === null ? (
          <Alert variant="destructive">
            <AlertTriangle aria-hidden="true" />
            <AlertTitle>Your profile could not be loaded</AlertTitle>
            <AlertDescription>
              {profileQuery.error === null
                ? "The session is present but the server returned nothing."
                : ApiRequestError.from(profileQuery.error).message}
            </AlertDescription>
          </Alert>
        ) : (
          <div className="space-y-4">
            <div className="flex items-center gap-4">
              <Avatar size="lg">
                {user.avatar_url === null || user.avatar_url === undefined ? null : (
                  <AvatarImage src={user.avatar_url} alt="" />
                )}
                <AvatarFallback>
                  {(user.full_name ?? user.email).slice(0, 2).toUpperCase()}
                </AvatarFallback>
              </Avatar>
              <div className="min-w-0">
                <p className="truncate text-sm font-medium text-foreground">
                  {user.full_name ?? user.github_login ?? user.email}
                </p>
                <p className="truncate text-sm text-muted-foreground">{user.email}</p>
              </div>
              {user.role === undefined ? null : (
                <Badge variant="secondary" className="ml-auto shrink-0 capitalize">
                  {user.role}
                </Badge>
              )}
            </div>

            <Separator />

            <dl className="divide-y divide-border">
              <Row label="GitHub">
                {/*
                  "Not linked" is the normal, permanent state and always looked like a
                  failure. CodeLens deliberately stores no per-user GitHub credential
                  (ADR-0012): the OAuth code GitHub sends during installation is thrown
                  away, and every repository call uses a short-lived installation token
                  minted from the App key. So there is nothing here to connect, and
                  saying "not linked" invited people to go looking for the button.
                */}
                {user.github_login === null || user.github_login === undefined ? (
                  <span className="text-muted-foreground">
                    Not stored — repository access comes from the GitHub App installation,
                    not from your account.
                  </span>
                ) : (
                  <a
                    href={`https://github.com/${user.github_login}`}
                    target="_blank"
                    rel="noreferrer noopener"
                    className="inline-flex items-center gap-1.5 rounded text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    @{user.github_login}
                    <ExternalLink className="size-3.5" aria-hidden="true" />
                  </a>
                )}
              </Row>
              <Row label="Status">
                {user.is_active === false ? (
                  <span className="text-destructive">Deactivated</span>
                ) : (
                  <span className="inline-flex items-center gap-1.5">
                    <CheckCircle2 className="size-3.5 text-risk-low" aria-hidden="true" />
                    Active
                  </span>
                )}
              </Row>
              <Row label="Last sign-in">
                <SimpleTooltip label={formatDateTime(user.last_login_at)}>
                  <span>{formatRelativeTime(user.last_login_at)}</span>
                </SimpleTooltip>
              </Row>
              <Row label="Member since">{formatDateTime(user.created_at)}</Row>
              <Row label="User id" mono>
                {user.id}
              </Row>
            </dl>
          </div>
        )}
      </Section>

      {/* Organization ----------------------------------------------------- */}
      <Section
        icon={Building2}
        title="Organization"
        description="Every repository, analysis and conversation belongs to exactly one tenant."
      >
        <dl className="divide-y divide-border">
          <Row label="Organization id" mono>
            {user?.organization_id ?? "—"}
          </Row>
          <Row label="GitHub accounts">
            {installationsQuery.isLoading ? (
              <Skeleton className="h-4 w-40" />
            ) : githubAccounts.length === 0 ? (
              <span className="text-muted-foreground">
                None — the GitHub App is not installed anywhere yet.
              </span>
            ) : (
              <span className="flex flex-wrap gap-1.5">
                {githubAccounts.map((login) => (
                  <Badge key={login} variant="secondary" className="font-normal">
                    {login}
                  </Badge>
                ))}
              </span>
            )}
          </Row>
          <Row label="Repositories">
            <Link
              to="/repositories"
              className="rounded text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Manage connected repositories
            </Link>
          </Row>
        </dl>
      </Section>

      {/* Installations ---------------------------------------------------- */}
      <Section
        icon={GithubMark}
        title="GitHub App installations"
        description="Syncing re-reads an installation's repository list and updates what CodeLens tracks."
        action={
          <Button
            variant="outline"
            size="sm"
            loading={install.isPending}
            onClick={() => {
              install.mutate();
            }}
          >
            <GithubMark aria-hidden="true" />
            Install
          </Button>
        }
      >
        {installationsQuery.isLoading ? (
          <div className="space-y-2">
            {[0, 1].map((index) => (
              <Skeleton key={index} className="h-10 rounded-md" />
            ))}
          </div>
        ) : installationsFailure !== null ? (
          <Alert variant="destructive">
            <AlertTriangle aria-hidden="true" />
            <AlertTitle>Installations could not be loaded</AlertTitle>
            <AlertDescription className="space-y-2">
              <p>{installationsFailure.message}</p>
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  void installationsQuery.refetch();
                }}
              >
                <RefreshCw aria-hidden="true" />
                Try again
              </Button>
            </AlertDescription>
          </Alert>
        ) : (
          <Table containerClassName="rounded-md border border-border">
            <TableHeader>
              <TableRow>
                <TableHead>Account</TableHead>
                <TableHead>Scope</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Installed</TableHead>
                <TableHead className="text-right">Actions</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {installations.length === 0 ? (
                <TableEmpty
                  colSpan={5}
                  icon={<GithubMark aria-hidden="true" />}
                  action={
                    <Button
                      size="sm"
                      loading={install.isPending}
                      onClick={() => {
                        install.mutate();
                      }}
                    >
                      Install the GitHub App
                    </Button>
                  }
                >
                  No installations yet. Repositories can also be connected from a public clone URL
                  without the App.
                </TableEmpty>
              ) : (
                installations.map((installation) => (
                  <TableRow key={installation.id}>
                    <TableCell>
                      <div className="flex min-w-0 flex-col">
                        <span className="truncate font-medium text-foreground">
                          {installation.account_login}
                        </span>
                        <span className="truncate text-xs text-muted-foreground">
                          {installation.account_type} · id{" "}
                          {formatNumber(installation.installation_id)}
                        </span>
                      </div>
                    </TableCell>
                    <TableCell className="text-muted-foreground">
                      {installation.repository_selection === "all"
                        ? "All repositories"
                        : installation.repository_selection === "selected"
                          ? "Selected repositories"
                          : (installation.repository_selection ?? "—")}
                    </TableCell>
                    <TableCell>
                      <InstallationStatus installation={installation} />
                    </TableCell>
                    <TableCell className="text-muted-foreground">
                      <SimpleTooltip label={formatDateTime(installation.created_at)}>
                        <span>{formatRelativeTime(installation.created_at)}</span>
                      </SimpleTooltip>
                    </TableCell>
                    <TableCell className="text-right">
                      <Button variant="ghost" size="sm" asChild>
                        {/*
                          Where the installation actually lives. Everything else on this
                          row is CodeLens's own record of it; people asked to confirm the
                          App really is on their GitHub account, and to reach the page
                          that grants or revokes repositories. Only GitHub can show that.
                          Org installations live under a different path than user ones.
                        */}
                        <a
                          href={
                            installation.account_type === "Organization"
                              ? `https://github.com/organizations/${installation.account_login}/settings/installations/${String(installation.installation_id)}`
                              : `https://github.com/settings/installations/${String(installation.installation_id)}`
                          }
                          target="_blank"
                          rel="noreferrer noopener"
                          aria-label={`View this installation on GitHub for ${installation.account_login}`}
                        >
                          <ExternalLink aria-hidden="true" />
                          View on GitHub
                        </a>
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        loading={sync.isPending && syncingId === installation.id}
                        disabled={sync.isPending && syncingId !== installation.id}
                        aria-label={`Import all repositories from ${installation.account_login}`}
                        onClick={() => {
                          sync.mutate(installation);
                        }}
                      >
                        <Plus aria-hidden="true" />
                        Import all
                      </Button>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        )}
      </Section>

      {/* Risk weights ----------------------------------------------------- */}
      <Section
        icon={Scale}
        title="Risk weights"
        description="Configured server-side. A repository can point at its own risk profile; these are the defaults."
      >
        <div className="space-y-4">
          <ul className="space-y-3">
            {RISK_FACTORS.map((factor) => {
              const weight = DEFAULT_RISK_WEIGHTS[factor.key];
              return (
                <li key={factor.key} className="space-y-1.5">
                  <div className="flex items-baseline justify-between gap-3">
                    <span className="text-sm font-medium text-foreground">{factor.label}</span>
                    <span className="shrink-0 font-mono text-xs tabular-nums text-muted-foreground">
                      {formatPercent(weight)}
                    </span>
                  </div>
                  <div
                    aria-hidden="true"
                    className="h-1.5 w-full overflow-hidden rounded-full bg-muted"
                  >
                    <div
                      className="h-full rounded-full bg-primary"
                      style={{ width: `${String(weight * 100)}%` }}
                    />
                  </div>
                  <p className="text-xs leading-relaxed text-muted-foreground">
                    {RISK_WEIGHT_RATIONALE[factor.key]}
                  </p>
                </li>
              );
            })}
          </ul>

          <Separator />

          <div className="space-y-2">
            <Label className="flex items-center gap-1.5 text-xs uppercase tracking-wide text-muted-foreground">
              <ShieldCheck className="size-3.5" aria-hidden="true" />
              Score bands
            </Label>
            <div className="flex flex-wrap gap-2">
              {(["low", "medium", "high", "critical"] as const).map((level, index, levels) => {
                const previous = index === 0 ? -1 : RISK_SCORE_BOUNDS[levels[index - 1] ?? "low"];
                const tone = riskTone(level);
                return (
                  <span
                    key={level}
                    className={cn(
                      "inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs font-medium",
                      tone.badge,
                    )}
                  >
                    <span className={cn("size-1.5 rounded-full", tone.dot)} aria-hidden="true" />
                    {tone.label}
                    <span className="font-mono tabular-nums opacity-80">
                      {previous + 1}–{RISK_SCORE_BOUNDS[level]}
                    </span>
                  </span>
                );
              })}
            </div>
            <p className="text-xs text-muted-foreground">
              Every component is scored <span className="font-mono">0–100</span>, weighted, and
              summed; the total lands in one of these bands (client-side thresholds live in{" "}
              <span className="font-mono">lib/risk.ts</span>, currently{" "}
              <span className="font-mono tabular-nums">
                {RISK_THRESHOLDS.low}/{RISK_THRESHOLDS.medium}/{RISK_THRESHOLDS.high}
              </span>
              ). Each analysed pull request carries its own{" "}
              <span className="font-mono">weights</span> and a per-component explanation, so a score
              can always be taken apart.
            </p>
          </div>
        </div>
      </Section>

      {/* Appearance -------------------------------------------------------- */}
      <Section
        icon={THEME_ICONS[theme]}
        title="Appearance"
        description="Stored in this browser only. Dark is the default; the shell is built for it."
      >
        <div className="space-y-5">
          <fieldset className="space-y-2">
            <legend className="text-xs uppercase tracking-wide text-muted-foreground">Theme</legend>
            <div className="flex flex-wrap gap-2" role="radiogroup" aria-label="Theme">
              {THEME_PREFERENCES.map((preference) => {
                const Icon = THEME_ICONS[preference];
                const selected = theme === preference;
                return (
                  <button
                    key={preference}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    onClick={() => {
                      setTheme(preference);
                    }}
                    className={cn(
                      "flex h-9 items-center gap-2 rounded-md border px-3 text-sm font-medium transition-colors",
                      "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background",
                      selected
                        ? "border-primary/40 bg-primary/10 text-foreground"
                        : "border-border text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                    )}
                  >
                    <Icon className="size-4" aria-hidden="true" />
                    {THEME_LABELS[preference]}
                  </button>
                );
              })}
            </div>
            <p className="text-xs text-muted-foreground">
              {theme === "system"
                ? `Following this device, which currently asks for ${resolvedTheme}.`
                : `Pinned to ${resolvedTheme}, whatever this device prefers.`}
            </p>
          </fieldset>

          <Separator />

          <div className="flex items-start justify-between gap-4">
            <div className="min-w-0 space-y-1">
              <Label
                htmlFor="sidebar-collapsed"
                className="flex items-center gap-1.5 text-sm font-medium"
              >
                <PanelLeft className="size-4 text-muted-foreground" aria-hidden="true" />
                Start with the sidebar collapsed
              </Label>
              <p className="text-xs text-muted-foreground">
                The icon rail keeps every destination one click away while giving the graph and the
                editor the width they need.
              </p>
            </div>
            <Switch
              id="sidebar-collapsed"
              checked={sidebarCollapsed}
              onCheckedChange={setSidebarCollapsed}
            />
          </div>
        </div>
      </Section>
    </div>
  );
}
