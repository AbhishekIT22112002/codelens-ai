/**
 * Everything `PATCH /repositories/{id}` and `DELETE /repositories/{id}` can actually change.
 *
 * Three groups, in ascending order of consequence: the analysis switches, the risk profile the
 * repository is scored against, and the delete.
 *
 * ## PATCH semantics this form has to respect
 *
 * The endpoint is a true PATCH — an omitted key is left alone and an explicit `null` clears the
 * column — with one sharp edge: **`settings` is replaced, not merged.** So the draft-PR toggle
 * sends the whole blob with one key changed, never `{analyze_drafts: …}` on its own, which
 * would silently drop every other key. `analyze_drafts` is not decoration: it is read by
 * `_analyze_drafts` in `app/services/github/webhook.py`, and it is the only key in `settings`
 * the backend interprets today.
 *
 * ## Why the risk profile is an id and not a menu of names
 *
 * `risk_profiles` is a real table with a name, weights and thresholds — but no endpoint serves
 * it. `docs/openapi.json` has 39 paths and none of them lists or creates a risk profile, so
 * there is nothing to populate a dropdown from and inventing labels would be a lie. What the
 * API does support is exactly two states, and both are offered here: **inherit** (`null` — the
 * organization's default profile, else the global built-in, else the engine's own
 * `DEFAULT_WEIGHTS`) and **pin** (a profile id, validated by the server against the profiles
 * this tenant may use — an id belonging to another organization is a 404, not a silent
 * acceptance).
 *
 * ## Roles
 *
 * PATCH and DELETE both require **admin** or **owner**. A member sees the current values,
 * read-only, and is told why — a control that produces a 403 on click is worse than one that is
 * visibly not theirs.
 */

import { AlertTriangle, Scale, ShieldAlert, Sliders, Trash2 } from "lucide-react";
import * as React from "react";
import { useNavigate } from "react-router-dom";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { useAuth } from "@/hooks/useAuth";
import { useDeleteRepository, useUpdateRepository } from "@/hooks/useRepositories";
import { cn } from "@/lib/utils";
import type { Repository } from "@/types";

/** The one key in `repositories.settings` the backend reads. */
const ANALYZE_DRAFTS_KEY = "analyze_drafts";

/** Canonical 8-4-4-4-12 UUID, so a typo is caught before it becomes a 404. */
const UUID_PATTERN = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;

/** The two states `risk_profile_id` can be in. */
type RiskProfileMode = "inherit" | "pinned";

/** Props for {@link RepositorySettings}. */
export interface RepositorySettingsProps {
  repository: Repository;
  /**
   * Called after a successful delete. When omitted the component navigates to
   * `/repositories` itself, because the page it was rendered on no longer has a subject.
   */
  onDeleted?: () => void;
  className?: string;
}

/** Read the draft-PR opt-in the way `_analyze_drafts` does on the server. */
function readAnalyzeDrafts(settings: Record<string, unknown> | undefined): boolean {
  const value = settings?.[ANALYZE_DRAFTS_KEY];
  if (typeof value === "string") {
    return ["1", "true", "yes", "on"].includes(value.trim().toLowerCase());
  }
  return value === true;
}

/** A labelled row with its explanation and its control. */
function SettingRow({
  id,
  title,
  description,
  control,
  className,
}: {
  id: string;
  title: string;
  description: React.ReactNode;
  control: React.ReactNode;
  className?: string;
}): React.JSX.Element {
  return (
    <div className={cn("flex items-start justify-between gap-4 py-3", className)}>
      <div className="min-w-0">
        <Label htmlFor={id}>{title}</Label>
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{description}</p>
      </div>
      <div className="shrink-0 pt-0.5">{control}</div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Danger zone                                                                */
/* -------------------------------------------------------------------------- */

function DeleteDialog({
  repository,
  open,
  onOpenChange,
  onDeleted,
}: {
  repository: Repository;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDeleted?: () => void;
}): React.JSX.Element {
  const navigate = useNavigate();
  const [typed, setTyped] = React.useState("");

  const remove = useDeleteRepository({
    onSuccess: () => {
      onOpenChange(false);
      setTyped("");
      if (onDeleted === undefined) {
        navigate("/repositories", { replace: true });
      } else {
        onDeleted();
      }
    },
  });

  const confirmed = typed.trim() === repository.full_name;

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!remove.isPending) {
          onOpenChange(next);
          if (!next) {
            setTyped("");
          }
        }
      }}
    >
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-destructive">
            <ShieldAlert className="size-4" aria-hidden />
            Delete {repository.name}
          </DialogTitle>
          <DialogDescription>
            This cannot be undone. Every version, file, symbol, relationship, pull request,
            analysis, finding, job, impact analysis and assistant conversation derived from this
            repository is deleted with it.
          </DialogDescription>
        </DialogHeader>

        <Alert role="note">
          <AlertTriangle aria-hidden />
          <AlertTitle>You may want to pause instead</AlertTitle>
          <AlertDescription>
            Turning <span className="font-medium">Analyse automatically</span> off stops all new
            work and keeps the whole index and its history.
          </AlertDescription>
        </Alert>

        <div className="space-y-1.5">
          <Label htmlFor="delete-confirm">
            Type <span className="font-mono text-foreground">{repository.full_name}</span> to
            confirm
          </Label>
          <Input
            id="delete-confirm"
            value={typed}
            autoComplete="off"
            spellCheck={false}
            className="font-mono text-sm"
            aria-describedby="delete-confirm-hint"
            onChange={(event) => {
              setTyped(event.target.value);
            }}
          />
          <p id="delete-confirm-hint" className="text-xs text-muted-foreground">
            The full name, exactly — owner included.
          </p>
        </div>

        {remove.isError ? (
          <Alert variant="destructive">
            <AlertTriangle aria-hidden />
            <AlertTitle>The repository was not deleted</AlertTitle>
            <AlertDescription>{remove.error.message}</AlertDescription>
          </Alert>
        ) : null}

        <DialogFooter>
          <Button
            variant="ghost"
            disabled={remove.isPending}
            onClick={() => {
              onOpenChange(false);
              setTyped("");
            }}
          >
            Cancel
          </Button>
          <Button
            variant="destructive"
            disabled={!confirmed}
            loading={remove.isPending}
            onClick={() => {
              remove.mutate({
                repositoryId: repository.id,
                fullName: repository.full_name,
              });
            }}
          >
            {remove.isPending ? null : <Trash2 aria-hidden />}
            Delete permanently
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/* -------------------------------------------------------------------------- */
/* Settings                                                                   */
/* -------------------------------------------------------------------------- */

export function RepositorySettings({
  repository,
  onDeleted,
  className,
}: RepositorySettingsProps): React.JSX.Element {
  const { user } = useAuth();
  const canWrite = user?.role === "owner" || user?.role === "admin";

  const update = useUpdateRepository();
  const [deleteOpen, setDeleteOpen] = React.useState(false);

  /* ---- Risk profile draft ---------------------------------------------- */

  const pinnedId = repository.risk_profile_id ?? null;
  const [mode, setMode] = React.useState<RiskProfileMode>(pinnedId === null ? "inherit" : "pinned");
  const [profileId, setProfileId] = React.useState(pinnedId ?? "");

  // The repository can change under us — another tab, a sync, a completed job. Re-seed the draft
  // from the server's value whenever the stored pin changes, so the form never shows a stale
  // "unsaved" state that was actually saved.
  React.useEffect(() => {
    setMode(pinnedId === null ? "inherit" : "pinned");
    setProfileId(pinnedId ?? "");
  }, [pinnedId]);

  const trimmedProfileId = profileId.trim();
  const profileIdValid = UUID_PATTERN.test(trimmedProfileId);
  const profileDirty =
    mode === "inherit" ? pinnedId !== null : trimmedProfileId !== (pinnedId ?? "");
  const canSaveProfile =
    canWrite && profileDirty && (mode === "inherit" || profileIdValid) && !update.isPending;

  const analysisEnabled = repository.analysis_enabled !== false;
  const analyzeDrafts = readAnalyzeDrafts(repository.settings);

  /* ---- Writers --------------------------------------------------------- */

  const setAnalysisEnabled = (next: boolean): void => {
    update.mutate({
      repositoryId: repository.id,
      body: { analysis_enabled: next },
    });
  };

  const setAnalyzeDrafts = (next: boolean): void => {
    // `settings` is replaced wholesale by the server, so the whole blob travels every time.
    update.mutate({
      repositoryId: repository.id,
      body: { settings: { ...(repository.settings ?? {}), [ANALYZE_DRAFTS_KEY]: next } },
    });
  };

  const saveProfile = (): void => {
    update.mutate({
      repositoryId: repository.id,
      body: {
        risk_profile_id: mode === "inherit" ? null : trimmedProfileId,
      },
    });
  };

  return (
    <div className={cn("space-y-4", className)}>
      {canWrite ? null : (
        <Alert role="note">
          <AlertTriangle aria-hidden />
          <AlertTitle>Read-only</AlertTitle>
          <AlertDescription>
            Changing a repository&apos;s analysis configuration, or deleting it, needs the{" "}
            <span className="font-medium">admin</span> or <span className="font-medium">owner</span>{" "}
            role. Your role is <span className="font-medium">{user?.role ?? "member"}</span>.
          </AlertDescription>
        </Alert>
      )}

      {/* Analysis --------------------------------------------------------- */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Sliders className="size-4 text-muted-foreground" aria-hidden />
            Analysis
          </CardTitle>
          <CardDescription>
            What CodeLens does on its own, without anyone opening this dashboard.
          </CardDescription>
        </CardHeader>
        <CardContent className="divide-y divide-border">
          <SettingRow
            id="setting-analysis-enabled"
            title="Analyse automatically"
            description="Index new commits on the default branch and review every pull request as it opens or updates. Off leaves the repository connected and its index intact — analysis then only happens when you ask for it here."
            control={
              <Switch
                id="setting-analysis-enabled"
                checked={analysisEnabled}
                disabled={!canWrite || update.isPending}
                onCheckedChange={setAnalysisEnabled}
                aria-label="Analyse automatically"
              />
            }
          />
          <SettingRow
            id="setting-analyze-drafts"
            title="Include draft pull requests"
            description="Draft PRs are skipped by default: they change constantly and a review of an unfinished branch is noise. Turn this on for teams that open a draft first and want risk feedback from the first push."
            control={
              <Switch
                id="setting-analyze-drafts"
                checked={analyzeDrafts}
                disabled={!canWrite || update.isPending || !analysisEnabled}
                onCheckedChange={setAnalyzeDrafts}
                aria-label="Include draft pull requests"
              />
            }
          />
        </CardContent>
      </Card>

      {/* Risk profile ----------------------------------------------------- */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Scale className="size-4 text-muted-foreground" aria-hidden />
            Risk profile
          </CardTitle>
          <CardDescription>
            Which set of weights and score thresholds this repository&apos;s pull requests are
            scored with.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="setting-risk-profile-mode">Profile</Label>
            <Select
              value={mode}
              disabled={!canWrite}
              onValueChange={(next) => {
                setMode(next === "pinned" ? "pinned" : "inherit");
              }}
            >
              <SelectTrigger id="setting-risk-profile-mode" className="sm:max-w-sm">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="inherit">Inherit the organization default</SelectItem>
                <SelectItem value="pinned">Pin a specific profile</SelectItem>
              </SelectContent>
            </Select>
            <p className="text-xs leading-relaxed text-muted-foreground">
              {mode === "inherit"
                ? "Resolved at scoring time: the organization's default profile, then the global built-in one, then the risk engine's own defaults. Nothing breaks if none exists."
                : "The pin wins over both defaults. The server re-checks it against the profiles this organization may use, so an id from another tenant is rejected rather than honoured."}
            </p>
          </div>

          {mode === "pinned" ? (
            <div className="space-y-1.5">
              <Label htmlFor="setting-risk-profile-id" required>
                Profile id
              </Label>
              <Input
                id="setting-risk-profile-id"
                value={profileId}
                disabled={!canWrite}
                autoComplete="off"
                spellCheck={false}
                placeholder="00000000-0000-0000-0000-000000000000"
                className="font-mono text-sm sm:max-w-sm"
                invalid={trimmedProfileId !== "" && !profileIdValid}
                aria-describedby="setting-risk-profile-id-hint"
                onChange={(event) => {
                  setProfileId(event.target.value);
                }}
              />
              <p id="setting-risk-profile-id-hint" className="text-xs text-muted-foreground">
                {trimmedProfileId !== "" && !profileIdValid
                  ? "That is not a UUID."
                  : "A UUID. Risk profiles are created out of band — the API has no endpoint that lists them, so there is no menu to choose from here."}
              </p>
            </div>
          ) : null}

          {update.isError ? (
            <Alert variant="destructive">
              <AlertTriangle aria-hidden />
              <AlertTitle>
                {update.error.isNotFound
                  ? "No such repository or risk profile"
                  : "The change was not saved"}
              </AlertTitle>
              <AlertDescription>{update.error.message}</AlertDescription>
            </Alert>
          ) : null}

          <div className="flex items-center gap-2">
            <Button
              size="sm"
              disabled={!canSaveProfile}
              loading={update.isPending && profileDirty}
              onClick={saveProfile}
            >
              Save profile
            </Button>
            {profileDirty ? (
              <Button
                variant="ghost"
                size="sm"
                disabled={update.isPending}
                onClick={() => {
                  setMode(pinnedId === null ? "inherit" : "pinned");
                  setProfileId(pinnedId ?? "");
                }}
              >
                Discard
              </Button>
            ) : (
              <span className="text-xs text-muted-foreground">
                {pinnedId === null ? (
                  "Inheriting."
                ) : (
                  <>
                    Pinned to <span className="font-mono">{pinnedId}</span>.
                  </>
                )}
              </span>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Danger zone ------------------------------------------------------ */}
      <Card className="border-destructive/30">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-destructive">
            <ShieldAlert className="size-4" aria-hidden />
            Danger zone
          </CardTitle>
          <CardDescription>Irreversible, and it takes the analysis history with it.</CardDescription>
        </CardHeader>
        <CardContent>
          <Separator className="mb-4 bg-destructive/20" />
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="min-w-0">
              <p className="text-sm font-medium text-foreground">Delete this repository</p>
              <p className="mt-1 text-xs text-muted-foreground">
                Deletes{" "}
                <span className="font-mono text-foreground">{repository.full_name}</span> and every
                version, symbol, pull request, finding and conversation derived from it. To stop
                analysing it without losing the index, switch{" "}
                <span className="font-medium">Analyse automatically</span> off instead.
              </p>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              {repository.is_active === false ? (
                <Badge variant="warning">Already disconnected</Badge>
              ) : null}
              <Button
                variant="destructive"
                size="sm"
                disabled={!canWrite}
                onClick={() => {
                  setDeleteOpen(true);
                }}
              >
                <Trash2 aria-hidden />
                Delete…
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>

      <DeleteDialog
        repository={repository}
        open={deleteOpen}
        onOpenChange={setDeleteOpen}
        onDeleted={onDeleted}
      />
    </div>
  );
}
