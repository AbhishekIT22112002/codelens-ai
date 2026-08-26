from __future__ import annotations

# Secret redaction for the CodeLens analyzer.
#
# Everything that leaves the analyzer as *text* passes through this module: LLM prompts,
# log lines, tool output stored as finding evidence and error messages surfaced on a job.
# A cloned repository routinely contains real credentials (a checked-in `.env`, a test
# fixture, a `x-access-token:` clone URL in a git remote), and the analyzer must never
# echo them into a log aggregator, a GitHub comment or a third-party model.
#
# Design notes
# ------------
# * **One pass.** Every pattern is compiled into a single alternation, so redacting a
#   64 KiB prompt costs one regex scan rather than ~25. Individual patterns stay compiled
#   as well, for `find_secrets` and for tests.
# * **Bounded.** No pattern nests unbounded quantifiers, and the PEM body is capped, so a
#   hostile file cannot trigger catastrophic backtracking.
# * **Conservative.** When in doubt the module over-redacts: losing a value from a log
#   line is cheap, leaking a production token is not.
# * **Scoped inline flags** (``(?i:...)``) are used instead of global ``(?i)`` because a
#   global flag is only legal at the very start of a pattern, and these patterns are
#   concatenated.
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "REDACTION_PLACEHOLDER",
    "SECRET_PATTERNS",
    "SENSITIVE_KEY_TOKENS",
    "SecretPattern",
    "contains_secret",
    "find_secrets",
    "redact_mapping",
    "redact_secrets",
    "redact_sequence",
]

#: Text substituted for every detected secret.
REDACTION_PLACEHOLDER = "***REDACTED***"

#: Largest PEM body the private-key pattern will span, in characters. A 4096-bit RSA key
#: is ~3.2 KiB of base64; the cap keeps the lazy quantifier linear on hostile input.
_MAX_PEM_BODY = 8192


@dataclass(frozen=True, slots=True)
class SecretPattern:
    """One credential shape recognised by :func:`redact_secrets`.

    Attributes:
        name: Stable identifier, reported by :func:`find_secrets` and used in logs.
        pattern: A regular expression. It may contain **at most one** named group called
            ``secret``; when present only that group is replaced, so the surrounding
            context (``api_key=``, ``https://user:``) stays readable. Any other group must
            be non-capturing, because the patterns are merged into one alternation.
        description: Human-readable explanation, surfaced in documentation and tests.
    """

    name: str
    pattern: str
    description: str


#: Ordered credential patterns. Order matters: the alternation prefers the *first*
#: alternative that matches at the leftmost position, so specific shapes precede the
#: generic ``key = value`` catch-alls.
SECRET_PATTERNS: tuple[SecretPattern, ...] = (
    SecretPattern(
        name="private_key_pem",
        pattern=(
            r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY-----"
            rf"[\s\S]{{0,{_MAX_PEM_BODY}}}?"
            r"-----END(?: [A-Z0-9]+)* PRIVATE KEY-----"
        ),
        description="PEM-encoded private key block (RSA, EC, OPENSSH, PKCS#8, encrypted).",
    ),
    SecretPattern(
        name="github_token",
        pattern=r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,255}\b",
        description=(
            "GitHub personal access, OAuth, user-to-server, server-to-server or refresh token."
        ),
    ),
    SecretPattern(
        name="github_fine_grained_pat",
        pattern=r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b",
        description="GitHub fine-grained personal access token.",
    ),
    SecretPattern(
        name="x_access_token_url",
        pattern=r"(?i:x-access-token):(?P<secret>[^@\s/]{4,256})@",
        description="GitHub App installation token embedded in a clone URL.",
    ),
    SecretPattern(
        name="url_credentials",
        pattern=r"[a-zA-Z][a-zA-Z0-9+.\-]{1,20}://[^\s:/@]{1,128}:(?P<secret>[^\s/@]{1,256})@",
        description="Password inside a connection string or clone URL (scheme://user:pass@host).",
    ),
    SecretPattern(
        name="aws_access_key_id",
        pattern=(
            r"\b(?:AKIA|ASIA|ABIA|ACCA|AGPA|AIDA|AIPA|ANPA|ANVA|AROA|APKA|A3T[A-Z0-9])"
            r"[A-Z0-9]{16}\b"
        ),
        description="AWS access key id (long-term, temporary or service-specific).",
    ),
    SecretPattern(
        name="aws_secret_access_key",
        pattern=(
            r"(?i:aws[_\- ]?secret[_\- ]?(?:access[_\- ]?)?key)[\"']?\s*[:=]\s*"
            r"[\"']?(?P<secret>[A-Za-z0-9/+=]{40})"
        ),
        description="AWS secret access key assignment (40-character base64 alphabet).",
    ),
    SecretPattern(
        name="jwt",
        pattern=r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
        description="JSON Web Token (base64url header.payload.signature).",
    ),
    SecretPattern(
        name="slack_token",
        pattern=r"\bxox[abposr]-[A-Za-z0-9\-]{10,256}",
        description="Slack bot, user, app, workspace or refresh token.",
    ),
    SecretPattern(
        name="slack_webhook",
        pattern=r"https://hooks\.slack\.com/services/[A-Za-z0-9/+_\-]{20,256}",
        description="Slack incoming-webhook URL (acts as a bearer credential).",
    ),
    SecretPattern(
        name="google_api_key",
        pattern=r"\bAIza[0-9A-Za-z_\-]{35}\b",
        description="Google / Gemini API key.",
    ),
    SecretPattern(
        name="openai_style_key",
        pattern=r"\bsk-(?:ant-)?(?:proj-|api\d{2}-)?[A-Za-z0-9_\-]{16,256}",
        description="OpenAI or Anthropic style API key (sk-, sk-ant-, sk-proj-).",
    ),
    SecretPattern(
        name="stripe_key",
        pattern=r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,256}\b",
        description="Stripe secret or restricted API key.",
    ),
    SecretPattern(
        name="npm_token",
        pattern=r"\bnpm_[A-Za-z0-9]{36}\b",
        description="npm automation / publish token.",
    ),
    SecretPattern(
        name="gitlab_token",
        pattern=r"\bglpat-[A-Za-z0-9_\-]{16,256}\b",
        description="GitLab personal access token.",
    ),
    SecretPattern(
        name="authorization_header",
        pattern=(
            r"(?i:authorization)[\"']?\s*[:=]\s*[\"']?"
            r"(?:(?i:bearer|basic|token|apikey)\s+)?(?P<secret>[A-Za-z0-9._\-+/=]{12,512})"
        ),
        description="Authorization header value (Bearer/Basic/Token).",
    ),
    SecretPattern(
        name="bearer_token",
        pattern=r"(?i:bearer)\s+(?P<secret>[A-Za-z0-9._\-+/=]{16,512})",
        description="Bare `Bearer <token>` occurrence in prose or a curl example.",
    ),
    SecretPattern(
        name="generic_api_key",
        pattern=(r"(?i:api[_\-]?key)[\"']?\s*[:=]\s*[\"']?(?P<secret>[A-Za-z0-9_\-]{16,512})"),
        description="Generic `api_key = <value>` assignment with a plausible key length.",
    ),
    SecretPattern(
        name="generic_secret_assignment",
        pattern=(
            r"(?i:client[_\-]?secret|access[_\-]?token|auth[_\-]?token|refresh[_\-]?token"
            r"|secret[_\-]?key|api[_\-]?secret|private[_\-]?token|session[_\-]?token)"
            r"[\"']?\s*[:=]\s*[\"']?(?P<secret>[^\s\"',;]{8,512})"
        ),
        description="Generic secret/token assignment.",
    ),
    SecretPattern(
        name="password_assignment",
        pattern=(
            r"(?i:password|passwd|pwd|passphrase)[\"']?\s*[:=]\s*"
            r"[\"']?(?P<secret>[^\s\"',;]{4,512})"
        ),
        description="Password assignment, including PostgreSQL/Redis connection parameters.",
    ),
)


def _build_union(patterns: Sequence[SecretPattern]) -> re.Pattern[str]:
    """Compile ``patterns`` into a single alternation with unique group names.

    Each alternative is wrapped in ``(?P<p{i}>...)`` so the callback can tell which
    pattern fired, and a pattern's optional ``(?P<secret>...)`` group is renamed to
    ``(?P<s{i}>...)`` to keep group names unique inside the union.
    """
    parts: list[str] = []
    for index, spec in enumerate(patterns):
        body = spec.pattern.replace("(?P<secret>", f"(?P<s{index}>")
        parts.append(f"(?P<p{index}>{body})")
    return re.compile("|".join(parts))


_COMPILED_PATTERNS: tuple[tuple[SecretPattern, re.Pattern[str]], ...] = tuple(
    (spec, re.compile(spec.pattern)) for spec in SECRET_PATTERNS
)
_UNION = _build_union(SECRET_PATTERNS)

#: Shortest input that can possibly contain one of the patterns above.
_MIN_INTERESTING_LENGTH = 8


def _replace(match: re.Match[str]) -> str:
    """Return the redacted replacement for one union match."""
    groups = match.groupdict()
    for index in range(len(SECRET_PATTERNS)):
        if groups.get(f"p{index}") is None:
            continue
        secret_group = f"s{index}"
        if groups.get(secret_group) is None:
            return REDACTION_PLACEHOLDER
        start, end = match.span(secret_group)
        source = match.string
        return f"{source[match.start() : start]}{REDACTION_PLACEHOLDER}{source[end : match.end()]}"
    return REDACTION_PLACEHOLDER


def redact_secrets(text: str) -> str:
    """Replace every credential-looking substring in ``text`` with ``***REDACTED***``.

    The whole match is replaced for self-contained credentials (a GitHub token, a PEM
    block); for ``key = value`` shapes only the value is replaced, so the reader still
    sees *which* setting was involved.

    Args:
        text: Arbitrary text — a log line, an LLM prompt, tool stderr, a code snippet.

    Returns:
        ``text`` with all detected secrets masked. Non-string input is coerced with
        :func:`str`; empty input is returned unchanged.
    """
    if not text:
        return text
    if not isinstance(text, str):  # defensive: callers log arbitrary objects
        text = str(text)
    if len(text) < _MIN_INTERESTING_LENGTH:
        return text
    return _UNION.sub(_replace, text)


def contains_secret(text: str) -> bool:
    """True when ``text`` contains at least one recognised credential shape."""
    if not text or len(text) < _MIN_INTERESTING_LENGTH:
        return False
    if not isinstance(text, str):
        text = str(text)
    return _UNION.search(text) is not None


def find_secrets(text: str) -> list[str]:
    """Return the names of the patterns that match ``text`` (for diagnostics and tests).

    The result is de-duplicated and ordered by :data:`SECRET_PATTERNS`. It never contains
    the secret values themselves.
    """
    if not text or len(text) < _MIN_INTERESTING_LENGTH:
        return []
    if not isinstance(text, str):
        text = str(text)
    return [spec.name for spec, compiled in _COMPILED_PATTERNS if compiled.search(text)]


# ---------------------------------------------------------------------------
# Key-name aware structure redaction
# ---------------------------------------------------------------------------

#: Whole key tokens (split on non-alphanumerics) that make a mapping entry sensitive.
SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "apikey",
        "auth",
        "authorization",
        "cookie",
        "credential",
        "credentials",
        "jwt",
        "key",
        "passphrase",
        "passwd",
        "password",
        "pwd",
        "secret",
        "secrets",
        "session",
        "sessionid",
        "signature",
        "token",
        "tokens",
    }
)

#: Compound credential names, matched against the key with separators removed, so that
#: ``api_key``, ``api-key`` and ``apiKey`` all collapse onto ``apikey``.
_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "accesskey",
    "apikey",
    "apisecret",
    "authtoken",
    "clientsecret",
    "deploykey",
    "encryptionkey",
    "passphrase",
    "password",
    "privatekey",
    "secretkey",
    "sessionkey",
    "signingkey",
    "sshkey",
)

#: Key names that *look* sensitive but are ordinary telemetry, and must stay readable.
_KEY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "cache_key",
        "dedupe_key",
        "idempotency_key",
        "key_count",
        "llm_tokens_in",
        "llm_tokens_out",
        "max_tokens",
        "num_tokens",
        "primary_key",
        "sort_key",
        "token_count",
        "tokenizer",
        "tokens_in",
        "tokens_out",
        "total_tokens",
    }
)

_KEY_SPLIT_RE = re.compile(r"[^a-z0-9]+")

#: Guard rails for pathological structures (deep nesting, self-referencing graphs).
_MAX_MAPPING_DEPTH = 12


def _is_sensitive_key(key: str) -> bool:
    """True when a mapping key names a credential rather than ordinary metadata."""
    lowered = key.strip().lower()
    if not lowered or lowered in _KEY_ALLOWLIST:
        return False
    compact = _KEY_SPLIT_RE.sub("", lowered)
    if any(fragment in compact for fragment in _SENSITIVE_KEY_SUBSTRINGS):
        return True
    tokens = {token for token in _KEY_SPLIT_RE.split(lowered) if token}
    # A bare "key" is only sensitive next to another credential word ("api key", "ssh key").
    if "key" in tokens and not tokens & (SENSITIVE_KEY_TOKENS - {"key"}):
        tokens.discard("key")
    return bool(tokens & SENSITIVE_KEY_TOKENS)


def _redact_value(value: Any, depth: int, seen: set[int]) -> Any:
    """Recursively redact ``value``, honouring the depth and cycle guards."""
    if depth > _MAX_MAPPING_DEPTH:
        return REDACTION_PLACEHOLDER
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in seen:
            return REDACTION_PLACEHOLDER
        seen.add(identity)
        try:
            return _redact_mapping_inner(value, depth, seen)
        finally:
            seen.discard(identity)
    if isinstance(value, list | tuple | set | frozenset):
        identity = id(value)
        if identity in seen:
            return REDACTION_PLACEHOLDER
        seen.add(identity)
        try:
            items = [_redact_value(item, depth + 1, seen) for item in value]
        finally:
            seen.discard(identity)
        return tuple(items) if isinstance(value, tuple) else items
    if isinstance(value, bytes):
        return redact_secrets(value.decode("utf-8", "replace"))
    return value


def _redact_mapping_inner(data: Mapping[Any, Any], depth: int, seen: set[int]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for raw_key, value in data.items():
        key = raw_key if isinstance(raw_key, str) else str(raw_key)
        if _is_sensitive_key(key) and value is not None and not isinstance(value, bool):
            result[key] = REDACTION_PLACEHOLDER
            continue
        result[key] = _redact_value(value, depth + 1, seen)
    return result


def redact_mapping(d: Mapping[str, Any]) -> dict[str, Any]:
    """Return a redacted copy of ``d``, safe to log or embed in an LLM prompt.

    Two rules are applied together:

    * **Key-name aware** — a value whose key names a credential (``password``, ``token``,
      ``secret``, ``authorization``, ``private_key``, ...) is replaced wholesale, even
      when the value itself looks innocuous. Booleans and ``None`` are preserved because
      ``{"token": null}`` carries no secret and hiding it only confuses debugging.
    * **Value aware** — every remaining string, and every string nested in a list, tuple,
      set or sub-mapping, goes through :func:`redact_secrets`.

    The input is never mutated. Recursion is bounded at 12 levels and self-referencing
    containers are collapsed to the placeholder, so a malformed payload cannot hang a
    worker.
    """
    if not isinstance(d, Mapping):
        logger.debug("redact_mapping received %s, returning empty dict", type(d).__name__)
        return {}
    return _redact_mapping_inner(d, 0, {id(d)})


def redact_sequence(values: Sequence[str]) -> list[str]:
    """Redact every element of a string sequence — e.g. a subprocess argv before logging."""
    return [redact_secrets(value) for value in values]
