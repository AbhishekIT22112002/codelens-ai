#!/usr/bin/env bash
# ==============================================================================
# CodeLens AI — sandbox driver.
#
#   ./sandbox.sh preflight              prove which AWS account we are on
#   ./sandbox.sh apply                  package the repo + terraform apply
#   ./sandbox.sh status                 how far first boot has got
#   ./sandbox.sh logs [service]         docker compose logs from the box
#   ./sandbox.sh set-secret NAME=X VALUE=Y | FILE=path
#   ./sandbox.sh reload                 re-render .env from SSM, restart
#   ./sandbox.sh redeploy               push new code, rebuild, restart
#   ./sandbox.sh stop | start           pause/resume billing on the instance
#   ./sandbox.sh shell                  interactive shell via SSM
#   ./sandbox.sh bedrock-check          prove Bedrock is usable by this account
#   ./sandbox.sh outputs                terraform outputs
#   ./sandbox.sh destroy                tear the whole thing down
#
# There is no Makefile because `make` is not installed on this machine.
# ==============================================================================
set -euo pipefail

# ------------------------------------------------------------------------------
# Git Bash rewrites arguments that look like Unix paths into Windows paths before
# handing them to a native .exe. SSM parameter names start with "/", so without
# suppressing that, `--name /codelens/sandbox/GEMINI_API_KEY` reaches the AWS CLI
# as `C:/Program Files/Git/codelens/sandbox/GEMINI_API_KEY`.
#
# Suppressed for `aws` ONLY, via this wrapper. Setting MSYS_NO_PATHCONV globally
# also breaks every other native binary this script calls: `git -C /c/...` and
# `zip /c/...` both stop resolving, because those paths DO need converting.
# ------------------------------------------------------------------------------
# PYTHONIOENCODING: the AWS CLI writes command output using the Windows console
# codepage (cp1252 here), so a single UTF-8 character in a remote log -- an arrow
# from a docker build, say -- aborts the whole call with a UnicodeEncodeError
# rather than printing the log.
awsx() {
  MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' PYTHONIOENCODING=utf-8 PYTHONUTF8=1     command aws "$@"
}

# Scoping that suppression to awsx only works if it is not ALREADY set in the
# environment. An inherited MSYS_NO_PATHCONV=1 -- easily left exported from an earlier
# aws command in the same shell -- silently breaks `git -C /c/...` and `zip /c/...`,
# whose paths DO need converting, and package() then fails with
# `fatal: cannot change to '/c/...'`. Drop it so this script behaves identically
# whatever the caller exported.
unset MSYS_NO_PATHCONV MSYS2_ARG_CONV_EXCL

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

# ------------------------------------------------------------------------------
# Account safety. Not advisory.
#
#   113892880337  anand-admin           WORK. Never touched by this project.
#   913771848281  personal-account-iam  the target.
#
# Terraform enforces this too (provider allowed_account_ids), but this check runs
# first so a wrong credential is a one-line error rather than a provider stack
# trace, and so the plain `aws` calls below are covered as well.
# ------------------------------------------------------------------------------
EXPECTED_ACCOUNT="913771848281"
FORBIDDEN_ACCOUNT="113892880337"
export AWS_PROFILE="${AWS_PROFILE_OVERRIDE:-codelens-personal}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_DEFAULT_REGION="$AWS_REGION"

# Terraform is not on PATH on this machine; it was installed to C:\Users\abhis\tools.
TERRAFORM="$(command -v terraform || true)"
[ -n "$TERRAFORM" ] || TERRAFORM="/c/Users/abhis/tools/terraform.exe"

red()  { printf '\033[31m%s\033[0m\n' "$*"; }
grn()  { printf '\033[32m%s\033[0m\n' "$*"; }
ylw()  { printf '\033[33m%s\033[0m\n' "$*"; }
die()  { red "ERROR: $*"; exit 1; }

require_tf() {
  [ -x "$TERRAFORM" ] || command -v "$TERRAFORM" >/dev/null 2>&1 \
    || die "terraform not found. Expected on PATH or at /c/Users/abhis/tools/terraform.exe"
}

preflight() {
  local identity account arn
  identity="$(awsx sts get-caller-identity --output json 2>/dev/null)" \
    || die "profile '$AWS_PROFILE' cannot authenticate. Create it with the two 'aws configure set' commands in README.md."

  account="$(printf '%s' "$identity" | python -c 'import json,sys; print(json.load(sys.stdin)["Account"])')"
  arn="$(printf '%s' "$identity" | python -c 'import json,sys; print(json.load(sys.stdin)["Arn"])')"

  if [ "$account" = "$FORBIDDEN_ACCOUNT" ]; then
    red "=============================================================="
    red " STOP. Profile '$AWS_PROFILE' resolves to the WORK account"
    red " $FORBIDDEN_ACCOUNT ($arn)."
    red " This project must never deploy there. Nothing was run."
    red "=============================================================="
    exit 1
  fi

  [ "$account" = "$EXPECTED_ACCOUNT" ] \
    || die "profile '$AWS_PROFILE' resolves to account $account, expected $EXPECTED_ACCOUNT ($arn)"

  grn "account $account  ($arn)  region $AWS_REGION  profile $AWS_PROFILE"
}

# ------------------------------------------------------------------------------
# Package the repository for upload.
#
# The WORKING TREE, not HEAD. A sandbox exists to test changes before they are
# committed, so `git archive HEAD` would quietly ship the wrong code -- you would
# edit a provider, redeploy, and watch the old behaviour.
#
# `git ls-files` rather than a recursive zip because it keeps .gitignore
# authoritative: node_modules, .venv, dist and -- critically -- .env cannot be
# swept into S3 by accident, and there is no exclusion list to keep in sync.
# Untracked files are deliberately NOT shipped; `git add` them first.
# ------------------------------------------------------------------------------
package() {
  local repo_root archive count untracked
  repo_root="$(git -C "$HERE" rev-parse --show-toplevel)"
  archive="$HERE/build/source.zip"

  mkdir -p "$HERE/build"
  rm -f "$archive"

  # -X drops the platform extra-fields; without it the zip is not reproducible and
  # its etag changes on every run, forcing a pointless S3 upload each apply.
  (
    cd "$repo_root" \
      && git ls-files -z --cached --exclude-standard | xargs -0 zip -q -X "$archive"
  )

  count="$(unzip -l "$archive" | tail -1 | awk '{print $2}')"
  grn "packaged working tree -> build/source.zip ($count files, $(du -h "$archive" | cut -f1))"

  untracked="$(git -C "$repo_root" ls-files --others --exclude-standard -- backend frontend analyzer ml)"
  if [ -n "$untracked" ]; then
    ylw "note: these files are untracked and were NOT packaged (git add them to ship them):"
    printf '%s\n' "$untracked" | sed 's/^/       /'
  fi
}

tf() { require_tf; "$TERRAFORM" "$@"; }

instance_id() {
  tf output -raw instance_id 2>/dev/null || die "no instance yet -- run ./sandbox.sh apply first"
}

# ------------------------------------------------------------------------------
# Run a command on the instance through SSM. No SSH, no inbound port.
# ------------------------------------------------------------------------------
remote() {
  local script="$1" wait_seconds="${2:-120}" iid cmd status params

  iid="$(instance_id)"

  # JSON, not the `commands=...` shorthand. The shorthand parser splits on commas
  # and chokes on quotes, so any real shell command -- `echo "x"`, or a docker
  # compose invocation with a comma-separated queue list -- fails to parse before
  # it is ever sent. Building the JSON with python also handles the escaping.
  #
  # The command goes in on STDIN, never as an argument. Git Bash rewrites any
  # argument that looks like a Unix path before handing it to a native .exe, so
  # `remote '/opt/codelens/bootstrap/redeploy.sh'` reached python -- and therefore
  # the instance -- as "C:/Program Files/Git/opt/codelens/...", which failed on the
  # box with the memorable `C:/Program: No such file or directory`. stdin is not
  # path-converted, so this is immune regardless of what the command looks like.
  params="$(printf '%s' "$script" \
    | python -c 'import json,sys; print(json.dumps({"commands": [sys.stdin.read()]}))')"

  cmd="$(awsx ssm send-command \
    --instance-ids "$iid" \
    --document-name AWS-RunShellScript \
    --comment "codelens-sandbox" \
    --timeout-seconds 3600 \
    --parameters "$params" \
    --query 'Command.CommandId' --output text)" \
    || die "send-command failed. Is the instance registered with SSM yet? It takes a couple of minutes after boot."

  local waited=0
  while :; do
    status="$(awsx ssm get-command-invocation --command-id "$cmd" --instance-id "$iid" \
      --query 'Status' --output text 2>/dev/null || echo Pending)"
    case "$status" in
      Success|Failed|Cancelled|TimedOut) break ;;
    esac
    [ "$waited" -ge "$wait_seconds" ] && break
    sleep 5
    waited=$((waited + 5))
  done

  awsx ssm get-command-invocation --command-id "$cmd" --instance-id "$iid" \
    --query 'StandardOutputContent' --output text
  awsx ssm get-command-invocation --command-id "$cmd" --instance-id "$iid" \
    --query 'StandardErrorContent' --output text >&2

  [ "$status" = "Success" ] || ylw "command status: $status"
}

usage() { sed -n '3,20p' "$0" | sed 's/^# \{0,1\}//'; }

# ------------------------------------------------------------------------------

cmd="${1:-help}"
shift || true

case "$cmd" in

  preflight) preflight ;;

  package) package ;;

  init)
    preflight
    tf init "$@"
    ;;

  plan)
    preflight
    package
    tf plan "$@"
    ;;

  apply)
    preflight
    package
    tf apply "$@"
    ;;

  outputs)
    tf output "$@"
    ;;

  # ----------------------------------------------------------------------------
  # First boot writes its progress to /opt/codelens/STATUS. Poll it from here
  # rather than watching a console log.
  # ----------------------------------------------------------------------------
  status)
    preflight
    echo "--- /opt/codelens/STATUS ---"
    remote 'cat /opt/codelens/STATUS 2>/dev/null || echo "not created yet (cloud-init still running)"' 60
    echo "--- containers ---"
    remote 'cd /opt/codelens/app 2>/dev/null && docker compose -f docker-compose.yml -f docker-compose.sandbox.yml ps 2>/dev/null || echo "compose not started yet"' 60
    ;;

  # Follow the bootstrap log instead of the status one-liner.
  bootstrap-log)
    preflight
    remote 'tail -n 120 /var/log/codelens-bootstrap.log' 60
    ;;

  logs)
    preflight
    svc="${1:-}"
    remote "cd /opt/codelens/app && docker compose -f docker-compose.yml -f docker-compose.sandbox.yml logs --tail=200 --no-color $svc" 90
    ;;

  # ----------------------------------------------------------------------------
  # Write a credential into SSM Parameter Store.
  #
  #   ./sandbox.sh set-secret NAME=GEMINI_API_KEY VALUE=AIza...
  #   ./sandbox.sh set-secret NAME=GITHUB_APP_PRIVATE_KEY FILE=./key.pem
  #
  # The value never touches disk here and never enters Terraform state: the
  # parameter is declared with ignore_changes so a later apply leaves it alone.
  # ----------------------------------------------------------------------------
  set-secret)
    preflight
    NAME=""; VALUE=""; FILE=""
    for kv in "$@"; do
      case "$kv" in
        NAME=*)  NAME="${kv#NAME=}"   ;;
        VALUE=*) VALUE="${kv#VALUE=}" ;;
        FILE=*)  FILE="${kv#FILE=}"   ;;
        *) die "unrecognised argument '$kv' (expected NAME=, VALUE= or FILE=)" ;;
      esac
    done

    [ -n "$NAME" ] || die "NAME= is required"

    if [ -n "$FILE" ]; then
      [ -f "$FILE" ] || die "no such file: $FILE"
      awsx ssm put-parameter \
        --name "/codelens/sandbox/$NAME" \
        --type SecureString \
        --overwrite \
        --value "file://$FILE" >/dev/null
    else
      [ -n "$VALUE" ] || die "VALUE= or FILE= is required"
      awsx ssm put-parameter \
        --name "/codelens/sandbox/$NAME" \
        --type SecureString \
        --overwrite \
        --value "$VALUE" >/dev/null
    fi

    grn "set /codelens/sandbox/$NAME"
    ylw "run './sandbox.sh reload' to apply it to the running services"
    ;;

  # Show which credentials are still unset, without printing any of them.
  secrets)
    preflight
    awsx ssm get-parameters-by-path --path /codelens/sandbox --recursive --with-decryption \
      --query 'Parameters[].{name:Name,set:Value}' --output json \
    | python -c '
import json, sys
for p in sorted(json.load(sys.stdin), key=lambda p: p["name"]):
    name = p["name"].rsplit("/", 1)[-1]
    value = p["set"]
    state = "NOT SET" if value in ("", "unset") else f"set ({len(value)} chars)"
    print(f"  {name:<26} {state}")
'
    ;;

  # Re-render .env from SSM and recreate any container whose environment changed.
  # Does not rebuild images -- use this after set-secret.
  reload)
    preflight
    remote '/opt/codelens/bootstrap/render-env.sh --reload' 300
    ;;

  # Push new code and rebuild. Volumes (database, Qdrant) survive.
  redeploy)
    preflight
    package
    tf apply -auto-approve
    ylw "rebuilding on the instance; this takes several minutes"
    remote '/opt/codelens/bootstrap/redeploy.sh' 2400
    ;;

  stop)
    preflight
    awsx ec2 stop-instances --instance-ids "$(instance_id)" >/dev/null
    grn "stopping. The EBS volume (~\$0.11/day) and the Elastic IP (~\$0.12/day) keep charging; compute does not."
    ;;

  start)
    preflight
    awsx ec2 start-instances --instance-ids "$(instance_id)" >/dev/null
    grn "starting. Containers come back on their own (restart: unless-stopped); the Elastic IP is unchanged."
    ;;

  shell)
    preflight
    iid="$(instance_id)"
    command -v session-manager-plugin >/dev/null 2>&1 || {
      red "session-manager-plugin is not installed, so an interactive shell cannot open."
      echo "Install it:  winget install Amazon.SessionManagerPlugin"
      echo "Meanwhile, run one-off commands with:  ./sandbox.sh exec '<command>'"
      exit 1
    }
    awsx ssm start-session --target "$iid"
    ;;

  exec)
    preflight
    [ $# -gt 0 ] || die "usage: ./sandbox.sh exec '<shell command>'"
    remote "$*" 600
    ;;

  destroy)
    preflight
    ylw "This deletes the instance, the volume, the database and the Elastic IP."
    ylw "SSM parameters are deleted too -- save the GitHub App private key first if you want to reuse it."
    tf destroy "$@"
    ;;

  # ----------------------------------------------------------------------------
  # Is Bedrock actually usable by this account?
  #
  # Three separate things have to be true and they fail in confusingly similar
  # ways, so this checks each one and says which is missing:
  #
  #   1. the Anthropic USE CASE DETAILS form has been submitted (one-off, per
  #      account) -- until then every invoke returns ResourceNotFoundException
  #      with a message about the form;
  #   2. MODEL ACCESS is granted for the specific model -- otherwise
  #      AccessDeniedException;
  #   3. the model is invoked through an INFERENCE PROFILE id (the "us." prefix),
  #      not a bare "anthropic." model id.
  # ----------------------------------------------------------------------------
  bedrock-check)
    preflight
    model="${1:-us.anthropic.claude-sonnet-5}"

    echo "--- ACTIVE Anthropic inference profiles in $AWS_REGION ---"
    awsx bedrock list-inference-profiles \
      --query 'inferenceProfileSummaries[?contains(inferenceProfileId, `anthropic`) && status==`ACTIVE`].inferenceProfileId' \
      --output text 2>/dev/null | tr '\t' '\n' | grep '^us\.' | sed 's/^/  /' \
      || ylw "  could not list inference profiles (needs bedrock:ListInferenceProfiles)"

    echo
    echo "--- invoking $model ---"
    body='{"anthropic_version":"bedrock-2023-05-31","max_tokens":16,"temperature":0,"messages":[{"role":"user","content":"Reply with exactly: OK"}]}'
    out="$(mktemp)"
    if err="$(awsx bedrock-runtime invoke-model \
        --model-id "$model" \
        --content-type application/json \
        --accept application/json \
        --cli-binary-format raw-in-base64-out \
        --body "$body" \
        "$out" 2>&1 >/dev/null)"; then
      grn "  INVOKE OK"
      python -c "
import json,sys
b=json.load(open(sys.argv[1],encoding='utf-8'))
print('  reply :', ''.join(p.get('text','') for p in b.get('content',[])).strip())
u=b.get('usage',{})
print('  tokens: in', u.get('input_tokens'), 'out', u.get('output_tokens'))
" "$out"
      rm -f "$out"
    else
      rm -f "$out"
      red "  INVOKE FAILED"
      echo "$err" | sed 's/^/    /' | head -6
      echo
      case "$err" in
        *"use case details"*)
          ylw "  CAUSE: the one-off Anthropic use case details form has not been submitted."
          echo  "  FIX:   https://$AWS_REGION.console.aws.amazon.com/bedrock/home?region=$AWS_REGION#/modelaccess"
          echo  "         Submit the use case form, enable the Anthropic models, wait ~15 min."
          ;;
        *AccessDenied*)
          ylw "  CAUSE: model access is not granted for this model, or the caller lacks bedrock:InvokeModel."
          echo  "  FIX:   https://$AWS_REGION.console.aws.amazon.com/bedrock/home?region=$AWS_REGION#/modelaccess"
          ;;
        *ResourceNotFound*|*ValidationException*)
          ylw "  CAUSE: wrong model id, or a bare model id where an inference profile is required."
          echo  "  FIX:   pick one of the 'us.' ids listed above."
          ;;
      esac
      exit 1
    fi
    ;;

  help|--help|-h) usage ;;

  *) die "unknown command '$cmd' (try ./sandbox.sh help)" ;;
esac
