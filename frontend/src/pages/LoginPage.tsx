/* eslint-disable react-refresh/only-export-components -- `readRedirectTarget` is the other half of the `state.from` contract that `RequireAuth` writes, and it lives here rather than in the router so nothing has to import the router back. */
/**
 * Sign in, or create the first account for an organization.
 *
 * ## Why "Continue with GitHub" is not an OAuth button
 *
 * It looks like one, and on most products it would be. Here it is not, and the difference
 * matters enough to spell out. `GET /github/install` is an **authenticated** endpoint: it
 * mints a signed `state` token bound to the caller's organization, and
 * `GET /github/callback` refuses any installation whose `state` is missing, forged or
 * expired (`backend/app/api/v1/github.py`). The GitHub App install therefore *attaches an
 * installation to an existing tenant* — it cannot create a session, and a URL assembled
 * client-side from an app slug would arrive at the callback with no valid state and be
 * rejected.
 *
 * So the button starts a two-step flow instead of pretending to be one step. It moves the
 * form into "create an account" mode and says why; the moment registration succeeds — and a
 * token exists — it fetches the real install URL and hands the browser to GitHub. No doomed
 * request is ever sent, and nothing on screen promises a sign-in path that does not exist.
 *
 * If the install call comes back 503 `github_not_configured`, the new account still works:
 * repositories connected from a public clone URL index, graph and analyse without the App
 * (build contract section 15), so the failure is reported and the flow lands in the app
 * rather than dead-ending.
 *
 * ## Validation
 *
 * `react-hook-form` is not a dependency, so the form is controlled state with explicit
 * checks. The password rule mirrors the server's (`at least 8 characters containing a letter
 * and a digit`) and is enforced only when registering — imposing it on sign-in would lock
 * out anyone whose password predates the rule, and the server is the authority anyway.
 * Server-side 422 details are mapped back onto the inputs through `loc`, so a field error
 * from Pydantic lands on the field it is about.
 */

import { useMutation } from "@tanstack/react-query";
import { AlertTriangle, ArrowRight, Eye, EyeOff, Loader2 } from "lucide-react";
import { GithubMark } from "@/components/common/GithubMark";
import * as React from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";

import { auth as authApi, github as githubApi } from "@/api";
import { ApiRequestError } from "@/api/client";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { useTheme } from "@/hooks/useTheme";
import { APP_NAME } from "@/lib/constants";
import { cn } from "@/lib/utils";
import { useAuthStore, useIsAuthenticated } from "@/stores/authStore";
import type { TokenResponse } from "@/types";

/** Which half of the form is showing. */
type Mode = "signin" | "signup";

/** Per-field messages, keyed by the input's name. */
type FieldErrors = Partial<
  Record<"email" | "password" | "full_name" | "organization_name", string>
>;

/** Where a successful sign-in goes when nothing was remembered. */
const DEFAULT_TARGET = "/";

/** Where a brand-new account goes: it owns nothing yet, so start at "connect a repository". */
const NEW_ACCOUNT_TARGET = "/repositories";

/** Deliberately loose — the server is the authority, this only catches typos. */
const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** Mirror of the server's rule, so the first attempt is not wasted on a 422. */
const PASSWORD_RULE = /^(?=.*[A-Za-z])(?=.*\d).{8,}$/;

/**
 * Read the path `RequireAuth` remembered, out of `useLocation().state`.
 *
 * Router state is `any`, so this narrows it back to something honest and refuses anything
 * that is not a same-origin path — a `state` carrying an absolute URL must never become a
 * redirect target.
 */
export function readRedirectTarget(state: unknown): string | null {
  if (typeof state !== "object" || state === null) {
    return null;
  }
  const from = (state as { from?: unknown }).from;
  if (typeof from !== "string" || !from.startsWith("/") || from.startsWith("//")) {
    return null;
  }
  return from.startsWith("/login") ? null : from;
}

/** Pull `{field: message}` out of a 422's Pydantic detail array. */
function fieldErrorsFrom(error: unknown): FieldErrors {
  const apiError = ApiRequestError.from(error);
  const collected: FieldErrors = {};
  for (const detail of apiError.fieldErrors) {
    const location = detail.loc ?? [];
    const last = location[location.length - 1];
    if (typeof last !== "string") {
      continue;
    }
    if (
      last === "email" ||
      last === "password" ||
      last === "full_name" ||
      last === "organization_name"
    ) {
      collected[last] = detail.msg;
    }
  }
  return collected;
}

/** One labelled input plus its error slot. */
function Field({
  id,
  label,
  hint,
  error,
  children,
}: {
  id: string;
  label: string;
  hint?: string;
  error?: string | undefined;
  children: React.ReactNode;
}): React.JSX.Element {
  return (
    <div className="space-y-1.5">
      <div className="flex items-baseline justify-between gap-2">
        <Label htmlFor={id}>{label}</Label>
        {hint === undefined ? null : <span className="text-xs text-muted-foreground">{hint}</span>}
      </div>
      {children}
      {error === undefined ? null : (
        <p id={`${id}-error`} className="text-xs text-destructive" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}

export default function LoginPage(): React.JSX.Element {
  useTheme();

  const location = useLocation();
  const navigate = useNavigate();
  const isAuthenticated = useIsAuthenticated();
  const loginWithToken = useAuthStore((state) => state.loginWithToken);

  const [mode, setMode] = React.useState<Mode>("signin");
  // "github" means: once an account exists, keep going to the App install screen.
  const [intent, setIntent] = React.useState<"app" | "github">("app");
  // Set the moment registration succeeds on the GitHub path. It suppresses the
  // "already signed in, go away" redirect below, which would otherwise unmount this page
  // the instant the token lands and cancel the install request mid-flight.
  const [githubHandoff, setGithubHandoff] = React.useState(false);
  const [email, setEmail] = React.useState("");
  const [password, setPassword] = React.useState("");
  const [fullName, setFullName] = React.useState("");
  const [organizationName, setOrganizationName] = React.useState("");
  const [showPassword, setShowPassword] = React.useState(false);
  const [localErrors, setLocalErrors] = React.useState<FieldErrors>({});
  const [notice, setNotice] = React.useState<string | null>(null);

  const emailRef = React.useRef<HTMLInputElement>(null);

  const redirectTarget = readRedirectTarget(location.state);

  const install = useMutation({
    mutationFn: () => githubApi.installUrl(NEW_ACCOUNT_TARGET),
    meta: { silenceError: true },
    onSuccess: (response) => {
      // Leaves the SPA entirely: GitHub renders its install screen next.
      window.location.assign(response.url);
    },
    // No `onError` redirect: the account exists and works without the App, so the failure
    // is shown here with an explicit way onward rather than flashing past on a navigation.
  });

  const submit = useMutation({
    mutationFn: async (): Promise<TokenResponse> =>
      mode === "signup"
        ? authApi.register({
            email: email.trim(),
            password,
            full_name: fullName.trim() === "" ? null : fullName.trim(),
            organization_name: organizationName.trim() === "" ? null : organizationName.trim(),
          })
        : authApi.login({ email: email.trim(), password }),
    // The form shows the failure inline; a toast on top of that is noise.
    meta: { silenceError: true },
    onSuccess: (data) => {
      loginWithToken(data);
      if (mode === "signup" && intent === "github") {
        // The token is in the store — and therefore in localStorage, which is where the
        // request interceptor reads it — so the install URL can finally be minted.
        setGithubHandoff(true);
        install.mutate();
        return;
      }
      void navigate(redirectTarget ?? (mode === "signup" ? NEW_ACCOUNT_TARGET : DEFAULT_TARGET), {
        replace: true,
      });
    },
  });

  // A signed-in visitor who navigated here by hand belongs back in the app — unless we are
  // deliberately holding the page open to hand the browser to GitHub.
  if (isAuthenticated && !githubHandoff) {
    return <Navigate to={redirectTarget ?? DEFAULT_TARGET} replace />;
  }

  const switchMode = (next: Mode): void => {
    setMode(next);
    setIntent("app");
    setGithubHandoff(false);
    setLocalErrors({});
    setNotice(null);
    submit.reset();
    install.reset();
  };

  const validate = (): FieldErrors => {
    const errors: FieldErrors = {};
    const trimmedEmail = email.trim();
    if (trimmedEmail === "") {
      errors.email = "Enter your email address.";
    } else if (!EMAIL_PATTERN.test(trimmedEmail)) {
      errors.email = "That does not look like an email address.";
    }
    if (password === "") {
      errors.password = "Enter your password.";
    } else if (mode === "signup" && !PASSWORD_RULE.test(password)) {
      errors.password = "At least 8 characters, including a letter and a digit.";
    }
    return errors;
  };

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    setNotice(null);
    const errors = validate();
    setLocalErrors(errors);
    if (Object.keys(errors).length > 0) {
      return;
    }
    submit.mutate();
  };

  const handleGitHub = (): void => {
    // The install URL cannot be minted before a token exists (see the module docstring), so
    // register first and continue to GitHub from `submit`'s success handler.
    setMode("signup");
    setIntent("github");
    setLocalErrors({});
    submit.reset();
    install.reset();
    setNotice(
      "CodeLens connects to GitHub as an App, and the install link is signed for your organization, so your account comes first. GitHub's install screen opens straight after.",
    );
    emailRef.current?.focus();
  };

  const serverErrors = fieldErrorsFrom(submit.error);
  const errors: FieldErrors = { ...serverErrors, ...localErrors };
  const submitFailure = submit.error === null ? null : ApiRequestError.from(submit.error);
  const installFailure = install.error === null ? null : ApiRequestError.from(install.error);

  const isSignup = mode === "signup";
  // A registration that continues to GitHub keeps the button busy across both requests.
  const busy = submit.isPending || install.isPending;

  // Field-level 422s are already shown on the fields; the banner is for everything else.
  const bannerTitle =
    installFailure !== null
      ? "GitHub is not connected"
      : isSignup
        ? "Could not create the account"
        : "Could not sign in";
  const bannerMessage =
    installFailure !== null
      ? `Your account was created, but the GitHub install link could not be minted: ${installFailure.message}`
      : submitFailure !== null && Object.keys(serverErrors).length === 0
        ? submitFailure.message
        : null;

  return (
    <div className="relative flex min-h-dvh items-center justify-center overflow-hidden bg-background px-4 py-10">
      {/* A single wash of the primary token, not a marketing gradient. */}
      <div
        aria-hidden="true"
        className={cn(
          "pointer-events-none absolute inset-0",
          "bg-[radial-gradient(70%_55%_at_50%_-10%,hsl(var(--primary)/0.16),transparent_70%)]",
        )}
      />
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-x-0 bottom-0 h-64 bg-[radial-gradient(50%_100%_at_50%_100%,hsl(var(--chart-2)/0.08),transparent_75%)]"
      />

      <div className="relative w-full max-w-md">
        {/* Brand ---------------------------------------------------------- */}
        <div className="mb-6 flex flex-col items-center gap-3 text-center">
          <span
            aria-hidden="true"
            className="flex size-10 items-center justify-center rounded-lg bg-primary font-mono text-sm font-semibold text-primary-foreground shadow-panel"
          >
            CL
          </span>
          <div className="space-y-1">
            <h1 className="text-lg font-semibold tracking-tight text-foreground">{APP_NAME}</h1>
            <p className="text-balance text-sm text-muted-foreground">
              Pull request risk, dependency impact and missing tests — read the analysis on the PR,
              come here to dig into it.
            </p>
          </div>
        </div>

        {/* Card ----------------------------------------------------------- */}
        <div className="rounded-lg border border-border bg-card p-6 shadow-panel">
          <div className="mb-5 space-y-1">
            <h2 className="text-base font-semibold tracking-tight text-card-foreground">
              {isSignup ? "Create an account" : "Sign in"}
            </h2>
            <p className="text-sm text-muted-foreground">
              {isSignup
                ? "Your account owns a new organization. Connect repositories once it exists."
                : "Use the email and password for your CodeLens organization."}
            </p>
          </div>

          {/* GitHub ------------------------------------------------------- */}
          <Button
            type="button"
            variant="outline"
            className="w-full justify-center"
            disabled={busy}
            onClick={handleGitHub}
          >
            <GithubMark aria-hidden="true" />
            Continue with GitHub
          </Button>
          <p className="mt-2 text-xs leading-relaxed text-muted-foreground">
            GitHub is connected as an App after sign-in, so the install link can be signed for your
            organization.
          </p>

          <div className="my-5 flex items-center gap-3">
            <Separator className="flex-1" />
            <span className="text-xs uppercase tracking-wide text-muted-foreground">or</span>
            <Separator className="flex-1" />
          </div>

          {notice === null ? null : (
            <Alert className="mb-4">
              <AlertDescription>{notice}</AlertDescription>
            </Alert>
          )}

          {bannerMessage === null ? null : (
            <Alert variant="destructive" className="mb-4">
              <AlertTriangle aria-hidden="true" />
              <AlertTitle>{bannerTitle}</AlertTitle>
              <AlertDescription className="space-y-2">
                <p>{bannerMessage}</p>
                {installFailure === null ? null : (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      void navigate(NEW_ACCOUNT_TARGET, { replace: true });
                    }}
                  >
                    Continue without GitHub
                    <ArrowRight aria-hidden="true" />
                  </Button>
                )}
              </AlertDescription>
            </Alert>
          )}

          {/* Hand-off ----------------------------------------------------- */}
          {githubHandoff && installFailure === null ? (
            <p
              role="status"
              aria-live="polite"
              className="flex items-center gap-2 text-sm text-muted-foreground"
            >
              <Loader2 className="size-4 shrink-0 animate-spin" aria-hidden="true" />
              Account created. Opening GitHub&rsquo;s install screen&hellip;
            </p>
          ) : null}

          {/* Form --------------------------------------------------------- */}
          {githubHandoff ? null : (
            <form onSubmit={handleSubmit} noValidate className="space-y-4">
              <Field id="email" label="Email" error={errors.email}>
                <Input
                  id="email"
                  ref={emailRef}
                  type="email"
                  name="email"
                  value={email}
                  autoComplete="email"
                  autoFocus
                  spellCheck={false}
                  placeholder="you@example.com"
                  invalid={errors.email !== undefined}
                  aria-describedby={errors.email === undefined ? undefined : "email-error"}
                  onChange={(event) => {
                    setEmail(event.target.value);
                  }}
                />
              </Field>

              <Field
                id="password"
                label="Password"
                hint={isSignup ? "8+ chars, a letter and a digit" : undefined}
                error={errors.password}
              >
                <div className="relative">
                  <Input
                    id="password"
                    type={showPassword ? "text" : "password"}
                    name="password"
                    value={password}
                    autoComplete={isSignup ? "new-password" : "current-password"}
                    className="pr-10"
                    invalid={errors.password !== undefined}
                    aria-describedby={errors.password === undefined ? undefined : "password-error"}
                    onChange={(event) => {
                      setPassword(event.target.value);
                    }}
                  />
                  <button
                    type="button"
                    aria-label={showPassword ? "Hide password" : "Show password"}
                    aria-pressed={showPassword}
                    onClick={() => {
                      setShowPassword((current) => !current);
                    }}
                    className={cn(
                      "absolute inset-y-0 right-0 flex w-10 items-center justify-center rounded-r-md text-muted-foreground",
                      "transition-colors hover:text-foreground",
                      "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    )}
                  >
                    {showPassword ? (
                      <EyeOff className="size-4" aria-hidden="true" />
                    ) : (
                      <Eye className="size-4" aria-hidden="true" />
                    )}
                  </button>
                </div>
              </Field>

              {isSignup ? (
                <>
                  <Field id="full_name" label="Your name" hint="optional" error={errors.full_name}>
                    <Input
                      id="full_name"
                      type="text"
                      name="full_name"
                      value={fullName}
                      autoComplete="name"
                      placeholder="Ada Lovelace"
                      invalid={errors.full_name !== undefined}
                      onChange={(event) => {
                        setFullName(event.target.value);
                      }}
                    />
                  </Field>

                  <Field
                    id="organization_name"
                    label="Organization"
                    hint="optional"
                    error={errors.organization_name}
                  >
                    <Input
                      id="organization_name"
                      type="text"
                      name="organization_name"
                      value={organizationName}
                      autoComplete="organization"
                      placeholder="Derived from your email if left blank"
                      invalid={errors.organization_name !== undefined}
                      onChange={(event) => {
                        setOrganizationName(event.target.value);
                      }}
                    />
                  </Field>
                </>
              ) : null}

              <Button type="submit" className="w-full justify-center" loading={busy}>
                {busy ? null : <ArrowRight aria-hidden="true" />}
                {isSignup ? "Create account" : "Sign in"}
              </Button>
            </form>
          )}

          {/* Mode toggle -------------------------------------------------- */}
          {githubHandoff ? null : (
            <p className="mt-5 text-center text-sm text-muted-foreground">
              {isSignup ? "Already have an account?" : "No account yet?"}{" "}
              <button
                type="button"
                onClick={() => {
                  switchMode(isSignup ? "signin" : "signup");
                }}
                className={cn(
                  "rounded font-medium text-primary underline-offset-4 hover:underline",
                  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                )}
              >
                {isSignup ? "Sign in" : "Create an account"}
              </button>
            </p>
          )}
        </div>

        <p className="mt-4 text-center text-xs text-muted-foreground">
          Analysis never executes your code — every repository is parsed, never run.
        </p>
      </div>
    </div>
  );
}
