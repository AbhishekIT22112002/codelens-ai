"""Re-read retrieved code from GitHub instead of storing it.

The vector store keeps where a chunk came from, not what it said (see
``Settings.store_chunk_text``). Anything that wants the actual source -- the assistant's
prompt, a snippet in an answer -- calls :func:`hydrate` first.

Failure is not an error here. A repository can be renamed, a commit force-pushed away,
an installation revoked; the honest response is a chunk with no text, which the callers
already handle because a text-free hit was always possible.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from app.core.config import settings
from app.core.logging import get_logger
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - import cycle at runtime only
    from app.models.repository import Repository

__all__ = ["fetch_source", "hydrate"]

logger = get_logger(__name__)


def fetch_source(repository: Any, path: str, ref: str | None = None) -> bytes | None:
    """Read one file from GitHub as the App installation, or ``None``.

    The single place anything re-reads source it deliberately did not keep. Used by the
    retriever to hydrate chunks and by the code explorer to render a file, so both
    behave identically when a clone is absent -- which, since clones no longer outlive
    the analysis, is the normal case rather than the exception.

    Never raises: a missing installation, a revoked token, a renamed repository, a
    force-pushed commit and a blob over the contents API limit all return ``None``, and
    every caller already has a degraded path for "source unavailable".
    """
    installation = getattr(repository, "installation", None)
    installation_id = getattr(installation, "installation_id", None)
    if not installation_id:
        return None

    # Imported lazily: the GitHub client pulls in the app-auth chain, and this module is
    # reached from retrieval, which the webhook path loads on every delivery.
    from app.services.github import get_app_auth

    try:
        with get_app_auth().installation_client(int(installation_id)) as client:
            return client.get_file_content(
                repository.owner,
                repository.name,
                path,
                ref=ref or repository.default_branch,
            )
    except Exception as exc:  # noqa: BLE001 - degrade, never fail the caller
        logger.warning(
            "source_fetch_failed",
            repository_id=str(getattr(repository, "id", "")),
            path=path,
            error=redact_secrets(str(exc))[:200],
        )
        return None


def _slice(source: bytes, start_line: int, end_line: int) -> str:
    """Return ``start_line..end_line`` inclusive, 1-based, clamped to the file."""
    try:
        lines = source.decode("utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001 - a binary blob is simply not quotable
        return ""
    first = max(1, int(start_line or 1))
    last = min(len(lines), int(end_line or first))
    if last < first:
        return ""
    return "\n".join(lines[first - 1 : last])


def hydrate(
    chunks: Sequence[Any],
    repository: Repository | None,
    *,
    limit: int | None = None,
) -> None:
    """Fill in ``chunk.text`` for the top ``limit`` chunks, in place.

    A no-op when the text was stored anyway, when there is nothing to hydrate, or when
    the repository has no installation to authenticate as.

    Args:
        chunks: Retrieved chunks, best first. Only the leading ``limit`` are fetched.
        repository: The repository they came from, for owner/name and installation.
        limit: How many to fetch; defaults to ``settings.hydrate_chunk_limit``.
    """
    if settings.store_chunk_text or repository is None or not chunks:
        return

    budget = int(limit if limit is not None else settings.hydrate_chunk_limit)
    pending = [c for c in chunks[:budget] if not getattr(c, "text", "")]
    if not pending:
        return

    # A repository connected from a public clone URL has no installation, and a
    # deployment with no GitHub App has none either. Both are normal; there is simply
    # nothing to authenticate as, so the chunks stay text-free.
    installation = getattr(repository, "installation", None)
    installation_id = getattr(installation, "installation_id", None)
    if not installation_id:
        logger.info(
            "chunk_hydration_skipped",
            repository_id=str(getattr(repository, "id", "")),
            reason="no_installation",
        )
        return

    # Imported here: the GitHub client pulls in the app-auth chain, and this module is
    # reached from retrieval, which the webhook path loads on every delivery.
    from app.services.github import get_app_auth

    # One fetch per FILE, not per chunk: several symbols from one file is the common
    # case, and each would otherwise be its own round trip.
    cache: dict[str, bytes | None] = {}
    hydrated = 0

    try:
        client_cm = get_app_auth().installation_client(int(installation_id))
    except Exception as exc:  # noqa: BLE001 - revoked install, misconfigured app
        logger.warning(
            "chunk_hydration_unavailable",
            repository_id=str(getattr(repository, "id", "")),
            error=redact_secrets(str(exc))[:200],
        )
        return

    with client_cm as client:
        for chunk in pending:
            path = getattr(chunk, "file_path", "") or ""
            if not path:
                continue
            ref = getattr(chunk, "commit_sha", None) or repository.default_branch
            key = f"{ref}:{path}"

            if key not in cache:
                try:
                    cache[key] = client.get_file_content(
                        repository.owner, repository.name, path, ref=ref
                    )
                except Exception as exc:  # noqa: BLE001 - degrade, never fail the answer
                    logger.warning(
                        "chunk_hydration_failed",
                        path=path,
                        ref=str(ref)[:12],
                        error=redact_secrets(str(exc))[:200],
                    )
                    cache[key] = None

            source = cache[key]
            if source is None:
                continue

            text = _slice(source, getattr(chunk, "start_line", 1), getattr(chunk, "end_line", 1))
            if text:
                # Redacted on the way in: this is the same path a stored chunk went through.
                chunk.text = redact_secrets(text)
                hydrated += 1

    logger.info(
        "chunks_hydrated",
        requested=len(pending),
        hydrated=hydrated,
        files_fetched=len(cache),
    )
