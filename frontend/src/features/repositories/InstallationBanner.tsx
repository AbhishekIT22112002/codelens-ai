/* eslint-disable react-refresh/only-export-components -- `isGithubNotConfigured` is the predicate this banner is built around, and `ConnectRepositoryDialog` needs the identical test to decide whether to offer the installation tab at all. Exporting it here keeps one definition of "the App is not configured" rather than two that can drift. */
/**
 * "CodeLens is not installed on GitHub yet" — and what that does and does not cost you.
 *
 * ## Two different absences
 *
 * `GET /github/installations` answers **200 with an empty list** when the deployment has no
 * GitHub App credentials, deliberately: an empty state is the truth, and a 503 there would
 * paint an error page over a supported configuration. So an empty installation list alone
 * cannot tell you *why* it is empty. The install-flow endpoint can:
 * `GET /github/install` returns `503 github_not_configured` when the App credentials are
 * missing, and a URL when they are not. This banner asks that question and says one of two
 * things:
 *
 * - **No installation yet, App configured** — here is the button that installs it.
 * - **App not configured** — the operator has not set `GITHUB_APP_ID` and friends. That is
 *   build-contract section 15's credential-free mode, **not** a failure: repositories still
 *   connect from `owner/name` or a public clone URL, index, and answer every question in the
 *   dashboard. Only webhook-driven PR reviews, check runs and inline comments need the App.
 *
 * The parent decides *whether* to show the banner (typically when the installation list comes
 * back empty); this component decides *what it says*.
 */

import { AlertTriangle, ExternalLink, Link2, Loader2 } from "lucide-react";
import { GithubMark } from "@/components/common/GithubMark";
import * as React from "react";

import { ApiRequestError } from "@/api/client";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useInstallUrl } from "@/hooks/useRepositories";
import { cn } from "@/lib/utils";

/** Where the browser returns to after the GitHub install flow. */
const DEFAULT_REDIRECT_PATH = "/repositories";

/** The env block an operator has to fill in, quoted from `.env.example`. */
const REQUIRED_ENV_VARS = ["GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "GITHUB_WEBHOOK_SECRET"];

/**
 * Whether a rejection means "this deployment has no GitHub App credentials".
 *
 * The API answers `503` with `code="github_not_configured"` from the install and webhook
 * endpoints. Either signal is accepted, because a reverse proxy can swallow the body of a 503
 * and leave only the status.
 */
export function isGithubNotConfigured(error: unknown): boolean {
  if (error === null || error === undefined) {
    return false;
  }
  const apiError = ApiRequestError.from(error);
  return apiError.code === "github_not_configured" || apiError.status === 503;
}

/** Props for {@link InstallationBanner}. */
export interface InstallationBannerProps {
  /** Dashboard path to land on after installing. Default `"/repositories"`. */
  redirectTo?: string;
  /** Drop the prose to one line — for use inside a dialog. Default `false`. */
  compact?: boolean;
  /** Offer "connect from a clone URL instead" as a secondary action. */
  onConnectByUrl?: () => void;
  className?: string;
}

export function InstallationBanner({
  redirectTo = DEFAULT_REDIRECT_PATH,
  compact = false,
  onConnectByUrl,
  className,
}: InstallationBannerProps): React.JSX.Element {
  const installUrl = useInstallUrl(redirectTo);
  const notConfigured = isGithubNotConfigured(installUrl.error);

  /* ---- Loading ---------------------------------------------------------- */

  if (installUrl.isPending) {
    return (
      <Alert
        role="note"
        className={cn("space-y-2", className)}
        aria-busy
        aria-label="Checking the GitHub App"
      >
        <GithubMark aria-hidden />
        <Skeleton className="h-4 w-56" />
        {compact ? null : <Skeleton className="h-3 w-full max-w-md" />}
      </Alert>
    );
  }

  /* ---- The App is not configured on this deployment --------------------- */

  if (notConfigured) {
    return (
      <Alert role="note" variant="warning" className={className}>
        <AlertTriangle aria-hidden />
        <AlertTitle>The GitHub App is not configured on this deployment</AlertTitle>
        <AlertDescription className="space-y-3">
          <p>
            Automatic pull-request reviews, check runs and inline comments need a GitHub App.
            Everything else works without one: connect a repository by <code>owner/name</code> or
            from a public clone URL, index it, and explore its graph, risk and hotspots.
          </p>
          {compact ? null : (
            <p className="text-muted-foreground">
              To enable the App, set{" "}
              {REQUIRED_ENV_VARS.map((name, index) => (
                <React.Fragment key={name}>
                  {index === 0 ? null : ", "}
                  <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px] text-foreground">
                    {name}
                  </code>
                </React.Fragment>
              ))}{" "}
              in the API environment and restart it. The walk-through — creating the App, its
              permissions, and the webhook URL — is in{" "}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px] text-foreground">
                docs/github-app.md
              </code>
              .
            </p>
          )}
          {onConnectByUrl === undefined ? null : (
            <Button variant="outline" size="sm" onClick={onConnectByUrl}>
              <Link2 aria-hidden />
              Connect from a clone URL instead
            </Button>
          )}
        </AlertDescription>
      </Alert>
    );
  }

  /* ---- Some other failure ---------------------------------------------- */

  if (installUrl.isError) {
    return (
      <Alert role="note" variant="destructive" className={className}>
        <AlertTriangle aria-hidden />
        <AlertTitle>Could not reach the GitHub install endpoint</AlertTitle>
        <AlertDescription className="space-y-3">
          <p>{installUrl.error.message}</p>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              void installUrl.refetch();
            }}
          >
            Try again
          </Button>
        </AlertDescription>
      </Alert>
    );
  }

  /* ---- Configured, but not installed anywhere yet ---------------------- */

  const url = installUrl.data?.url;

  return (
    <Alert role="note" className={className}>
      <GithubMark aria-hidden />
      {/*
        "Install" was only ever half the story, and the wrong half for anyone who had
        already installed the App. An installation is recorded against ONE CodeLens
        organisation, so a second account -- a colleague signing up, or the same person
        starting a fresh org -- has no installation of its own even though the App is
        sitting on their GitHub account already. They were told to install something they
        could see was installed, with no hint that the button would work anyway.
      */}
      <AlertTitle>Connect the CodeLens GitHub App</AlertTitle>
      <AlertDescription className="space-y-3">
        <p>
          The App is how CodeLens sees your pull requests: it delivers the webhooks that start an
          analysis and posts the risk summary, check run and inline comments back onto the PR
          itself. It authenticates per installation with short-lived tokens and never asks for
          write access to your code.
        </p>
        <p className="text-muted-foreground">
          Already installed it on your GitHub account? Use this anyway — installations belong to
          one CodeLens organisation at a time, and GitHub will simply link the existing one to
          this account rather than installing it twice.
        </p>
        {compact ? null : (
          <p className="text-muted-foreground">
            You choose which repositories it can see during installation, and you can change that
            list on GitHub at any time. Nothing is analysed until you connect a repository here.
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            disabled={url === undefined}
            onClick={() => {
              if (url !== undefined) {
                // A full navigation, not a new tab: GitHub sends the browser back to
                // `redirectTo` through the signed callback, and that round trip is the flow.
                window.location.assign(url);
              }
            }}
          >
            {url === undefined ? (
              <Loader2 className="animate-spin" aria-hidden />
            ) : (
              <GithubMark aria-hidden />
            )}
            Continue on GitHub
            <ExternalLink aria-hidden />
          </Button>
          {onConnectByUrl === undefined ? null : (
            <Button variant="ghost" size="sm" onClick={onConnectByUrl}>
              <Link2 aria-hidden />
              Or connect a public repository by URL
            </Button>
          )}
        </div>
      </AlertDescription>
    </Alert>
  );
}
