"""A synchronous GitHub REST client.

Synchronous on purpose: the API and the Celery workers share one SQLAlchemy session
factory (ADR-0005), and every caller of this client is either a worker or a threadpooled
``def`` endpoint. An async client would buy nothing and would force a second code path.

**Reliability.** :meth:`GitHubClient.request` wraps every call in a tenacity retry: three
attempts, exponential backoff with jitter, and retries only where a retry can help —
transport failures, ``5xx``, and rate limiting. A ``4xx`` that is not a rate limit fails
immediately, because retrying a 404 or a 422 only wastes the budget. Rate limiting gets
special treatment: GitHub reports it as ``429``, or as ``403`` with
``x-ratelimit-remaining: 0``, and tells us when the window resets, so the client sleeps
until then (capped at :data:`MAX_RATE_LIMIT_SLEEP_SECONDS`) and retries once.

**Secrets.** The installation token is set once as a header on the underlying
``httpx.Client`` and never appears in a log line, an exception message or a ``repr``.
Every upstream body attached to an error is truncated and run through
:func:`codelens_analyzer.security.redaction.redact_secrets` first — GitHub happily echoes
a submitted payload back in a 422, and that payload may quote a clone URL.

**Enterprise portability.** The API root always comes from ``settings.github_api_url``, so
GitHub Enterprise Server is a configuration change (build contract section 13.1). The same
setting is used to derive the git host in :func:`clone_url_with_token`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Final
from urllib.parse import quote, urlsplit

import httpx
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from app.core.config import settings
from app.core.errors import ExternalServiceError, ValidationError
from app.core.logging import get_logger

try:  # pragma: no cover - exercised wherever the analyzer is installed
    from codelens_analyzer.security.redaction import redact_secrets as _analyzer_redact
except ImportError:  # pragma: no cover - the analyzer is an optional install
    _analyzer_redact = None


logger = get_logger(__name__)

__all__ = [
    "ACCEPT_JSON",
    "ACCEPT_RAW",
    "API_VERSION_HEADER",
    "DEFAULT_PER_PAGE",
    "DEFAULT_TIMEOUT_SECONDS",
    "GITHUB_API_VERSION",
    "MAX_ATTEMPTS",
    "MAX_PAGES",
    "MAX_PR_FILES",
    "MAX_RATE_LIMIT_SLEEP_SECONDS",
    "GitHubClient",
    "clone_url_with_token",
    "redact_secrets",
    "user_agent",
]

#: Media type for the JSON REST API.
ACCEPT_JSON: Final[str] = "application/vnd.github+json"

#: Media type that returns a file's bytes instead of a JSON envelope.
ACCEPT_RAW: Final[str] = "application/vnd.github.raw"

#: Header GitHub uses to pin the REST API contract.
API_VERSION_HEADER: Final[str] = "X-GitHub-Api-Version"

#: The pinned REST API version. Bumping it is a deliberate, reviewed change.
GITHUB_API_VERSION: Final[str] = "2022-11-28"

#: Per-request timeout. Generous because ``compare`` on a large PR is genuinely slow.
DEFAULT_TIMEOUT_SECONDS: Final[float] = 30.0

#: Attempts per request, including the first.
MAX_ATTEMPTS: Final[int] = 3

#: Backoff bounds for the retry policy, in seconds.
RETRY_INITIAL_SECONDS: Final[float] = 0.5
RETRY_MAX_SECONDS: Final[float] = 8.0

#: Longest the client will sleep waiting for a rate-limit window to reset. GitHub's
#: primary window can be an hour away; blocking a worker that long is never right, so
#: past this ceiling the call fails and the job is retried by Celery instead.
MAX_RATE_LIMIT_SLEEP_SECONDS: Final[float] = 60.0

#: How many times one request may sleep-and-retry on a rate limit.
MAX_RATE_LIMIT_SLEEPS: Final[int] = 1

#: Page size used for every paginated endpoint (GitHub's maximum).
DEFAULT_PER_PAGE: Final[int] = 100

#: Safety valve on :meth:`GitHubClient.paginate` so a broken ``Link`` header cannot spin
#: forever.
MAX_PAGES: Final[int] = 100

#: Cap on the files fetched for one pull request. GitHub itself stops at 3000, but the
#: patches are the expensive part of the payload and the only thing they are used for is
#: validating inline-comment positions, which degrades gracefully: a finding whose file
#: was not fetched is demoted into the summary rather than lost.
MAX_PR_FILES: Final[int] = 1000

#: Truncation applied to an upstream body before it is redacted and attached to an error.
MAX_ERROR_BODY_CHARS: Final[int] = 500

_LINK_RE = re.compile(r'<(?P<url>[^>]+)>\s*;\s*rel="(?P<rel>[^"]+)"')

#: Characters that must never appear in a single URL path segment. ``%`` is included
#: because httpx re-decodes a string URL, so an encoded separator would come back to
#: life; the others would let a segment escape the endpoint it belongs to.
_UNSAFE_SEGMENT_RE = re.compile(r"[/\\?#%\s]")

#: Same, for a whole file path, which keeps its ``/`` separators.
_UNSAFE_PATH_RE = re.compile(r"[\\?#%]")

#: Control characters. Legal in neither a git ref nor a repository path, and a
#: stray one in a URL is a sign the value did not come from GitHub.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: Statuses that mean "the caller asked about something that is not there". Callers that
#: pass ``allow_status=(404,)`` get the response instead of an exception.
_STATUS_CODES: Final[dict[int, str]] = {
    401: "github_unauthorized",
    403: "github_forbidden",
    404: "github_not_found",
    409: "github_conflict",
    422: "github_unprocessable",
}


def user_agent() -> str:
    """Return the ``User-Agent`` GitHub sees.

    Derived from ``settings.app_name`` rather than hardcoded, so a fork or a second
    deployment is distinguishable in GitHub's delivery logs.
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", settings.app_name).strip("-") or "CodeLens"
    return f"{slug}/1.0 (+github-app)"


#: Last-resort credential patterns, used when ``codelens_analyzer`` is not importable.
#: The analyzer's redactor is far more thorough; this only has to guarantee that the
#: credentials *this package* handles never reach a log line or an exception message, so
#: the security property never depends on an optional install. Mirrors the same fallback
#: in ``app/repositories/base.py``.
_FALLBACK_SECRET_RE = re.compile(
    r"""(
        gh[pousr]_[A-Za-z0-9]{16,}                      # GitHub tokens
      | github_pat_[A-Za-z0-9_]{20,}                    # fine-grained PATs
      | x-access-token:[^@\s/]+                         # tokenised clone URLs
      | //[^/\s:@]+:[^@\s/]+@                           # any URL userinfo
      | -----BEGIN[A-Z ]*PRIVATE\ KEY-----.*?-----END[A-Z ]*PRIVATE\ KEY-----
      | (?i:bearer)\s+[A-Za-z0-9._\-]{12,}              # bearer tokens
      | (?i:api[_-]?key|token|secret|password)\s*[=:]\s*["']?[A-Za-z0-9._\-]{8,}
    )""",
    re.VERBOSE | re.DOTALL,
)


def redact_secrets(text: str) -> str:
    """Scrub credentials out of text before it is logged or surfaced in an error.

    Delegates to :func:`codelens_analyzer.security.redaction.redact_secrets` when the
    analyzer package is installed, and always applies :data:`_FALLBACK_SECRET_RE` on top,
    so this package's guarantee -- a token never reaches a log line -- holds even in a
    stripped-down environment where the analyzer is absent.

    Args:
        text: Any text that might quote a credential.

    Returns:
        The text with every recognised credential replaced.

    """
    raw = str(text)
    if _analyzer_redact is not None:
        try:
            raw = _analyzer_redact(raw)
        except Exception:  # noqa: BLE001 - never fail a request over redaction
            logger.warning("redaction_failed_using_fallback")
    return _FALLBACK_SECRET_RE.sub("[REDACTED]", raw)


class _UpstreamStatus(Exception):
    """Internal signal carrying a failed response through the retry loop.

    Never escapes this module: :meth:`GitHubClient.request` converts it into an
    :class:`~app.core.errors.ExternalServiceError` once the retry budget is spent.
    """

    def __init__(self, response: httpx.Response, *, retryable: bool) -> None:
        super().__init__(f"HTTP {response.status_code}")
        self.response = response
        self.retryable = retryable


def _should_retry(exc: BaseException) -> bool:
    """Return ``True`` for the failures where another attempt can plausibly succeed."""
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, _UpstreamStatus) and exc.retryable


class GitHubClient:
    """A thin, retrying wrapper around ``httpx.Client`` for the GitHub REST API.

    Args:
        token: Installation access token, or ``None`` for unauthenticated calls (only
            useful against public data and a much lower rate limit). The value is set as
            a header and never logged.
        base_url: API root. Defaults to ``settings.github_api_url``.
        timeout: Per-request timeout in seconds.
        client: An existing ``httpx.Client`` to use instead of building one — the seam
            tests inject a ``MockTransport`` through. When supplied, the caller keeps
            ownership and :meth:`close` leaves it open.

    Example::

        with GitHubClient(token.token) as client:
            pull_request = client.get_pull_request("octocat", "hello-world", 42)

    """

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = str(base_url or settings.github_api_url).rstrip("/")
        headers = {
            "Accept": ACCEPT_JSON,
            API_VERSION_HEADER: GITHUB_API_VERSION,
            "User-Agent": user_agent(),
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=float(timeout or DEFAULT_TIMEOUT_SECONDS),
            follow_redirects=True,
        )
        if client is not None:
            # An injected client keeps its own configuration but still needs our headers,
            # otherwise every request would be unauthenticated.
            self._client.headers.update(headers)

    # ------------------------------------------------------------- lifecycle ----

    def close(self) -> None:
        """Close the underlying HTTP client, if this instance owns it."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GitHubClient:
        """Enter the context manager and return ``self``."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client on exit."""
        self.close()

    def __repr__(self) -> str:
        """Return a representation that cannot leak the token."""
        return f"GitHubClient(base_url={self.base_url!r}, authenticated={self.authenticated!r})"

    @property
    def authenticated(self) -> bool:
        """Return ``True`` when the client carries a bearer token."""
        return "Authorization" in self._client.headers

    # --------------------------------------------------------------- transport ----

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
        headers: Mapping[str, str] | None = None,
        allow_status: Sequence[int] = (),
    ) -> httpx.Response:
        """Send one request, retrying where a retry can help.

        Args:
            method: HTTP verb.
            url: Path relative to :attr:`base_url`, or an absolute URL (used when
                following a ``Link`` header).
            params: Query parameters.
            json: JSON request body.
            headers: Extra headers for this request only.
            allow_status: Error statuses to return instead of raising — pass ``(404,)``
                when "absent" is a valid answer.

        Returns:
            The response. Any status in ``allow_status`` is returned as-is.

        Raises:
            ExternalServiceError: On a transport failure or an unacceptable status, after
                the retry budget is spent. ``retryable`` is set so a worker can decide
                whether to requeue; the message carries a truncated, redacted body.

        """
        allowed = frozenset(int(status) for status in allow_status)
        state = {"rate_limit_sleeps": 0}

        def attempt() -> httpx.Response:
            response = self._client.request(
                method,
                url,
                params=dict(params) if params else None,
                json=json,
                headers=dict(headers) if headers else None,
            )
            status = response.status_code
            if status < 400 or status in allowed:
                return response
            if _is_rate_limited(response):
                if state["rate_limit_sleeps"] < MAX_RATE_LIMIT_SLEEPS:
                    state["rate_limit_sleeps"] += 1
                    delay = _rate_limit_delay(response)
                    logger.warning(
                        "github_rate_limited",
                        method=method,
                        url=_safe_url(url),
                        status=status,
                        sleep_seconds=round(delay, 2),
                        reset=response.headers.get("x-ratelimit-reset"),
                    )
                    time.sleep(delay)
                    raise _UpstreamStatus(response, retryable=True)
                raise _UpstreamStatus(response, retryable=False)
            raise _UpstreamStatus(response, retryable=status >= 500)

        retryer: Retrying = Retrying(
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=wait_exponential_jitter(initial=RETRY_INITIAL_SECONDS, max=RETRY_MAX_SECONDS),
            retry=retry_if_exception(_should_retry),
            reraise=True,
        )
        try:
            return retryer(attempt)
        except _UpstreamStatus as exc:
            raise self._status_error(method, url, exc.response) from None
        except httpx.TransportError as exc:
            logger.warning(
                "github_request_transport_failed",
                method=method,
                url=_safe_url(url),
                error_type=type(exc).__name__,
            )
            raise ExternalServiceError(
                f"Could not reach GitHub for {method} {_safe_url(url)}.",
                service="github",
                code="github_unavailable",
                retryable=True,
                details={"method": method, "url": _safe_url(url)},
            ) from exc

    def get_json(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """``GET`` ``url`` and decode the JSON body.

        Args:
            url: Path relative to :attr:`base_url`, or an absolute URL.
            params: Query parameters.
            headers: Extra headers.

        Returns:
            The decoded JSON body.

        Raises:
            ExternalServiceError: On a request failure or an undecodable body.

        """
        return self._json(self.request("GET", url, params=params, headers=headers))

    def paginate(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        items_key: str | None = None,
        max_items: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield every item of a paginated endpoint, following the ``Link`` header.

        GitHub's ``Link: <...>; rel="next"`` header is authoritative — it already carries
        the cursor, the page size and any filters — so the next URL is followed verbatim
        rather than reconstructed from a page counter.

        Args:
            url: First page, relative to :attr:`base_url`.
            params: Query parameters for the first page. ``per_page`` defaults to
                :data:`DEFAULT_PER_PAGE`.
            items_key: For endpoints that wrap the list in an object (``/installation/
                repositories`` returns ``{"total_count": n, "repositories": [...]}``),
                the key holding the list. Omit it for endpoints that return a bare list.
            max_items: Stop after this many items.

        Yields:
            One item per page entry, in GitHub's order.

        Raises:
            ExternalServiceError: Propagated from :meth:`request`.

        """
        first_page_params: dict[str, Any] = dict(params or {})
        first_page_params.setdefault("per_page", DEFAULT_PER_PAGE)
        query: dict[str, Any] | None = first_page_params
        next_url: str | None = url
        yielded = 0
        pages = 0

        while next_url and pages < MAX_PAGES:
            response = self.request("GET", next_url, params=query)
            payload = self._json(response)
            for item in _page_items(payload, items_key):
                yield item
                yielded += 1
                if max_items is not None and yielded >= max_items:
                    return
            pages += 1
            next_url = _next_link(response.headers.get("link"))
            # The ``next`` URL already encodes the query string; re-sending ``params``
            # would duplicate (and on some endpoints override) the cursor.
            query = None

        if next_url:
            logger.warning(
                "github_pagination_truncated",
                url=_safe_url(url),
                pages=pages,
                items=yielded,
            )

    # ----------------------------------------------------------- repositories ----

    def get_repo(self, owner: str, name: str) -> dict[str, Any]:
        """Fetch one repository.

        Args:
            owner: Repository owner login.
            name: Repository name.

        Returns:
            GitHub's repository object.

        """
        return _as_object(self.get_json(f"/repos/{_seg(owner)}/{_seg(name)}"))

    def list_installation_repositories(
        self,
        *,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        """List every repository the authenticated installation can see.

        Requires an installation token: the endpoint is scoped to whatever installation
        minted it, which is exactly the tenant boundary CodeLens syncs against.

        Args:
            max_items: Stop after this many repositories.

        Returns:
            GitHub repository objects.

        """
        return list(
            self.paginate(
                "/installation/repositories",
                items_key="repositories",
                max_items=max_items,
            )
        )

    def list_installation_repos(self) -> list[dict[str, Any]]:
        """Alias of :meth:`list_installation_repositories` (the build-contract name)."""
        return self.list_installation_repositories()

    def get_installation_repositories(self) -> list[dict[str, Any]]:
        """Alias of :meth:`list_installation_repositories`."""
        return self.list_installation_repositories()

    def get_file_content(
        self,
        owner: str,
        name: str,
        path: str,
        ref: str | None = None,
    ) -> bytes | None:
        """Fetch one file's bytes at a ref.

        Asks for the ``raw`` media type, so the bytes come back verbatim; the base64 JSON
        envelope is still handled, because a proxy that rewrites ``Accept`` is a real
        deployment (and GitHub itself falls back to JSON for a symlink or a submodule).

        Args:
            owner: Repository owner login.
            name: Repository name.
            path: Repository-relative file path.
            ref: Branch, tag or commit sha. Defaults to the default branch.

        Returns:
            The file's bytes, or ``None`` when it does not exist at that ref, is a
            directory, or is too large for the contents API (GitHub refuses above 100 MB
            and returns JSON metadata above 1 MB).

        Raises:
            ExternalServiceError: On a request failure, and on a ``403`` that turns out to
                be a rate limit rather than a refusal. ``allow_status`` returns before the
                retry loop's rate-limit handling, so that one case has to be re-checked
                here: reporting a throttled file as absent would silently narrow an
                analysis instead of retrying it.

        """
        url = f"/repos/{_seg(owner)}/{_seg(name)}/contents/{_path(path)}"
        response = self.request(
            "GET",
            url,
            params={"ref": ref} if ref else None,
            headers={"Accept": ACCEPT_RAW},
            allow_status=(403, 404),
        )
        if response.status_code == 404:
            return None
        if response.status_code == 403:
            if _is_rate_limited(response):
                raise self._status_error("GET", url, response)
            logger.warning(
                "github_file_content_forbidden",
                repository=f"{owner}/{name}",
                path=path,
            )
            return None
        content_type = response.headers.get("content-type", "")
        if "json" not in content_type:
            return response.content
        return _decode_content_envelope(response)

    def compare(self, owner: str, name: str, base: str, head: str) -> dict[str, Any]:
        """Compare two commits or refs.

        Args:
            owner: Repository owner login.
            name: Repository name.
            base: Base ref or sha.
            head: Head ref or sha.

        Returns:
            GitHub's comparison object, including ``merge_base_commit`` — the commit
            incremental PR analysis diffs against (ADR-0016).

        """
        url = f"/repos/{_seg(owner)}/{_seg(name)}/compare/{_ref(base)}...{_ref(head)}"
        return _as_object(self.get_json(url))

    def get_compare(self, owner: str, name: str, base: str, head: str) -> dict[str, Any]:
        """Alias of :meth:`compare` (the build-contract name)."""
        return self.compare(owner, name, base, head)

    def list_commits(
        self,
        owner: str,
        name: str,
        sha: str | None = None,
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        """List commits, newest first.

        Args:
            owner: Repository owner login.
            name: Repository name.
            sha: Start from this sha or branch instead of the default branch.
            per_page: Commits per page, which for this method also caps the result — the
                callers want "the last N commits", not the whole history.

        Returns:
            GitHub commit objects.

        """
        size = max(int(per_page), 1)
        params: dict[str, Any] = {"per_page": min(size, DEFAULT_PER_PAGE)}
        if sha:
            params["sha"] = sha
        url = f"/repos/{_seg(owner)}/{_seg(name)}/commits"
        return list(self.paginate(url, params, max_items=size))

    def get_commits(
        self,
        owner: str,
        name: str,
        sha: str | None = None,
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        """Alias of :meth:`list_commits` (the build-contract name)."""
        return self.list_commits(owner, name, sha, per_page)

    # ---------------------------------------------------------- pull requests ----

    def get_pull_request(self, owner: str, name: str, number: int) -> dict[str, Any]:
        """Fetch one pull request.

        Args:
            owner: Repository owner login.
            name: Repository name.
            number: Pull-request number as shown in the UI.

        Returns:
            GitHub's pull-request object, including ``additions``/``deletions``/
            ``changed_files``, which the webhook payload omits.

        """
        url = f"/repos/{_seg(owner)}/{_seg(name)}/pulls/{int(number)}"
        return _as_object(self.get_json(url))

    def list_pull_requests(
        self,
        owner: str,
        name: str,
        state: str = "open",
        *,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        """List pull requests.

        Args:
            owner: Repository owner login.
            name: Repository name.
            state: ``"open"``, ``"closed"`` or ``"all"``.
            max_items: Stop after this many pull requests.

        Returns:
            GitHub pull-request objects, newest first.

        """
        url = f"/repos/{_seg(owner)}/{_seg(name)}/pulls"
        params = {"state": state, "sort": "updated", "direction": "desc"}
        return list(self.paginate(url, params, max_items=max_items))

    def get_pr_files(
        self,
        owner: str,
        name: str,
        number: int,
        *,
        max_files: int = MAX_PR_FILES,
    ) -> list[dict[str, Any]]:
        """List the files a pull request touches, with their patches.

        The ``patch`` field is what
        :class:`~app.services.github.review.ReviewPublisher` parses to learn which lines
        it may comment on. It is absent for binary files and for files whose diff GitHub
        considers too large — both cases simply demote any finding there into the summary.

        Args:
            owner: Repository owner login.
            name: Repository name.
            number: Pull-request number.
            max_files: Cap on the number of files fetched (:data:`MAX_PR_FILES`).

        Returns:
            GitHub pull-request file objects.

        """
        url = f"/repos/{_seg(owner)}/{_seg(name)}/pulls/{int(number)}/files"
        files = list(self.paginate(url, max_items=max(int(max_files), 1)))
        if len(files) >= max_files:
            logger.warning(
                "github_pr_files_capped",
                repository=f"{owner}/{name}",
                number=int(number),
                cap=int(max_files),
            )
        return files

    def create_review(
        self,
        owner: str,
        name: str,
        number: int,
        *,
        body: str,
        event: str = "COMMENT",
        comments: Sequence[Mapping[str, Any]] | None = None,
        commit_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit one review: a summary body plus any number of inline comments.

        One review, not N comments: GitHub collapses a review into a single timeline entry
        and a single notification, which is the difference between a helpful bot and a
        noisy one.

        Args:
            owner: Repository owner login.
            name: Repository name.
            number: Pull-request number.
            body: The review's summary body.
            event: ``"COMMENT"``, ``"APPROVE"`` or ``"REQUEST_CHANGES"``. CodeLens only
                ever sends ``"COMMENT"`` — it advises, it does not block.
            comments: Inline comments, each ``{"path", "line", "side", "body"}``. Every
                position must be inside the diff: GitHub rejects the **entire** review if
                one is not.
            commit_id: The commit the comments apply to. Sending it makes a race with a
                concurrent push fail loudly (422) instead of silently attaching comments
                to the wrong lines.

        Returns:
            GitHub's review object.

        """
        payload: dict[str, Any] = {"body": body, "event": event}
        if comments:
            payload["comments"] = [dict(comment) for comment in comments]
        if commit_id:
            payload["commit_id"] = commit_id
        url = f"/repos/{_seg(owner)}/{_seg(name)}/pulls/{int(number)}/reviews"
        return _as_object(self._json(self.request("POST", url, json=payload)))

    def create_review_comment(
        self,
        owner: str,
        name: str,
        number: int,
        *,
        body: str,
        commit_id: str,
        path: str,
        line: int,
        side: str = "RIGHT",
    ) -> dict[str, Any]:
        """Post a single standalone inline review comment.

        Prefer :meth:`create_review`, which batches comments into one notification. This
        exists for the follow-up case: adding one comment to a review that already exists.

        Args:
            owner: Repository owner login.
            name: Repository name.
            number: Pull-request number.
            body: Comment body.
            commit_id: The commit the comment applies to.
            path: Repository-relative file path.
            line: Line number in the file at ``side``.
            side: ``"RIGHT"`` (the head revision) or ``"LEFT"`` (the base).

        Returns:
            GitHub's review-comment object.

        """
        payload = {
            "body": body,
            "commit_id": commit_id,
            "path": path,
            "line": int(line),
            "side": side,
        }
        url = f"/repos/{_seg(owner)}/{_seg(name)}/pulls/{int(number)}/comments"
        return _as_object(self._json(self.request("POST", url, json=payload)))

    def list_review_comments(
        self,
        owner: str,
        name: str,
        number: int,
        *,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        """List the inline review comments already on a pull request.

        Used to recognise comments CodeLens posted on an earlier revision (by the hidden
        ``<!-- codelens:{dedupe_key} -->`` marker in the body) so a re-analysis updates
        the conversation instead of duplicating it.

        Args:
            owner: Repository owner login.
            name: Repository name.
            number: Pull-request number.
            max_items: Stop after this many comments.

        Returns:
            GitHub review-comment objects.

        """
        url = f"/repos/{_seg(owner)}/{_seg(name)}/pulls/{int(number)}/comments"
        return list(self.paginate(url, max_items=max_items))

    def create_issue_comment(
        self,
        owner: str,
        name: str,
        number: int,
        body: str,
    ) -> dict[str, Any]:
        """Post a plain comment on a pull request's conversation timeline.

        The fallback when a review is rejected: the summary still has to reach the author.

        Args:
            owner: Repository owner login.
            name: Repository name.
            number: Pull-request (or issue) number.
            body: Comment body.

        Returns:
            GitHub's issue-comment object.

        """
        url = f"/repos/{_seg(owner)}/{_seg(name)}/issues/{int(number)}/comments"
        return _as_object(self._json(self.request("POST", url, json={"body": body})))

    # -------------------------------------------------------------- check runs ----

    def create_check_run(
        self,
        owner: str,
        name: str,
        *,
        check_name: str,
        head_sha: str,
        status: str = "in_progress",
        conclusion: str | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        output: Mapping[str, Any] | None = None,
        details_url: str | None = None,
        external_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a check run against a commit.

        Args:
            owner: Repository owner login.
            name: Repository **name** (the check run's own name is ``check_name``).
            check_name: Name shown in the Checks tab, e.g. ``"CodeLens AI"``.
            head_sha: Commit the check reports on.
            status: ``"queued"``, ``"in_progress"`` or ``"completed"``.
            conclusion: Required when ``status="completed"``.
            started_at: When the check started.
            completed_at: When it finished.
            output: ``{"title", "summary", "text", "annotations"}``.
            details_url: Link shown on the check-run page.
            external_id: Our own correlation id, echoed back by GitHub.

        Returns:
            GitHub's check-run object, whose ``id`` later updates it.

        """
        payload: dict[str, Any] = {"name": check_name, "head_sha": head_sha, "status": status}
        _put_optional(payload, "conclusion", conclusion)
        _put_optional(payload, "started_at", _iso(started_at))
        _put_optional(payload, "completed_at", _iso(completed_at))
        _put_optional(payload, "output", dict(output) if output else None)
        _put_optional(payload, "details_url", details_url)
        _put_optional(payload, "external_id", external_id)
        url = f"/repos/{_seg(owner)}/{_seg(name)}/check-runs"
        return _as_object(self._json(self.request("POST", url, json=payload)))

    def update_check_run(
        self,
        owner: str,
        name: str,
        check_run_id: int,
        *,
        status: str | None = None,
        conclusion: str | None = None,
        output: Mapping[str, Any] | None = None,
        completed_at: datetime | None = None,
        details_url: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing check run.

        Args:
            owner: Repository owner login.
            name: Repository name.
            check_run_id: Numeric id returned by :meth:`create_check_run`.
            status: New status.
            conclusion: Required when moving to ``"completed"``.
            output: ``{"title", "summary", "text", "annotations"}``.
            completed_at: Completion timestamp.
            details_url: Link shown on the check-run page.

        Returns:
            GitHub's updated check-run object.

        """
        payload: dict[str, Any] = {}
        _put_optional(payload, "status", status)
        _put_optional(payload, "conclusion", conclusion)
        _put_optional(payload, "output", dict(output) if output else None)
        _put_optional(payload, "completed_at", _iso(completed_at))
        _put_optional(payload, "details_url", details_url)
        url = f"/repos/{_seg(owner)}/{_seg(name)}/check-runs/{int(check_run_id)}"
        return _as_object(self._json(self.request("PATCH", url, json=payload)))

    # ------------------------------------------------------------------ health ----

    def get_rate_limit(self) -> dict[str, Any]:
        """Return GitHub's current rate-limit state for this credential.

        Cheap (it does not itself consume quota) and useful on the readiness probe.

        Returns:
            GitHub's rate-limit object.

        """
        return _as_object(self.get_json("/rate_limit"))

    # --------------------------------------------------------------- internals ----

    def _json(self, response: httpx.Response) -> Any:
        """Decode a JSON body, or raise a redacted :class:`ExternalServiceError`."""
        if response.status_code == httpx.codes.NO_CONTENT or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            body = _redacted_body(response)
            logger.warning(
                "github_response_not_json",
                url=_safe_url(str(response.request.url)),
                status=response.status_code,
                body=body,
            )
            raise ExternalServiceError(
                "GitHub returned a response that is not valid JSON.",
                service="github",
                code="github_bad_response",
                details={"status": response.status_code, "body": body},
            ) from exc

    def _status_error(
        self,
        method: str,
        url: str,
        response: httpx.Response,
    ) -> ExternalServiceError:
        """Build the error raised for a failed status, with a scrubbed body."""
        status = response.status_code
        body = _redacted_body(response)
        safe_url = _safe_url(url)
        logger.warning(
            "github_request_failed",
            method=method,
            url=safe_url,
            status=status,
            body=body,
            rate_limit_remaining=response.headers.get("x-ratelimit-remaining"),
        )
        return ExternalServiceError(
            f"GitHub responded {status} to {method} {safe_url}.",
            service="github",
            code=_STATUS_CODES.get(status, "github_error"),
            retryable=status >= 500 or status == 429,
            details={"method": method, "url": safe_url, "status": status, "body": body},
        )


# ------------------------------------------------------------------- clone urls --


def clone_url_with_token(repo_full_name: str, token: str, *, api_url: str | None = None) -> str:
    """Build an HTTPS clone URL carrying an installation token.

    .. warning::
        The result contains a live credential. **Never log it, never store it, never put
        it in an exception message and never write it into a git remote that survives the
        clone.** Pass it straight to ``git clone``/``git fetch`` and drop it. Anything
        that might echo it must go through
        :func:`codelens_analyzer.security.redaction.redact_secrets`, which recognises the
        ``x-access-token:`` shape this function produces.

    Args:
        repo_full_name: ``"owner/name"``.
        token: An installation access token.
        api_url: Override the API root used to derive the git host. Defaults to
            ``settings.github_api_url``, so GitHub Enterprise Server works unchanged.

    Returns:
        ``https://x-access-token:{token}@{host}/{owner}/{name}.git``

    Raises:
        ValueError: If ``repo_full_name`` or ``token`` is empty.

    """
    full_name = str(repo_full_name or "").strip().strip("/")
    if not full_name:
        raise ValueError("repo_full_name must not be empty")
    if not token:
        raise ValueError("token must not be empty")
    if full_name.endswith(".git"):
        full_name = full_name[:-4]
    host = _git_host(api_url or settings.github_api_url)
    return f"https://x-access-token:{token}@{host}/{full_name}.git"


def _git_host(api_url: str) -> str:
    """Derive the git host from an API root.

    ``https://api.github.com`` -> ``github.com``; a GitHub Enterprise Server root such as
    ``https://ghe.example.com/api/v3`` -> ``ghe.example.com``.
    """
    netloc = urlsplit(str(api_url or "")).netloc or "github.com"
    return netloc[4:] if netloc.startswith("api.") else netloc


# ---------------------------------------------------------------------- helpers --


def _is_rate_limited(response: httpx.Response) -> bool:
    """Return ``True`` when a response means "you are being rate limited".

    GitHub signals it three ways: ``429``; ``403`` with the primary quota exhausted
    (``x-ratelimit-remaining: 0``); and ``403`` with a ``retry-after`` header for the
    secondary (abuse) limit.
    """
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if response.headers.get("retry-after"):
        return True
    return str(response.headers.get("x-ratelimit-remaining", "")).strip() == "0"


def _rate_limit_delay(response: httpx.Response) -> float:
    """Return how long to wait before retrying a rate-limited request."""
    retry_after = _float_header(response, "retry-after")
    if retry_after is not None:
        return min(max(retry_after, 0.0), MAX_RATE_LIMIT_SLEEP_SECONDS)
    reset_at = _float_header(response, "x-ratelimit-reset")
    if reset_at is not None:
        remaining = reset_at - time.time()
        return min(max(remaining, 0.0), MAX_RATE_LIMIT_SLEEP_SECONDS)
    return 1.0


def _float_header(response: httpx.Response, name: str) -> float | None:
    """Read a numeric header, returning ``None`` when absent or unparseable."""
    raw = response.headers.get(name)
    if raw is None:
        return None
    try:
        return float(str(raw).strip())
    except ValueError:
        return None


def _next_link(header: str | None) -> str | None:
    """Return the ``rel="next"`` URL from a ``Link`` header, if there is one."""
    if not header:
        return None
    for match in _LINK_RE.finditer(header):
        if match.group("rel").strip().lower() == "next":
            return match.group("url")
    return None


def _page_items(payload: Any, items_key: str | None) -> list[dict[str, Any]]:
    """Extract one page's items from either a bare list or a wrapper object."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, Mapping) and items_key:
        nested = payload.get(items_key)
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
    return []


def _as_object(payload: Any) -> dict[str, Any]:
    """Coerce a decoded body to a dict, so callers never guess at ``None``."""
    return dict(payload) if isinstance(payload, Mapping) else {}


def _decode_content_envelope(response: httpx.Response) -> bytes | None:
    """Decode the base64 ``contents`` envelope GitHub falls back to."""
    import base64

    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, Mapping):
        return None
    if payload.get("encoding") != "base64":
        return None
    raw = str(payload.get("content") or "")
    try:
        return base64.b64decode(raw)
    except (ValueError, TypeError):
        return None


def _put_optional(payload: dict[str, Any], key: str, value: Any) -> None:
    """Set ``key`` only when ``value`` is not ``None`` (GitHub rejects explicit nulls)."""
    if value is not None:
        payload[key] = value


def _iso(value: datetime | None) -> str | None:
    """Render a datetime as the ISO-8601 ``...Z`` form GitHub expects."""
    if value is None:
        return None
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seg(value: Any) -> str:
    """Validate and encode one path segment.

    Percent-encoding alone is **not** enough. ``httpx`` decodes a string URL before it
    normalises it, so ``%2F`` comes back to life as ``/`` and ``..`` segments are then
    resolved away. A crafted ``full_name`` -- which arrives from a user on
    ``POST /repositories`` -- could therefore walk out of ``/repos/{owner}/{name}`` and
    reach a different endpoint entirely. The segment is validated first, and only then
    encoded.

    Args:
        value: One path segment: an owner login, a repository name or a git ref.

    Returns:
        The encoded segment.

    Raises:
        ValidationError: When the segment is empty, carries a path separator, a percent
            sign, whitespace, a control character, a URL delimiter, or a ``..``
            traversal.

    """
    text = str(value or "").strip()
    if not text or ".." in text or _UNSAFE_SEGMENT_RE.search(text) or _CONTROL_RE.search(text):
        raise ValidationError(
            "Invalid GitHub path segment.",
            code="github_invalid_path",
            details={"segment": text[:120]},
        )
    return quote(text, safe="")


def _ref(value: Any) -> str:
    """Validate and encode a git ref used as a path segment.

    Refs are validated more loosely than :func:`_seg` because a branch name legitimately
    contains ``/`` -- ``feature/x``, ``release/1.2`` -- and GitHub's compare endpoint
    accepts those separators unencoded. Traversal is still impossible: git itself forbids
    ``..`` in a ref name (``git check-ref-format``), so rejecting it costs nothing and
    closes the only way a ref could climb out of the endpoint.

    Args:
        value: A branch name, tag or commit sha.

    Returns:
        The encoded ref, with its ``/`` separators preserved.

    Raises:
        ValidationError: When the ref is empty, contains ``..``, a URL delimiter, a
            backslash, whitespace or a control character, or starts or ends with ``/``.

    """
    text = str(value or "").strip()
    if (
        not text
        or ".." in text
        or text.startswith("/")
        or text.endswith("/")
        or _UNSAFE_PATH_RE.search(text)
        or _CONTROL_RE.search(text)
        or any(char.isspace() for char in text)
    ):
        raise ValidationError(
            "Invalid git ref.",
            code="github_invalid_path",
            details={"ref": text[:120]},
        )
    return quote(text, safe="/")


def _path(value: Any) -> str:
    """Validate and encode a repository-relative file path.

    Args:
        value: A repository-relative path.

    Returns:
        The encoded path, with its ``/`` separators preserved.

    Raises:
        ValidationError: When the path is empty, contains a ``..`` component, or carries
            a URL delimiter or a control character. See :func:`_seg` for why encoding
            alone is not sufficient.

    """
    text = str(value or "").strip().replace("\\", "/").lstrip("/")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or ".." in parts or _UNSAFE_PATH_RE.search(text) or _CONTROL_RE.search(text):
        raise ValidationError(
            "Invalid repository file path.",
            code="github_invalid_path",
            details={"path": text[:200]},
        )
    return quote("/".join(parts), safe="/")


def _safe_url(url: str) -> str:
    """Strip credentials and query strings out of a URL before it is logged."""
    return redact_secrets(str(url or "").split("?", 1)[0])


def _redacted_body(response: httpx.Response) -> str:
    """Truncate, then scrub, an upstream body so it is safe to surface."""
    try:
        raw = response.text or ""
    except Exception:  # noqa: BLE001 - a body that cannot even be decoded is not needed
        return ""
    # Truncate first: redaction is a regex scan, and a 100 MB body is not worth scanning.
    return redact_secrets(raw[:4000])[:MAX_ERROR_BODY_CHARS]
