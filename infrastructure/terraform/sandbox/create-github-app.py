#!/usr/bin/env python3
"""Create the CodeLens GitHub App and load its credentials straight into SSM.

Uses GitHub's App Manifest flow rather than the manual form in SETUP.md section
3.1. The difference matters: the manual route means transcribing an App ID, a
client id, a client secret and a webhook secret by hand, and downloading a .pem
that GitHub will never show again. The manifest flow returns all five in one API
response, so nothing is typed and nothing can be mistyped.

How it works:

    1. This script serves a page on 127.0.0.1 that POSTs a manifest to GitHub.
    2. You review the App on github.com and press "Create GitHub App".
    3. GitHub redirects back here with a one-time code.
    4. The code is exchanged for the App's credentials.
    5. They are written to SSM Parameter Store as SecureStrings.

The App is created as PUBLIC so it can be installed on any repository or
organisation, not only ones owned by the account that created it. Flip that with
--private if you only ever want your own repositories.

Usage:

    python create-github-app.py --url https://1-2-3-4.sslip.io
    python create-github-app.py --url https://... --name my-codelens --reload
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 8765

# Exactly the permissions SETUP.md section 3.1 asks for and no more. None of
# these grants write access to repository contents: CodeLens reads code and
# writes reviews, check runs and comments.
PERMISSIONS = {
    "contents": "read",         # clone the repository, read files at a commit
    "metadata": "read",         # mandatory; repository listing
    "pull_requests": "write",   # read the diff, post summary and inline comments
    "checks": "write",          # create and update the "CodeLens AI" check run
    "statuses": "read",         # correlate with other CI
    "members": "read",          # optional: map installations to organisations
    "emails": "read",           # optional: user profile
}

# Only events that can actually be SUBSCRIBED to.
#
# SETUP.md section 3.1 also lists `installation` and `installation_repositories`, and
# putting them here is rejected outright:
#
#   Error Default events unsupported: installation and installation_repositories
#
# They are lifecycle events that GitHub delivers to every App's webhook whether it
# asks for them or not, so there is nothing to subscribe to. The app still receives
# them -- app/api/v1/webhooks.py handles them exactly as before.
EVENTS = [
    "pull_request",  # the core trigger: opened, synchronize, reopened, closed
    "push",          # refreshes the baseline index so PR analysis stays incremental
]

SSM_PREFIX = "/codelens/sandbox"


def build_manifest(public_url: str, app_name: str, public: bool) -> dict:
    """The App registration, derived entirely from the deployment's own URL."""
    return {
        "name": app_name,
        "url": public_url,
        "description": (
            "CodeLens AI reviews pull requests: static analysis plus an LLM, "
            "posted back as a check run and inline comments."
        ),
        "public": public,
        # Where GitHub delivers events. Must match the running deployment.
        "hook_attributes": {
            "url": f"{public_url}/api/v1/webhooks/github",
            "active": True,
        },
        # Where GitHub sends the one-time code for THIS script (not the app).
        "redirect_url": f"http://{LISTEN_HOST}:{LISTEN_PORT}/callback",
        # Where GitHub sends users after the OAuth login flow. Must match
        # GITHUB_OAUTH_REDIRECT_URI in the deployment exactly, or login fails
        # with redirect_uri_mismatch.
        "callback_urls": [f"{public_url}/api/v1/github/callback"],
        "setup_url": f"{public_url}/settings/installations",
        "request_oauth_on_install": True,
        "setup_on_update": True,
        "default_permissions": PERMISSIONS,
        "default_events": EVENTS,
    }


FORM_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Creating the CodeLens GitHub App</title>
<style>
 body{{font:16px/1.6 system-ui,sans-serif;margin:4rem auto;max-width:38rem;padding:0 1rem;color:#111}}
 code{{background:#f4f4f5;padding:.1rem .3rem;border-radius:3px}}
 button{{font:inherit;padding:.6rem 1.2rem;border-radius:6px;border:1px solid #999;cursor:pointer}}
</style></head>
<body>
<h2>Creating the CodeLens GitHub App</h2>
<p>Sending you to GitHub to confirm. Review the permissions there, then press
<strong>Create GitHub App</strong>.</p>
<form id="f" method="post" action="{action}">
  <input type="hidden" name="manifest" value='{manifest}'>
  <button type="submit">Continue to GitHub</button>
</form>
<p style="color:#666">If nothing happens, press the button.</p>
<script>document.getElementById("f").submit();</script>
</body></html>
"""

DONE_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font:16px/1.6 system-ui,sans-serif;margin:4rem auto;max-width:38rem;padding:0 1rem}}</style>
</head><body><h2>{title}</h2><p>{body}</p>
<p style="color:#666">You can close this tab and return to the terminal.</p>
</body></html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    """Two routes: the auto-submitting form, and GitHub's redirect back."""

    manifest_json: str = ""
    state: str = ""
    owner: str | None = None
    result: dict | None = None
    error: str | None = None
    done = threading.Event()

    def log_message(self, *args):  # noqa: D102 - silence the default access log
        pass

    def _send(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/":
            # A personal App is created under /settings/apps/new; an org App under
            # /organizations/<org>/settings/apps/new.
            action = (
                f"https://github.com/organizations/{Handler.owner}/settings/apps/new"
                if Handler.owner
                else "https://github.com/settings/apps/new"
            )
            action = f"{action}?state={Handler.state}"
            self._send(200, FORM_PAGE.format(
                action=action,
                manifest=Handler.manifest_json.replace("'", "&#39;"),
            ))
            return

        if parsed.path == "/callback":
            params = urllib.parse.parse_qs(parsed.query)
            code = (params.get("code") or [None])[0]
            state = (params.get("state") or [None])[0]

            # The state check is what stops an unrelated page from driving this
            # local server into converting a code it did not request.
            if state != Handler.state:
                Handler.error = "state mismatch; refusing to convert the code"
                self._send(400, DONE_PAGE.format(title="Rejected", body=Handler.error))
                Handler.done.set()
                return

            if not code:
                Handler.error = "GitHub returned no code (App creation was cancelled?)"
                self._send(400, DONE_PAGE.format(title="Cancelled", body=Handler.error))
                Handler.done.set()
                return

            try:
                Handler.result = convert_manifest(code)
                self._send(200, DONE_PAGE.format(
                    title="App created",
                    body=f"<strong>{Handler.result['name']}</strong> is registered. "
                         "Credentials are being written to AWS SSM Parameter Store.",
                ))
            except Exception as exc:  # noqa: BLE001 - surfaced to the operator
                Handler.error = str(exc)
                self._send(500, DONE_PAGE.format(title="Conversion failed", body=str(exc)))

            Handler.done.set()
            return

        self._send(404, DONE_PAGE.format(title="Not found", body="No such path."))


def convert_manifest(code: str) -> dict:
    """Exchange the one-time code for the App's credentials.

    This is the only chance to obtain the private key: GitHub returns the PEM
    here and never again.
    """
    request = urllib.request.Request(
        f"https://api.github.com/app-manifests/{code}/conversions",
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "codelens-sandbox-setup",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"GitHub returned {exc.code}: {detail}") from exc


def put_parameter(name: str, value: str, profile: str, region: str) -> None:
    """Write one SecureString parameter.

    The value goes via a temporary file and a file:// reference rather than on
    argv: an App private key on a command line is readable by any other process
    on the machine for as long as the call runs. The file is mode 0600 and is
    deleted in a finally block.
    """
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".tmp",
                                         delete=False, newline="\n")
    try:
        os.chmod(handle.name, 0o600)
        handle.write(value)
        handle.close()

        subprocess.run(
            [
                "aws", "ssm", "put-parameter",
                "--name", f"{SSM_PREFIX}/{name}",
                "--type", "SecureString",
                "--overwrite",
                "--value", f"file://{handle.name}",
                "--profile", profile,
                "--region", region,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass


def assert_account(profile: str, region: str, expected: str) -> None:
    """Refuse to touch anything unless the profile resolves to the right account."""
    out = subprocess.run(
        ["aws", "sts", "get-caller-identity", "--output", "json",
         "--profile", profile, "--region", region],
        check=True, capture_output=True, text=True,
    )
    identity = json.loads(out.stdout)
    account = identity["Account"]

    if account == "113892880337":
        sys.exit(
            f"REFUSING: profile '{profile}' resolves to the WORK account {account}\n"
            f"({identity['Arn']}). This project must never write there."
        )
    if account != expected:
        sys.exit(
            f"REFUSING: profile '{profile}' resolves to account {account}, "
            f"expected {expected} ({identity['Arn']})."
        )
    print(f"  AWS account {account} ({identity['Arn']})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True,
                        help="Public URL of the deployment, e.g. https://1-2-3-4.sslip.io "
                             "(terraform output -raw dashboard_url)")
    parser.add_argument("--name", default=None,
                        help="App name; must be unique across GitHub. "
                             "Default: codelens-ai-<random>")
    parser.add_argument("--owner", default=None,
                        help="Create under this ORGANISATION instead of your personal account.")
    parser.add_argument("--private", action="store_true",
                        help="Create a private App (installable only on repositories owned "
                             "by the creating account). Default is public, so it can be "
                             "installed on any repository.")
    parser.add_argument("--profile", default="codelens-personal")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--account", default="913771848281",
                        help="Expected AWS account id; the script aborts on any other.")
    parser.add_argument("--no-browser", action="store_true",
                        help="Do not open a browser. Print the URL and wait -- used when "
                             "something else is driving the browser.")
    parser.add_argument("--reload", action="store_true",
                        help="Run ./sandbox.sh reload afterwards so the running services "
                             "pick the credentials up immediately.")
    args = parser.parse_args()

    public_url = args.url.rstrip("/")
    if not public_url.startswith("https://"):
        print(f"warning: {public_url} is not https. GitHub accepts http webhook URLs, "
              f"but the OAuth login flow should not run in the clear.", file=sys.stderr)

    app_name = args.name or f"codelens-ai-{secrets.token_hex(3)}"

    print("Checking AWS credentials before creating anything on GitHub...")
    assert_account(args.profile, args.region, args.account)

    Handler.manifest_json = json.dumps(
        build_manifest(public_url, app_name, public=not args.private)
    )
    Handler.state = secrets.token_urlsafe(24)
    Handler.owner = args.owner

    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((LISTEN_HOST, LISTEN_PORT), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        start_url = f"http://{LISTEN_HOST}:{LISTEN_PORT}/"
        print()
        print(f"  App name     {app_name}")
        print(f"  Visibility   {'private' if args.private else 'public (installable anywhere)'}")
        print(f"  Owner        {args.owner or 'your personal account'}")
        print(f"  Webhook      {public_url}/api/v1/webhooks/github")
        print(f"  Callback     {public_url}/api/v1/github/callback")
        print()
        print(f"Opening {start_url}")
        print("Press 'Create GitHub App' on the page that appears, then come back here.")
        print()

        if not args.no_browser:
            try:
                webbrowser.open(start_url)
            except Exception:  # noqa: BLE001 - headless is fine, the URL is printed
                pass

        if not Handler.done.wait(timeout=600):
            httpd.shutdown()
            sys.exit("Timed out after 10 minutes waiting for GitHub to redirect back.")

        httpd.shutdown()

    if Handler.error or not Handler.result:
        sys.exit(f"Failed: {Handler.error}")

    app = Handler.result

    # Order matters only for readability; each write is independent.
    values = {
        "GITHUB_APP_ID": str(app["id"]),
        "GITHUB_CLIENT_ID": app["client_id"],
        "GITHUB_CLIENT_SECRET": app["client_secret"],
        "GITHUB_WEBHOOK_SECRET": app["webhook_secret"],
        "GITHUB_APP_PRIVATE_KEY": app["pem"],
    }

    print("Writing credentials to SSM Parameter Store:")
    for name, value in values.items():
        put_parameter(name, value, args.profile, args.region)
        print(f"  {SSM_PREFIX}/{name}")

    # The PEM is irrecoverable from GitHub. It is in SSM now, but a local copy
    # costs nothing and saves a re-key if the parameter is ever lost.
    pem_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "build", f"{app['slug']}.private-key.pem")
    os.makedirs(os.path.dirname(pem_path), exist_ok=True)
    with open(pem_path, "w", encoding="utf-8") as handle:
        handle.write(app["pem"])
    os.chmod(pem_path, 0o600)

    print()
    print(f"App        {app['name']}  (id {app['id']})")
    print(f"Settings   {app['html_url']}")
    print(f"Install    {app['html_url'].replace('/settings/apps/', '/apps/')}/installations/new")
    print(f"Key backup {pem_path}   (gitignored)")
    print()

    if args.reload:
        print("Reloading the deployment so it picks up the credentials...")
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sandbox.sh")

        # Plain "bash" on Windows resolves to WSL's bash before Git Bash, and WSL
        # cannot see this filesystem the same way -- it fails with
        #     execvpe(/bin/bash) failed: No such file or directory
        # after the credentials are already written, which looks like a hang. Prefer
        # Git Bash explicitly and fall back to whatever is on PATH.
        candidates = [
            r"C:\Program Files\Gitinash.exe",
            r"C:\Program Files (x86)\Gitinash.exe",
            shutil.which("bash") or "bash",
        ]
        shell = next((c for c in candidates if os.path.exists(c)), candidates[-1])

        result = subprocess.run([shell, script, "reload"], check=False)
        if result.returncode != 0:
            print("Reload did not run cleanly. Do it by hand: ./sandbox.sh reload")
    else:
        print("Next:  ./sandbox.sh reload      (applies the credentials, no rebuild)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
