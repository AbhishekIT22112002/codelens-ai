"""Swappable LLM providers.

This module is the only place in CodeLens that talks to a language model. Everything
above it — findings generation, PR summaries, the code assistant — depends on two
things and nothing else:

* :class:`LLMProvider`, a protocol with a single :meth:`~LLMProvider.complete` method;
* :func:`complete_json`, which turns a completion into a schema-valid ``dict``.

Swapping ``LLM_PROVIDER`` between ``mock``, ``openai``, ``anthropic``, ``gemini`` and
``ollama`` therefore changes nothing else in the system (ADR-0011, build-contract §15).

Design rules enforced here
--------------------------
**It never fails closed.** A missing API key, an unreachable endpoint, an exhausted
retry budget or an auth rejection logs one warning and degrades to
:class:`MockLLMProvider` for that call. An analysis job must never die because a model
was unavailable.

**The mock is a real fallback, not a stub.** ``MockLLMProvider`` parses the evidence
block out of the prompt and synthesises findings from the *same verified signals* a real
model would reason over: a signature change with callers that the PR did not update, a
public symbol with no test, a high-severity tool finding on a changed line. That is what
makes ``docker compose up`` with zero credentials a working product.

**Nothing unredacted reaches a provider.** Every message is passed through
:func:`codelens_analyzer.security.redaction.redact_secrets` before it is serialised, so
a checked-in ``.env`` in an analysed repository cannot be shipped to a third party.

**One retry policy for all four real providers.** Three attempts, exponential backoff
with jitter, retrying only on timeout, 429 and 5xx — never on a 4xx, which is a bug in
our request rather than a blip in theirs.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Final, Protocol, runtime_checkable

import httpx
from tenacity import (
    RetryError,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.core.config import settings
from app.core.errors import ExternalServiceError
from app.core.logging import get_logger
from app.core.metrics import LLM_LATENCY, observe, record_llm_usage
from codelens_analyzer.security.redaction import redact_secrets

__all__ = [
    "ANTHROPIC_VERSION",
    "DEFAULT_MODELS",
    "FREE_TEXT_SEPARATOR",
    "MAX_JSON_REPAIR_ATTEMPTS",
    "RETRYABLE_STATUS_CODES",
    "RETRY_ATTEMPTS",
    "SUPPORTED_LLM_PROVIDERS",
    "AnthropicProvider",
    "BedrockProvider",
    "EvidenceRecord",
    "GeminiProvider",
    "LLMMessage",
    "LLMProvider",
    "LLMResponse",
    "MockLLMProvider",
    "OllamaProvider",
    "OpenAIProvider",
    "classify_heading",
    "complete_json",
    "estimate_cost_usd",
    "extract_json_object",
    "get_llm_provider",
    "inline_schema_refs",
    "parse_evidence_block",
    "reset_llm_provider_cache",
    "strip_code_fences",
    "validate_against_schema",
]

logger = get_logger(__name__)

# --------------------------------------------------------------------------- config ---

#: Provider names accepted in ``LLM_PROVIDER``.
SUPPORTED_LLM_PROVIDERS: Final[tuple[str, ...]] = (
    "mock",
    "openai",
    "anthropic",
    "bedrock",
    "gemini",
    "ollama",
)

#: Fallback model per provider, used when ``LLM_MODEL`` clearly belongs to another vendor
#: (the default ``gpt-4o-mini`` must not be posted to Anthropic).
DEFAULT_MODELS: Final[Mapping[str, str]] = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-latest",
    "bedrock": "openai.gpt-oss-120b-1:0",
    "gemini": "gemini-2.0-flash",
    "ollama": "qwen2.5-coder:3b",
    "mock": "mock",
}

#: Model-id prefixes that identify a vendor, used by :func:`_resolve_model`.
#:
#: "bedrock" is deliberately ABSENT. Bedrock is a platform, not a vendor: it serves
#: Anthropic, Amazon, Meta, Mistral, DeepSeek, Qwen, NVIDIA, OpenAI and Writer models,
#: and the list changes without notice. A prefix allow-list here would silently
#: rewrite any id it did not recognise back to the default model -- so a valid
#: BEDROCK_MODEL_ID of "openai.gpt-oss-120b-1:0" would quietly run something else.
#: _resolve_model returns the configured id unchanged when a provider has no entry,
#: which is the correct behaviour: the id is explicit configuration, and Bedrock
#: reports a bad one clearly.
_MODEL_PREFIXES: Final[Mapping[str, tuple[str, ...]]] = {
    "openai": ("gpt", "o1", "o3", "o4", "chatgpt", "text-davinci"),
    "anthropic": ("claude",),
    "gemini": ("gemini", "models/gemini"),
}

#: OpenAI reasoning models reject ``max_tokens`` and require ``max_completion_tokens``.
_OPENAI_COMPLETION_TOKEN_PREFIXES: Final[tuple[str, ...]] = ("o1", "o3", "o4", "gpt-5")

#: Attempts per provider call (the first try plus two retries).
RETRY_ATTEMPTS: Final[int] = 3
#: Ollama is local: a slow first token is normal, a timeout is not worth hammering.
OLLAMA_RETRY_ATTEMPTS: Final[int] = 2
#: Initial backoff, doubling with full jitter on each retry.
RETRY_INITIAL_SECONDS: Final[float] = 0.75
#: Backoff ceiling.
RETRY_MAX_SECONDS: Final[float] = 8.0

#: HTTP statuses worth retrying. 5xx is handled separately by a range check.
RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({408, 425, 429})
#: HTTP statuses that mean "your credentials are wrong" — degrade, do not retry.
_AUTH_STATUS_CODES: Final[frozenset[int]] = frozenset({401, 403})

#: Anthropic pins its wire format with a date header.
ANTHROPIC_VERSION: Final[str] = "2023-06-01"
#: Tool name used to force Anthropic into structured output.
_ANTHROPIC_JSON_TOOL: Final[str] = "emit_structured_output"

#: Local models are slow to first token; never time them out on the API default.
_OLLAMA_MIN_TIMEOUT_SECONDS: Final[int] = 300
#: Connect timeouts stay short even when read timeouts are long.
_CONNECT_TIMEOUT_SECONDS: Final[float] = 10.0

#: How many times :func:`complete_json` re-asks the model to fix invalid JSON.
MAX_JSON_REPAIR_ATTEMPTS: Final[int] = 1
#: Characters of a bad response quoted back to the model in a repair turn.
_REPAIR_ECHO_CHARS: Final[int] = 1200
#: Validation errors quoted in a repair turn (and in the raised error).
_MAX_REPORTED_ERRORS: Final[int] = 8
#: Recursion guard for schema walking.
_MAX_SCHEMA_DEPTH: Final[int] = 16
#: Characters per token, matching ``codelens_analyzer.embeddings.chunking``.
_CHARS_PER_TOKEN: Final[int] = 4

#: Providers already warned about, so a degraded deployment logs once, not once per PR.
_WARNED_PROVIDERS: set[str] = set()


def _warn_once(key: str, event: str, **fields: Any) -> None:
    """Emit ``event`` at warning level the first time ``key`` degrades."""
    if key in _WARNED_PROVIDERS:
        logger.debug(event, **fields)
        return
    _WARNED_PROVIDERS.add(key)
    logger.warning(event, **fields)


# ------------------------------------------------------------------------ dataclasses ---


@dataclass(slots=True)
class LLMMessage:
    """One turn of a chat completion.

    Attributes:
        role: ``"system"``, ``"user"`` or ``"assistant"``. Providers that model the
            system prompt differently (Anthropic, Gemini) remap it themselves.
        content: The message text. Always redacted before it leaves the process.
    """

    role: str
    content: str

    def to_dict(self) -> dict[str, str]:
        """Return the OpenAI-style ``{"role", "content"}`` wire form."""
        return {"role": self.role, "content": self.content}


@dataclass(slots=True)
class LLMResponse:
    """The single response shape every provider returns.

    Attributes:
        text: The model's output. For schema-constrained calls this is the JSON
            document as text, so callers can parse it exactly once.
        model: Model id that served the request (a Prometheus label — keep it bounded).
        tokens_in: Prompt tokens as reported by the provider.
        tokens_out: Completion tokens as reported by the provider.
        cost_usd: Estimated spend. Always ``0.0`` for ``mock`` and ``ollama``.
        latency_ms: Wall-clock round trip, including retries.
        provider: Provider name that actually served the call — ``"mock"`` when a real
            provider degraded, which is how callers detect a fallback.
        finish_reason: Provider-specific stop reason, normalised to a string.
        raw: The decoded response body, for debugging and tests.
    """

    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    provider: str = ""
    finish_reason: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        """Prompt plus completion tokens."""
        return self.tokens_in + self.tokens_out


@runtime_checkable
class LLMProvider(Protocol):
    """The contract every model backend satisfies.

    Only ``isinstance`` checks are supported against this protocol (it has data
    members, so ``issubclass`` is not permitted at runtime).
    """

    #: Stable provider name, used in logs, metrics and :class:`LLMResponse`.
    name: str

    @property
    def available(self) -> bool:
        """Whether the provider is configured well enough to be worth calling."""
        ...

    def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Run one completion.

        Args:
            messages: The conversation, oldest first.
            max_tokens: Output cap; ``None`` uses ``settings.llm_max_tokens``.
            temperature: Sampling temperature; ``None`` uses ``settings.llm_temperature``.
            json_schema: When given, the provider must constrain output to this JSON
                schema using its native structured-output mode.

        Returns:
            A populated :class:`LLMResponse`. Implementations do not raise for
            provider-side failures unless constructed with ``fallback_to_mock=False``.
        """
        ...


# ----------------------------------------------------------------- internal exceptions ---


class _RetryableStatusError(Exception):
    """A 429/5xx response that the retry policy should re-attempt."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.body = body


class _AuthFailure(Exception):
    """A 401/403 response: credentials are wrong, so degrade instead of retrying."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


# ---------------------------------------------------------------------- text helpers ---

_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*```(?:json|jsonc|json5)?\s*\n(?P<body>.*?)\n?\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)


def strip_code_fences(text: str) -> str:
    """Remove a surrounding markdown code fence, if the model added one.

    Args:
        text: Raw model output.

    Returns:
        The fence body, or ``text`` unchanged when it is not fenced.
    """
    match = _FENCE_RE.match(text or "")
    return match.group("body") if match else (text or "")


def extract_json_object(text: str) -> str | None:
    """Return the first balanced JSON object or array embedded in ``text``.

    Models wrap JSON in prose ("Here are the findings: {...} Hope that helps."). This
    scans for the first ``{`` or ``[`` and walks forward tracking depth, ignoring
    brackets inside string literals and honouring backslash escapes.

    Args:
        text: Text that may contain a JSON document.

    Returns:
        The substring spanning the first balanced document, or ``None``.
    """
    start: int | None = None
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text or ""):
        if start is None:
            if char in "{[":
                start = index
                depth = 1
            continue
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _parse_json_payload(text: str) -> tuple[Any | None, str | None]:
    """Best-effort decode of a model response into JSON.

    Returns:
        ``(value, None)`` on success, or ``(None, reason)`` describing the failure.
    """
    candidate = strip_code_fences(text).strip()
    if not candidate:
        return None, "the response was empty"
    try:
        return json.loads(candidate), None
    except ValueError:
        pass
    extracted = extract_json_object(candidate)
    if extracted is None:
        return None, "no JSON object could be found in the response"
    try:
        return json.loads(extracted), None
    except ValueError as exc:
        return None, f"the embedded JSON did not parse: {exc}"


def _estimate_tokens(text: str) -> int:
    """Approximate token count for providers that report no usage block."""
    if not text:
        return 0
    return max(1, -(-len(text) // _CHARS_PER_TOKEN))


def estimate_cost_usd(tokens_in: int, tokens_out: int) -> float:
    """Estimate spend from the configured per-1k prices.

    Args:
        tokens_in: Prompt tokens.
        tokens_out: Completion tokens.

    Returns:
        Cost in USD, ``0.0`` when either price is unset.
    """
    cost_in = (tokens_in / 1000.0) * float(settings.llm_cost_per_1k_input or 0.0)
    cost_out = (tokens_out / 1000.0) * float(settings.llm_cost_per_1k_output or 0.0)
    return round(cost_in + cost_out, 8)


def _resolve_model(provider: str, configured: str | None) -> str:
    """Pick the model id to use, ignoring a value that belongs to another vendor."""
    default = DEFAULT_MODELS.get(provider, DEFAULT_MODELS["mock"])
    model = (configured or "").strip()
    if not model:
        return default
    prefixes = _MODEL_PREFIXES.get(provider)
    if prefixes is None:
        return model
    lowered = model.lower()
    if any(lowered.startswith(prefix) for prefix in prefixes):
        return model
    # Also accept an id that mentions the vendor anywhere (e.g. "us.anthropic.claude-…").
    if any(prefix in lowered for prefix in prefixes):
        return model
    logger.info(
        "llm_model_mismatch",
        provider=provider,
        configured_model=model,
        using_model=default,
    )
    return default


# --------------------------------------------------------------- JSON schema utilities ---


def _resolve_pointer(root: Mapping[str, Any], ref: str) -> Mapping[str, Any] | None:
    """Resolve a local ``#/a/b`` JSON pointer against ``root``."""
    if not ref.startswith("#"):
        return None
    node: Any = root
    for token in ref.lstrip("#").strip("/").split("/"):
        if not token:
            continue
        token = token.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, Mapping) or token not in node:
            return None
        node = node[token]
    return node if isinstance(node, Mapping) else None


def inline_schema_refs(schema: Mapping[str, Any], *, _depth: int = 0) -> dict[str, Any]:
    """Return ``schema`` with every local ``$ref`` expanded and ``$defs`` dropped.

    Gemini's ``responseSchema`` and llama.cpp's grammar compiler (used by Ollama) are
    happiest with a self-contained schema. Expansion is depth-bounded, so a recursive
    schema truncates rather than hanging.

    Args:
        schema: A JSON schema that may use ``$defs`` and ``#/$defs/...`` references.

    Returns:
        An equivalent schema with no ``$ref`` or ``$defs`` keys.
    """
    return _inline(schema, schema, 0)


def _inline(node: Any, root: Mapping[str, Any], depth: int) -> Any:
    """Recursive worker for :func:`inline_schema_refs`."""
    if depth > _MAX_SCHEMA_DEPTH:
        return {}
    if isinstance(node, list):
        return [_inline(item, root, depth + 1) for item in node]
    if not isinstance(node, Mapping):
        return node
    merged: dict[str, Any] = {}
    ref = node.get("$ref")
    if isinstance(ref, str):
        target = _resolve_pointer(root, ref)
        if target is not None:
            merged.update(_inline(target, root, depth + 1))
    for key, value in node.items():
        if key in ("$ref", "$defs", "definitions", "$schema", "$id"):
            continue
        merged[key] = _inline(value, root, depth + 1)
    return merged


#: Keywords Gemini's OpenAPI-flavoured schema object does not accept.
_GEMINI_DROP_KEYS: Final[frozenset[str]] = frozenset(
    {
        "title",
        "additionalProperties",
        "default",
        "examples",
        "const",
        "$comment",
        "allOf",
        "oneOf",
        "not",
    }
)


def _to_gemini_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a JSON schema into Gemini's ``responseSchema`` dialect.

    Gemini expects an OpenAPI 3 subset: upper-case type names, ``nullable`` instead of
    an ``anyOf`` with ``null``, and no ``$ref``/``$defs``/``additionalProperties``.
    """
    return _gemini_node(inline_schema_refs(schema), 0)


def _gemini_node(node: Any, depth: int) -> Any:
    """Recursive worker for :func:`_to_gemini_schema`."""
    if depth > _MAX_SCHEMA_DEPTH:
        return {}
    if isinstance(node, list):
        return [_gemini_node(item, depth + 1) for item in node]
    if not isinstance(node, Mapping):
        return node

    out: dict[str, Any] = {}
    nullable = False
    branches = node.get("anyOf")
    if isinstance(branches, list):
        concrete = [b for b in branches if not (isinstance(b, Mapping) and b.get("type") == "null")]
        nullable = len(concrete) != len(branches)
        if concrete:
            out.update(_gemini_node(concrete[0], depth + 1))

    for key, value in node.items():
        if key in _GEMINI_DROP_KEYS or key == "anyOf":
            continue
        if key == "type":
            if value == "null":
                nullable = True
                continue
            out["type"] = str(value).upper()
        elif key == "properties" and isinstance(value, Mapping):
            out["properties"] = {k: _gemini_node(v, depth + 1) for k, v in value.items()}
        else:
            out[key] = _gemini_node(value, depth + 1)

    if nullable:
        out["nullable"] = True
    return out


def _json_type_of(value: Any) -> str:
    """Map a Python value to its JSON Schema type name."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return "unknown"


def _type_matches(value: Any, expected: str) -> bool:
    """Whether ``value`` satisfies a single JSON Schema ``type`` keyword."""
    actual = _json_type_of(value)
    if expected == "number":
        return actual in ("number", "integer")
    return actual == expected


def validate_against_schema(instance: Any, schema: Mapping[str, Any]) -> list[str]:
    """Validate ``instance`` against the subset of JSON Schema this project emits.

    ``jsonschema`` is deliberately not a runtime dependency (build-contract §14 pins the
    dependency set), and the schemas we generate come from Pydantic, so only a small,
    well-known subset needs support: ``$ref``/``$defs``, ``type``, ``enum``, ``const``,
    ``properties``, ``required``, ``additionalProperties``, ``items``, ``anyOf``,
    ``allOf``, and the numeric/string/array bounds.

    Args:
        instance: The decoded JSON value.
        schema: The schema to check it against.

    Returns:
        A list of human-readable error strings, empty when the instance is valid.
        Capped at :data:`_MAX_REPORTED_ERRORS` so a repair prompt stays small.
    """
    errors: list[str] = []
    _validate_node(instance, schema, schema, "$", errors, 0)
    return errors[:_MAX_REPORTED_ERRORS]


def _validate_node(  # noqa: C901 - a schema validator is inherently a keyword switch
    value: Any,
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    path: str,
    errors: list[str],
    depth: int,
) -> None:
    """Recursive worker for :func:`validate_against_schema`."""
    if depth > _MAX_SCHEMA_DEPTH or len(errors) >= _MAX_REPORTED_ERRORS:
        return
    if not isinstance(schema, Mapping) or not schema:
        return

    ref = schema.get("$ref")
    if isinstance(ref, str):
        target = _resolve_pointer(root, ref)
        if target is not None:
            _validate_node(value, target, root, path, errors, depth + 1)

    branches = schema.get("anyOf") or schema.get("oneOf")
    if (
        isinstance(branches, list)
        and branches
        and not _matches_any(value, branches, root, path, depth)
    ):
        errors.append(f"{path}: does not match any allowed variant")
        return

    for sub in schema.get("allOf") or []:
        if isinstance(sub, Mapping):
            _validate_node(value, sub, root, path, errors, depth + 1)

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must equal {schema['const']!r}")

    allowed = schema.get("enum")
    if isinstance(allowed, list) and value not in allowed:
        errors.append(f"{path}: {value!r} is not one of {allowed}")

    declared = schema.get("type")
    if declared is not None:
        expected = declared if isinstance(declared, list) else [declared]
        if not any(_type_matches(value, str(item)) for item in expected):
            errors.append(f"{path}: expected type {'|'.join(map(str, expected))}, got {value!r}")
            return

    if isinstance(value, Mapping):
        _validate_object(value, schema, root, path, errors, depth)
    elif isinstance(value, (list, tuple)):
        _validate_array(value, schema, root, path, errors, depth)
    elif isinstance(value, str):
        _validate_string(value, schema, path, errors)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        _validate_number(value, schema, path, errors)


def _validate_branch(
    value: Any,
    branch: Any,
    root: Mapping[str, Any],
    path: str,
    depth: int,
) -> list[str]:
    """Validate ``value`` against one ``anyOf`` branch, returning its errors."""
    if not isinstance(branch, Mapping):
        return []
    sub_errors: list[str] = []
    _validate_node(value, branch, root, path, sub_errors, depth)
    return sub_errors


def _matches_any(
    value: Any,
    branches: Sequence[Any],
    root: Mapping[str, Any],
    path: str,
    depth: int,
) -> bool:
    """Whether ``value`` satisfies at least one ``anyOf`` / ``oneOf`` branch."""
    return any(not _validate_branch(value, branch, root, path, depth + 1) for branch in branches)


def _validate_object(
    value: Mapping[str, Any],
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    path: str,
    errors: list[str],
    depth: int,
) -> None:
    """Check ``required``, ``properties`` and ``additionalProperties``."""
    properties = schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    for name in schema.get("required") or []:
        if name not in value:
            errors.append(f"{path}: missing required property {name!r}")
    if schema.get("additionalProperties") is False:
        for name in value:
            if name not in properties:
                errors.append(f"{path}: unexpected property {name!r}")
    for name, sub_schema in properties.items():
        if name in value and isinstance(sub_schema, Mapping):
            _validate_node(value[name], sub_schema, root, f"{path}.{name}", errors, depth + 1)


def _validate_array(
    value: Sequence[Any],
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    path: str,
    errors: list[str],
    depth: int,
) -> None:
    """Check ``items``, ``minItems`` and ``maxItems``."""
    minimum = schema.get("minItems")
    if isinstance(minimum, int) and len(value) < minimum:
        errors.append(f"{path}: needs at least {minimum} items")
    maximum = schema.get("maxItems")
    if isinstance(maximum, int) and len(value) > maximum:
        errors.append(f"{path}: allows at most {maximum} items")
    item_schema = schema.get("items")
    if isinstance(item_schema, Mapping):
        for index, item in enumerate(value):
            if len(errors) >= _MAX_REPORTED_ERRORS:
                return
            _validate_node(item, item_schema, root, f"{path}[{index}]", errors, depth + 1)


def _validate_string(value: str, schema: Mapping[str, Any], path: str, errors: list[str]) -> None:
    """Check ``minLength``, ``maxLength`` and ``pattern``."""
    minimum = schema.get("minLength")
    if isinstance(minimum, int) and len(value) < minimum:
        errors.append(f"{path}: must be at least {minimum} characters")
    maximum = schema.get("maxLength")
    if isinstance(maximum, int) and len(value) > maximum:
        errors.append(f"{path}: must be at most {maximum} characters")
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            if re.search(pattern, value) is None:
                errors.append(f"{path}: does not match pattern {pattern!r}")
        except re.error:  # pragma: no cover - malformed schema, not malformed data
            pass


def _validate_number(value: float, schema: Mapping[str, Any], path: str, errors: list[str]) -> None:
    """Check ``minimum`` and ``maximum``."""
    minimum = schema.get("minimum")
    if isinstance(minimum, (int, float)) and value < minimum:
        errors.append(f"{path}: must be >= {minimum}")
    maximum = schema.get("maximum")
    if isinstance(maximum, (int, float)) and value > maximum:
        errors.append(f"{path}: must be <= {maximum}")


# --------------------------------------------------------------- evidence-block parsing ---


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    """One parsed line of the evidence block rendered by ``app.services.ai.prompts``.

    The rendered grammar is::

        - <file>[:<line>] <name> [<symbol_type>] key=value ... — free text

    Attributes:
        kind: Canonical section name (``"changed_symbols"``, ``"callers"``, ...).
        raw: The line verbatim, minus the leading bullet. Mock findings quote this as
            evidence so that downstream evidence validation matches exactly.
        file_path: Repository-relative path, or ``""``.
        line: 1-based line number, or ``None``.
        name: Symbol or entity name.
        symbol_type: Bracketed type token (``"method"``, ``"function"``, ...), or ``""``.
        fields: ``key=value`` pairs found on the line.
        text: Free text after the ``" — "`` separator.
    """

    kind: str
    raw: str
    file_path: str
    line: int | None
    name: str
    symbol_type: str
    fields: Mapping[str, str]
    text: str

    def flag(self, key: str, *, default: bool = False) -> bool:
        """Interpret ``fields[key]`` as a boolean (``yes``/``true``/``1``)."""
        value = self.fields.get(key)
        if value is None:
            return default
        return value.strip().lower() in ("yes", "true", "1", "y")

    def number(self, key: str, *, default: int = 0) -> int:
        """Interpret ``fields[key]`` as an integer, falling back to ``default``."""
        try:
            return int(str(self.fields.get(key, default)).strip())
        except (TypeError, ValueError):
            return default

    @property
    def location(self) -> str:
        """``"path:line"`` (or just the path when no line is known)."""
        if not self.file_path:
            return ""
        return f"{self.file_path}:{self.line}" if self.line else self.file_path


#: Section heading -> canonical kind. Matched on substrings after lower-casing, most
#: specific first, so ``UNTESTED CHANGED SYMBOLS`` never lands in ``changed_symbols``.
_HEADING_RULES: Final[tuple[tuple[str, str], ...]] = (
    ("untested", "untested"),
    ("missing test", "untested"),
    ("changed symbol", "changed_symbols"),
    ("caller", "callers"),
    ("dependent", "callers"),
    ("static analysis", "tool_findings"),
    ("tool finding", "tool_findings"),
    ("vulnerable", "vulnerable_dependencies"),
    ("churn", "churn"),
    ("hotspot", "churn"),
    ("test", "tests"),
    ("changed file", "changed_files"),
    ("retrieved", "retrieved"),
    ("endpoint", "endpoints"),
    ("cycle", "cycles"),
)

# Headings and bullets are recognised only at column 0. ``render_evidence_block``
# always emits them there, so an indented heading or bullet — as used inside
# ``prompts.FEW_SHOT_FINDINGS`` to *illustrate* the format — is correctly ignored
# rather than mistaken for real evidence.
_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^#{2,6}\s+(?P<title>.+?)\s*$")
_BULLET_RE: Final[re.Pattern[str]] = re.compile(r"^[-*]\s+(?P<body>.+?)\s*$")
_LOCATION_RE: Final[re.Pattern[str]] = re.compile(r"^(?P<file>[^\s=]+?)(?::(?P<line>\d+))?$")
_KEY_VALUE_RE: Final[re.Pattern[str]] = re.compile(r"^(?P<key>[a-z][a-z0-9_]*)=(?P<value>.*)$")
_BRACKET_RE: Final[re.Pattern[str]] = re.compile(r"^\[(?P<type>[a-z_]+)\]$")
#: Separator between the structured part of a record and its free text.
FREE_TEXT_SEPARATOR: Final[str] = " — "


def classify_heading(title: str) -> str:
    """Map an evidence-block heading to a canonical section kind.

    Args:
        title: Heading text, e.g. ``"CHANGED SYMBOLS (3)"``.

    Returns:
        A canonical kind, or ``"other"`` when the heading is unrecognised.
    """
    lowered = title.strip().lower()
    for needle, kind in _HEADING_RULES:
        if needle in lowered:
            return kind
    return "other"


def _looks_like_path(token: str) -> bool:
    """Heuristic: does ``token`` look like a repository-relative file path?"""
    if "=" in token or token.startswith("["):
        return False
    head = token.split(":", 1)[0]
    return "/" in head or ("." in head and not head.endswith("."))


def _parse_record(kind: str, body: str) -> EvidenceRecord:
    """Parse one bullet line of the evidence block into an :class:`EvidenceRecord`."""
    structured, _, free_text = body.partition(FREE_TEXT_SEPARATOR)
    tokens = structured.split()
    file_path = ""
    line: int | None = None
    if tokens and _looks_like_path(tokens[0]):
        match = _LOCATION_RE.match(tokens[0])
        if match:
            file_path = match.group("file")
            raw_line = match.group("line")
            line = int(raw_line) if raw_line else None
            tokens = tokens[1:]

    symbol_type = ""
    fields: dict[str, str] = {}
    name_parts: list[str] = []
    for token in tokens:
        bracket = _BRACKET_RE.match(token)
        if bracket:
            symbol_type = bracket.group("type")
            continue
        pair = _KEY_VALUE_RE.match(token)
        if pair:
            fields[pair.group("key")] = pair.group("value")
            continue
        name_parts.append(token)

    return EvidenceRecord(
        kind=kind,
        raw=body.strip(),
        file_path=file_path,
        line=line,
        name=" ".join(name_parts),
        symbol_type=symbol_type,
        fields=fields,
        text=free_text.strip(),
    )


def parse_evidence_block(prompt: str) -> dict[str, list[EvidenceRecord]]:
    """Parse the evidence block out of a prompt into records grouped by section.

    This is the bridge that makes :class:`MockLLMProvider` genuinely useful: the mock
    reasons over exactly the facts a real model would see, rather than emitting filler.
    It is deliberately tolerant — an unrecognised heading becomes ``"other"`` and a
    malformed line still yields a record with its ``raw`` text intact.

    Args:
        prompt: The concatenated prompt text.

    Returns:
        ``{kind: [records]}`` in the order the sections appeared.
    """
    sections: dict[str, list[EvidenceRecord]] = defaultdict(list)
    kind = "other"
    for raw_line in (prompt or "").splitlines():
        heading = _HEADING_RE.match(raw_line)
        if heading:
            kind = classify_heading(heading.group("title"))
            sections.setdefault(kind, [])
            continue
        bullet = _BULLET_RE.match(raw_line)
        if bullet:
            sections[kind].append(_parse_record(kind, bullet.group("body")))
    return dict(sections)


# ------------------------------------------------------------------------ base provider ---


class _ProviderBase:
    """Shared plumbing: redaction, metrics, retries and graceful degradation."""

    #: Overridden by :class:`MockLLMProvider` to stop infinite fallback recursion.
    _can_fall_back: bool = True

    def __init__(
        self,
        *,
        name: str,
        model: str,
        fallback_to_mock: bool = True,
    ) -> None:
        self.name = name
        self.model = model
        self.fallback_to_mock = fallback_to_mock and self._can_fall_back

    # -- to be provided by subclasses ---------------------------------------------

    @property
    def available(self) -> bool:
        """Whether the provider is configured well enough to be worth calling."""
        return True

    def _invoke(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:  # pragma: no cover - abstract
        """Perform the provider-specific request. Subclasses must override."""
        raise NotImplementedError

    # -- public API ----------------------------------------------------------------

    def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Run one completion, recording metrics and degrading instead of failing.

        Args:
            messages: The conversation, oldest first. Every message is redacted before
                it is serialised onto the wire.
            max_tokens: Output cap; ``None`` uses ``settings.llm_max_tokens``.
            temperature: Sampling temperature; ``None`` uses ``settings.llm_temperature``.
            json_schema: Constrain output to this JSON schema using the provider's
                native structured-output mode.

        Returns:
            An :class:`LLMResponse`. When the provider is unreachable, unauthorised or
            has exhausted its retries, the response is produced by
            :class:`MockLLMProvider` and carries ``provider="mock"``.

        Raises:
            ExternalServiceError: Only when the provider was constructed with
                ``fallback_to_mock=False``.
        """
        safe_messages = [
            LLMMessage(role=message.role, content=redact_secrets(message.content))
            for message in messages
        ]
        resolved_max_tokens = int(max_tokens or settings.llm_max_tokens)
        resolved_temperature = (
            float(temperature) if temperature is not None else float(settings.llm_temperature)
        )

        started = time.perf_counter()
        try:
            with observe(LLM_LATENCY, model=self.model):
                response = self._invoke(
                    safe_messages,
                    max_tokens=resolved_max_tokens,
                    temperature=resolved_temperature,
                    json_schema=json_schema,
                )
        except Exception as exc:
            return self._degrade(
                exc,
                safe_messages,
                max_tokens=resolved_max_tokens,
                temperature=resolved_temperature,
                json_schema=json_schema,
            )

        response.latency_ms = int((time.perf_counter() - started) * 1000)
        record_llm_usage(
            model=response.model,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            cost_usd=response.cost_usd,
        )
        logger.info(
            "llm_completion",
            provider=response.provider,
            model=response.model,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            cost_usd=response.cost_usd,
            latency_ms=response.latency_ms,
            structured=json_schema is not None,
            finish_reason=response.finish_reason,
        )
        return response

    def close(self) -> None:
        """Release any long-lived resources. No-op for providers without a socket."""

    # -- degradation ----------------------------------------------------------------

    def _degrade(
        self,
        exc: BaseException,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:
        """Translate a provider failure into a mock response, or raise."""
        reason, level = _classify_failure(exc)
        detail = redact_secrets(str(exc))[:300]
        if not self.fallback_to_mock:
            raise ExternalServiceError(
                f"LLM provider {self.name!r} failed: {reason}",
                service=self.name,
                details={"reason": reason, "model": self.model},
                retryable=reason in ("timeout", "unreachable", "rate_limited", "server_error"),
            ) from exc

        event = "llm_provider_degraded"
        if level == "error":
            logger.error(event, provider=self.name, model=self.model, reason=reason, error=detail)
        else:
            _warn_once(
                f"{self.name}:{reason}",
                event,
                provider=self.name,
                model=self.model,
                reason=reason,
                error=detail,
            )
        return _mock_singleton().complete(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            json_schema=json_schema,
        )


def _classify_failure(exc: BaseException) -> tuple[str, str]:
    """Map an exception to ``(reason, log_level)``."""
    if isinstance(exc, RetryError):
        inner = exc.last_attempt.exception() if exc.last_attempt else None
        if inner is not None:
            return _classify_failure(inner)
        return "retries_exhausted", "warning"
    if isinstance(exc, _AuthFailure):
        return "unauthorized", "warning"
    if isinstance(exc, _RetryableStatusError):
        return ("rate_limited" if exc.status_code == 429 else "server_error"), "warning"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout", "warning"
    if isinstance(exc, httpx.TransportError):
        return "unreachable", "warning"
    if isinstance(exc, ExternalServiceError):
        return "bad_request", "error"
    return "unexpected_error", "error"


# --------------------------------------------------------------------- mock provider ---


class MockLLMProvider(_ProviderBase):
    """Deterministic, offline provider that reasons over the prompt's evidence block.

    This is the default (``LLM_PROVIDER=mock``) and the universal fallback, so it has to
    be *useful*, not a placeholder. Given a JSON schema it emits a valid instance whose
    findings mirror the verified signals in the prompt:

    * a signature change whose resolved callers were **not** updated in the PR becomes a
      high-confidence ``breaking_change``;
    * a signature change with no stale callers produces **nothing** — the same silence
      the few-shot examples teach a real model (ADR-0009: precision over recall);
    * a public changed symbol with no covering test becomes a ``missing_test``;
    * a high/critical static-analysis finding on a changed line is passed through with
      the tool's own evidence attached.

    Given no schema it renders a markdown PR summary from the same records. Cost is
    always ``0.0`` and output depends only on the prompt, so tests are hermetic.
    """

    _can_fall_back = False

    def __init__(self, *, model: str = "mock") -> None:
        super().__init__(name="mock", model=model, fallback_to_mock=False)

    @property
    def available(self) -> bool:
        """Always ``True``: the mock has no dependencies at all."""
        return True

    def _invoke(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:
        """Synthesise a response from the evidence block in ``messages``."""
        prompt = "\n".join(message.content for message in messages)
        records = parse_evidence_block(prompt)

        if json_schema is None:
            text = _mock_markdown_summary(records)
        else:
            payload = _mock_structured_payload(records, json_schema)
            text = json.dumps(payload, indent=2, sort_keys=False)

        budget = max_tokens * _CHARS_PER_TOKEN
        if len(text) > budget:
            text = text[:budget]

        tokens_in = _estimate_tokens(prompt)
        tokens_out = _estimate_tokens(text)
        return LLMResponse(
            text=text,
            model=self.model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=0.0,
            provider="mock",
            finish_reason="stop",
            raw={"mock": True, "sections": {kind: len(v) for kind, v in records.items()}},
        )


@lru_cache(maxsize=1)
def _mock_singleton() -> MockLLMProvider:
    """The shared mock used as every provider's fallback."""
    return MockLLMProvider()


def _is_findings_schema(schema: Mapping[str, Any]) -> bool:
    """Whether ``schema`` is ``LLMFindingList``-shaped (an object with ``findings``)."""
    properties = schema.get("properties")
    return isinstance(properties, Mapping) and "findings" in properties


def _mock_structured_payload(
    records: Mapping[str, list[EvidenceRecord]],
    schema: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a schema-valid object, specialising the findings schema."""
    if _is_findings_schema(schema):
        return {"findings": _mock_findings(records)}
    instance = _synthesise_instance(schema, schema, records, 0)
    return instance if isinstance(instance, dict) else {}


def _synthesise_instance(
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    records: Mapping[str, list[EvidenceRecord]],
    depth: int,
) -> Any:
    """Produce a minimal valid instance of an arbitrary schema.

    Arrays of strings named like test suggestions are filled from the evidence so that
    ``generate_suggested_tests`` still returns something worth reading offline.
    """
    if depth > _MAX_SCHEMA_DEPTH:
        return None
    ref = schema.get("$ref")
    if isinstance(ref, str):
        target = _resolve_pointer(root, ref)
        if target is not None:
            return _synthesise_instance(target, root, records, depth + 1)
    branches = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(branches, list):
        for branch in branches:
            if isinstance(branch, Mapping) and branch.get("type") != "null":
                return _synthesise_instance(branch, root, records, depth + 1)
        return None

    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    if "const" in schema:
        return schema["const"]

    declared = schema.get("type")
    kind = declared[0] if isinstance(declared, list) and declared else declared
    if kind == "object" or "properties" in schema:
        properties = schema.get("properties")
        properties = properties if isinstance(properties, Mapping) else {}
        required = schema.get("required") or list(properties.keys())
        result: dict[str, Any] = {}
        for name in required:
            sub = properties.get(name)
            if isinstance(sub, Mapping):
                result[name] = _synthesise_named(name, sub, root, records, depth + 1)
        return result
    if kind == "array":
        return []
    if kind == "string":
        return ""
    if kind == "integer":
        return 0
    if kind == "number":
        return 0.0
    if kind == "boolean":
        return False
    return None


def _synthesise_named(
    name: str,
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    records: Mapping[str, list[EvidenceRecord]],
    depth: int,
) -> Any:
    """Synthesise one property, using the evidence when the name is recognisable."""
    lowered = name.lower()
    if "test" in lowered and schema.get("type") == "array":
        suggestions = _mock_test_suggestions(records)
        if suggestions:
            return suggestions
    if lowered in ("summary", "answer", "explanation", "text") and schema.get("type") == "string":
        return _mock_markdown_summary(records)
    return _synthesise_instance(schema, root, records, depth)


#: Field names accepted as "this call site was updated by the pull request".
_UPDATED_FIELDS: Final[tuple[str, ...]] = ("updated_in_pr", "updated", "changed_in_pr")
#: Field names accepted as "this call site still uses the old contract".
_STALE_FIELDS: Final[tuple[str, ...]] = ("stale", "out_of_date")


def _caller_is_updated(caller: EvidenceRecord) -> bool:
    """Whether the evidence states that this call site was updated by the PR.

    Unflagged callers count as **updated**, i.e. as no evidence of breakage. That
    direction is deliberate: an evidence bundle that forgets the flag makes the mock
    quieter, never noisier (ADR-0009). Reporting a breaking change requires the bundle
    to say ``updated_in_pr=no`` explicitly.
    """
    for key in _UPDATED_FIELDS:
        if key in caller.fields:
            return caller.flag(key, default=True)
    for key in _STALE_FIELDS:
        if key in caller.fields:
            return not caller.flag(key)
    return True


def _callee_of(caller: EvidenceRecord) -> str:
    """The symbol a caller record points at, tolerating either rendering."""
    for key in ("calls", "callee", "target"):
        value = caller.fields.get(key)
        if value:
            return value
    for candidate in (caller.name, caller.text):
        _, arrow, tail = candidate.partition("->")
        if arrow:
            words = tail.split()
            if words:
                return words[0]
    return ""


def _stale_callers(records: Mapping[str, list[EvidenceRecord]]) -> dict[str, list[EvidenceRecord]]:
    """Group callers that the PR did **not** update, keyed by the symbol they call."""
    grouped: dict[str, list[EvidenceRecord]] = defaultdict(list)
    for caller in records.get("callers", []):
        if _caller_is_updated(caller):
            continue
        callee = _callee_of(caller)
        if callee:
            grouped[callee].append(caller)
    return grouped


def _mock_findings(records: Mapping[str, list[EvidenceRecord]]) -> list[dict[str, Any]]:
    """Derive findings from the evidence exactly as the deterministic rules would."""
    findings: list[dict[str, Any]] = []
    stale = _stale_callers(records)

    for symbol in records.get("changed_symbols", []):
        if not symbol.flag("signature_changed") or not symbol.file_path:
            continue
        affected = stale.get(symbol.name, [])
        if not affected:
            # Evidence is ambiguous: the signature moved but nothing demonstrably broke.
            # Staying silent is the point (ADR-0009).
            continue
        # Calibrated to match FEW_SHOT_FINDINGS: one resolved, un-updated call site is
        # already proof, not a guess.
        confidence = min(0.95, 0.84 + 0.03 * len(affected))
        evidence = [symbol.raw] + [caller.raw for caller in affected[:4]]
        callers_list = ", ".join(caller.location for caller in affected[:4])
        findings.append(
            {
                "severity": "high",
                "confidence": round(confidence, 2),
                "category": "breaking_change",
                "file": symbol.file_path,
                "line": symbol.line,
                "title": f"Signature change to {symbol.name} may break {len(affected)} caller(s)",
                "explanation": (
                    f"`{symbol.name}` changed its signature in this pull request, but the "
                    f"dependency graph resolves {len(affected)} caller(s) that were not "
                    f"updated: {callers_list}. Each of those call sites still passes the old "
                    "argument list."
                ),
                "evidence": evidence,
                "suggested_action": (
                    "Update the listed call sites, or keep the previous parameters accepted "
                    "with a deprecation shim until they are migrated."
                ),
                "suggested_tests": [
                    f"A regression test that calls {symbol.name} the way "
                    f"{affected[0].name or affected[0].location} does."
                ],
            }
        )

    for symbol in records.get("untested", []) or records.get("changed_symbols", []):
        if not symbol.file_path:
            continue
        if symbol.kind == "changed_symbols" and symbol.flag("tested", default=True):
            continue
        if symbol.kind == "changed_symbols" and not symbol.flag("public", default=False):
            continue
        dependents = symbol.number("dependents")
        confidence = min(0.86, 0.72 + 0.02 * dependents)
        findings.append(
            {
                "severity": "medium" if dependents < 5 else "high",
                "confidence": round(confidence, 2),
                "category": "missing_test",
                "file": symbol.file_path,
                "line": symbol.line,
                "title": f"No test covers {symbol.name}",
                "explanation": (
                    f"`{symbol.name}` was changed in this pull request and no test in the "
                    f"index references it, while {dependents} symbol(s) depend on it. A "
                    "regression here would reach production unnoticed."
                ),
                "evidence": [symbol.raw],
                "suggested_action": (
                    f"Add a test that exercises {symbol.name} along the path this change modified."
                ),
                "suggested_tests": [f"test_{_snake(symbol.name)}"],
            }
        )

    for tool in records.get("tool_findings", []):
        severity = (tool.fields.get("severity") or "medium").lower()
        if severity not in ("high", "critical") or not tool.file_path:
            continue
        confidence = 0.90 if severity == "critical" else 0.84
        rule = tool.name or tool.fields.get("rule") or "tool"
        category = (tool.fields.get("category") or "").lower()
        findings.append(
            {
                "severity": severity,
                "confidence": confidence,
                "category": category if category in _MOCK_CATEGORIES else "security",
                "file": tool.file_path,
                "line": tool.line,
                "title": f"{rule}: {(tool.text or 'static analysis finding')[:120]}",
                "explanation": (
                    f"Static analysis reported `{rule}` at {tool.location} on a line this "
                    f"pull request changed. {tool.text}".strip()
                ),
                "evidence": [tool.raw],
                "suggested_action": "Resolve the reported issue or suppress it with a reason.",
                "suggested_tests": [],
            }
        )

    findings.sort(
        key=lambda item: (
            -_SEVERITY_RANK.get(str(item["severity"]), 0),
            -float(item["confidence"]),
            str(item["file"]),
            int(item["line"] or 0),
        )
    )
    return findings[:_MOCK_MAX_FINDINGS]


#: Severity ordering used to rank mock findings.
_SEVERITY_RANK: Final[Mapping[str, int]] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
    "info": 0,
}
#: Upper bound on mock findings, mirroring ``settings.max_inline_comments``.
_MOCK_MAX_FINDINGS: Final[int] = 12
#: ``FindingCategory`` values the mock is allowed to emit, so its own output always
#: validates against ``LLMFindingList.json_schema()``.
_MOCK_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "breaking_change",
        "missing_test",
        "dependency_risk",
        "complexity",
        "security",
        "lint",
        "type_error",
        "performance",
        "architecture",
        "documentation",
        "duplication",
        "vulnerable_dependency",
        "other",
    }
)

_NON_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"[^0-9a-zA-Z]+")
_CAMEL_BOUNDARY_RE: Final[re.Pattern[str]] = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _snake(name: str) -> str:
    """Convert a qualified symbol name into a snake_case test-name fragment."""
    tail = name.split(".")[-1].split("#")[-1]
    spaced = _CAMEL_BOUNDARY_RE.sub("_", tail)
    return _NON_IDENT_RE.sub("_", spaced).strip("_").lower() or "change"


def _mock_test_suggestions(records: Mapping[str, list[EvidenceRecord]]) -> list[str]:
    """Suggest test names for every changed symbol that has no coverage."""
    suggestions: list[str] = []
    candidates = list(records.get("untested", []))
    candidates += [
        s for s in records.get("changed_symbols", []) if not s.flag("tested", default=True)
    ]
    seen: set[str] = set()
    for record in candidates:
        if not record.name or record.name in seen:
            continue
        seen.add(record.name)
        suggestions.append(
            f"test_{_snake(record.name)} — cover {record.name} "
            f"({record.location or 'changed symbol'})"
        )
    return suggestions[:10]


def _mock_markdown_summary(records: Mapping[str, list[EvidenceRecord]]) -> str:
    """Render a deterministic markdown PR summary from the evidence records."""
    changed = records.get("changed_symbols", [])
    files = records.get("changed_files", [])
    stale = _stale_callers(records)
    untested = [s for s in changed if not s.flag("tested", default=True)]
    untested += records.get("untested", [])
    high_tools = [
        record
        for record in records.get("tool_findings", [])
        if (record.fields.get("severity") or "").lower() in ("high", "critical")
    ]

    lines: list[str] = ["## What changed", ""]
    if files:
        lines.append(f"{len(files)} file(s) touched:")
        for record in files[:10]:
            lines.append(f"- `{record.file_path or record.name}` {record.text}".rstrip())
    elif changed:
        lines.append(f"{len(changed)} symbol(s) changed across this pull request.")
    else:
        lines.append("No parsed symbol changes were detected for this diff.")
    lines.append("")

    if changed:
        lines.append("## Changed symbols")
        lines.append("")
        for record in changed[:12]:
            marker = " (signature changed)" if record.flag("signature_changed") else ""
            lines.append(f"- `{record.location}` **{record.name}**{marker}")
        lines.append("")

    lines.append("## Impact")
    lines.append("")
    caller_count = sum(len(v) for v in stale.values())
    if caller_count:
        lines.append(
            f"{caller_count} resolved caller(s) of the changed symbols were **not** updated "
            "in this pull request:"
        )
        for callee, callers in sorted(stale.items())[:8]:
            joined = ", ".join(caller.location for caller in callers[:5])
            lines.append(f"- `{callee}` — {joined}")
    else:
        lines.append("No un-updated callers of the changed symbols were found in the graph.")
    lines.append("")

    lines.append("## Risk signals")
    lines.append("")
    signals: list[str] = []
    breaking = [s for s in changed if s.flag("signature_changed") and stale.get(s.name)]
    if breaking:
        signals.append(f"{len(breaking)} signature change(s) with un-updated callers")
    if untested:
        signals.append(f"{len(untested)} changed symbol(s) with no covering test")
    if high_tools:
        signals.append(f"{len(high_tools)} high-severity static-analysis finding(s)")
    vulnerable = records.get("vulnerable_dependencies") or []
    if vulnerable:
        signals.append(f"{len(vulnerable)} vulnerable dependency record(s)")
    churn = records.get("churn") or []
    if churn:
        signals.append(f"{len(churn)} touched file(s) with churn history")
    if signals:
        lines.extend(f"- {signal}" for signal in signals)
    else:
        lines.append("- None of the tracked risk signals fired for this change.")
    lines.append("")

    lines.append("## Suggested review focus")
    lines.append("")
    focus: list[str] = []
    for record in breaking[:3]:
        focus.append(f"Verify every call site of `{record.name}` still compiles and behaves.")
    for record in untested[:3]:
        focus.append(f"Add coverage for `{record.name}`.")
    for record in high_tools[:3]:
        focus.append(f"Resolve `{record.name}` at `{record.location}`.")
    if not focus:
        focus.append("Nothing stands out from the evidence; a normal review should suffice.")
    lines.extend(f"{index}. {item}" for index, item in enumerate(focus, start=1))
    lines.append("")
    lines.append(
        "_Generated offline by CodeLens' deterministic evidence summariser (`LLM_PROVIDER=mock`)._"
    )
    return "\n".join(lines)


# ------------------------------------------------------------------ HTTP provider base ---


class _HTTPProvider(_ProviderBase):
    """Base class for the four real providers: one httpx client, one retry policy."""

    def __init__(
        self,
        *,
        name: str,
        model: str,
        timeout_seconds: float,
        retry_attempts: int = RETRY_ATTEMPTS,
        retry_on_timeout: bool = True,
        fallback_to_mock: bool = True,
    ) -> None:
        super().__init__(name=name, model=model, fallback_to_mock=fallback_to_mock)
        self.timeout_seconds = timeout_seconds
        self.retry_attempts = retry_attempts
        self.retry_on_timeout = retry_on_timeout
        self._client: httpx.Client | None = None

    def _new_retrying(self) -> Retrying:
        """Build a fresh retry controller.

        One controller per call rather than one per provider: a ``Retrying`` object
        mutates its own statistics, and providers are process-wide singletons shared by
        the API threadpool.
        """
        retryable: tuple[type[BaseException], ...] = (_RetryableStatusError,)
        if self.retry_on_timeout:
            retryable = (_RetryableStatusError, httpx.TimeoutException)
        return Retrying(
            stop=stop_after_attempt(self.retry_attempts),
            wait=wait_exponential_jitter(initial=RETRY_INITIAL_SECONDS, max=RETRY_MAX_SECONDS),
            retry=retry_if_exception_type(retryable),
            reraise=True,
        )

    @property
    def client(self) -> httpx.Client:
        """The lazily-created, long-lived HTTP client for this provider."""
        if self._client is None:
            self._client = httpx.Client(
                timeout=httpx.Timeout(
                    self.timeout_seconds,
                    connect=_CONNECT_TIMEOUT_SECONDS,
                ),
                follow_redirects=False,
            )
        return self._client

    def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def _post(self, url: str, *, payload: dict[str, Any], headers: dict[str, str]) -> Any:
        """POST ``payload`` and decode the JSON body, classifying failures for retry."""
        response = self.client.post(url, json=payload, headers=headers)
        status = response.status_code
        if status in _AUTH_STATUS_CODES:
            raise _AuthFailure(status)
        if status in RETRYABLE_STATUS_CODES or status >= 500:
            raise _RetryableStatusError(status, redact_secrets(response.text)[:500])
        if status >= 400:
            raise ExternalServiceError(
                f"{self.name} rejected the request with HTTP {status}",
                service=self.name,
                details={"status": status, "body": redact_secrets(response.text)[:500]},
            )
        try:
            return response.json()
        except ValueError as exc:
            raise ExternalServiceError(
                f"{self.name} returned a non-JSON body",
                service=self.name,
                details={"status": status},
            ) from exc

    def _post_with_retry(
        self, url: str, *, payload: dict[str, Any], headers: dict[str, str]
    ) -> Any:
        """Run :meth:`_post` under the shared tenacity policy."""
        return self._new_retrying()(self._post, url, payload=payload, headers=headers)


def _split_system(messages: Sequence[LLMMessage]) -> tuple[str, list[LLMMessage]]:
    """Split a conversation into a joined system prompt and the remaining turns."""
    system_parts = [m.content for m in messages if m.role == "system"]
    rest = [m for m in messages if m.role != "system"]
    return "\n\n".join(part for part in system_parts if part), rest


def _schema_name(schema: Mapping[str, Any], default: str = "structured_output") -> str:
    """Derive a provider-safe schema name from its ``title``."""
    title = str(schema.get("title") or default)
    cleaned = _NON_IDENT_RE.sub("_", title).strip("_")
    return (cleaned or default)[:60]


# --------------------------------------------------------------------- OpenAI provider ---


class OpenAIProvider(_HTTPProvider):
    """OpenAI (or any OpenAI-compatible endpoint) via ``POST /chat/completions``.

    Structured output uses ``response_format={"type": "json_schema", ...}`` with
    ``strict: true``, which is why ``LLMFindingList.json_schema()`` marks every object
    ``additionalProperties: false`` and lists all properties as required.
    """

    #: Default endpoint when ``LLM_BASE_URL`` is unset.
    DEFAULT_BASE_URL: Final[str] = "https://api.openai.com/v1"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        fallback_to_mock: bool = True,
    ) -> None:
        super().__init__(
            name="openai",
            model=_resolve_model("openai", model or settings.llm_model),
            timeout_seconds=float(settings.llm_timeout_seconds),
            fallback_to_mock=fallback_to_mock,
        )
        self.api_key = api_key or settings.llm_api_key or ""
        self.base_url = (base_url or settings.llm_base_url or self.DEFAULT_BASE_URL).rstrip("/")

    @property
    def available(self) -> bool:
        """``True`` when an API key is configured."""
        return bool(self.api_key)

    def _invoke(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:
        """Call ``/chat/completions`` and normalise the reply."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [message.to_dict() for message in messages],
            "temperature": temperature,
        }
        token_field = (
            "max_completion_tokens"
            if self.model.lower().startswith(_OPENAI_COMPLETION_TOKEN_PREFIXES)
            else "max_tokens"
        )
        payload[token_field] = max_tokens
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": _schema_name(json_schema),
                    "schema": dict(json_schema),
                    "strict": True,
                },
            }

        body = self._post_with_retry(
            f"{self.base_url}/chat/completions",
            payload=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )

        choices = body.get("choices") or [{}]
        message = choices[0].get("message") or {}
        usage = body.get("usage") or {}
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        return LLMResponse(
            text=str(message.get("content") or ""),
            model=str(body.get("model") or self.model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=estimate_cost_usd(tokens_in, tokens_out),
            provider=self.name,
            finish_reason=choices[0].get("finish_reason"),
            raw=body if isinstance(body, dict) else {},
        )


# ------------------------------------------------------------------ Anthropic provider ---


class AnthropicProvider(_HTTPProvider):
    """Anthropic via ``POST /v1/messages``.

    Two shape differences from OpenAI are handled here: the system prompt is a
    **top-level** ``system`` field rather than a message, and structured output is forced
    by declaring a single tool whose ``input_schema`` is the requested schema and
    pinning ``tool_choice`` to it.
    """

    #: Anthropic's API root.
    BASE_URL: Final[str] = "https://api.anthropic.com/v1"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        fallback_to_mock: bool = True,
    ) -> None:
        super().__init__(
            name="anthropic",
            model=_resolve_model("anthropic", model or settings.llm_model),
            timeout_seconds=float(settings.llm_timeout_seconds),
            fallback_to_mock=fallback_to_mock,
        )
        self.api_key = api_key or settings.llm_api_key or ""
        self.base_url = (base_url or settings.llm_base_url or self.BASE_URL).rstrip("/")

    @property
    def available(self) -> bool:
        """``True`` when an API key is configured."""
        return bool(self.api_key)

    def _invoke(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:
        """Call ``/messages`` and normalise the reply."""
        system_prompt, turns = _split_system(messages)
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [
                {"role": ("assistant" if m.role == "assistant" else "user"), "content": m.content}
                for m in turns
            ],
        }
        if system_prompt:
            payload["system"] = system_prompt
        if json_schema is not None:
            payload["tools"] = [
                {
                    "name": _ANTHROPIC_JSON_TOOL,
                    "description": (
                        "Return the structured result. Call this tool exactly once and put "
                        "the entire answer in its arguments."
                    ),
                    "input_schema": dict(json_schema),
                }
            ]
            payload["tool_choice"] = {"type": "tool", "name": _ANTHROPIC_JSON_TOOL}

        body = self._post_with_retry(
            f"{self.base_url}/messages",
            payload=payload,
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": ANTHROPIC_VERSION,
                "Content-Type": "application/json",
            },
        )

        text = _anthropic_text(body, structured=json_schema is not None)
        usage = body.get("usage") or {}
        tokens_in = int(usage.get("input_tokens") or 0)
        tokens_out = int(usage.get("output_tokens") or 0)
        return LLMResponse(
            text=text,
            model=str(body.get("model") or self.model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=estimate_cost_usd(tokens_in, tokens_out),
            provider=self.name,
            finish_reason=body.get("stop_reason"),
            raw=body if isinstance(body, dict) else {},
        )


def _anthropic_text(body: Mapping[str, Any], *, structured: bool) -> str:
    """Extract text (or the forced tool's JSON arguments) from a messages response."""
    blocks = body.get("content") or []
    if structured:
        for block in blocks:
            if isinstance(block, Mapping) and block.get("type") == "tool_use":
                return json.dumps(block.get("input") or {})
    parts = [
        str(block.get("text") or "")
        for block in blocks
        if isinstance(block, Mapping) and block.get("type") == "text"
    ]
    return "".join(parts)


# -------------------------------------------------------------------- Bedrock provider ---

#: Bedrock pins the Anthropic wire format with a BODY field rather than a header, and
#: uses its own value for it.
BEDROCK_ANTHROPIC_VERSION: Final[str] = "bedrock-2023-05-31"

#: Bedrock error codes meaning "these credentials may not do this" - never worth a retry.
#: In practice AccessDeniedException is overwhelmingly "model access was never enabled
#: for this account and region" rather than a broken credential, so the log says so.
_BEDROCK_AUTH_CODES: Final[frozenset[str]] = frozenset(
    {
        "AccessDeniedException",
        "UnrecognizedClientException",
        "ExpiredTokenException",
        "InvalidSignatureException",
    }
)

#: Transient Bedrock error codes. boto3 has already retried these to exhaustion by the
#: time they surface here; they are mapped anyway so the metric label and the
#: ``retryable`` flag on the raised error stay truthful.
_BEDROCK_THROTTLE_CODES: Final[frozenset[str]] = frozenset(
    {
        "ThrottlingException",
        "TooManyRequestsException",
        "ServiceQuotaExceededException",
    }
)


class BedrockProvider(_ProviderBase):
    """Any Bedrock chat model, through the ``Converse`` API.

    Converse rather than ``InvokeModel`` because ``InvokeModel`` takes a different
    request body per vendor - Anthropic's Messages format, Nova's, Llama's - while
    Converse normalises all of them behind one shape, including tool use. That matters
    here for a practical reason, not a stylistic one: **Anthropic models on Bedrock
    require a one-off "use case details" form** submitted through the console, and until
    it is, every Anthropic invoke fails. Amazon Nova has no such gate. Converse means
    switching between them is a change to ``BEDROCK_MODEL_ID`` and nothing else.

    **There is no API key.** Authentication is SigV4 over the ambient AWS credential
    chain, which on a deployed instance is the EC2 instance role - so no LLM credential
    exists to put in Parameter Store, rotate, or leak. That is the reason to prefer
    Bedrock for a deployment already living in AWS.

    Structured output is a single tool pinned with ``toolChoice``, the same trick
    :class:`AnthropicProvider` uses. Not every model supports forcing a specific tool
    (Llama 3.3 rejects ``toolConfig.toolChoice.tool`` outright), so the first rejection
    permanently downgrades this instance to unforced tool use; ``complete_json`` still
    extracts and validates the JSON, and re-asks once if it has to.

    boto3 rather than httpx, unlike every other provider in this module, because SigV4
    signing, IMDSv2 credential discovery and automatic credential refresh are precisely
    the things not worth reimplementing. Retries are therefore boto3's, which is why
    this extends :class:`_ProviderBase` and not :class:`_HTTPProvider`.
    """

    def __init__(
        self,
        *,
        region: str | None = None,
        model: str | None = None,
        fallback_to_mock: bool = True,
    ) -> None:
        configured = model or settings.bedrock_model_id or settings.llm_model
        super().__init__(
            name="bedrock",
            model=_resolve_model("bedrock", configured),
            fallback_to_mock=fallback_to_mock,
        )
        self.region = (
            region
            or settings.bedrock_region
            or os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION")
            or "us-east-1"
        )
        self._client: Any | None = None
        self._unavailable_reason: str | None = None

        # Flipped off permanently the first time the model rejects a pinned tool.
        self._supports_forced_tool = True

    @property
    def client(self) -> Any:
        """The lazily-created, long-lived bedrock-runtime client."""
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "bedrock-runtime",
                region_name=self.region,
                config=Config(
                    retries={"max_attempts": RETRY_ATTEMPTS, "mode": "standard"},
                    connect_timeout=_CONNECT_TIMEOUT_SECONDS,
                    read_timeout=float(settings.llm_timeout_seconds),
                    user_agent_extra="codelens-ai",
                ),
            )
        return self._client

    def close(self) -> None:
        """Drop the client; botocore owns its own connection-pool teardown."""
        self._client = None

    @property
    def available(self) -> bool:
        """``True`` when boto3 is importable and the credential chain resolves.

        For every other provider "configured" means "an API key is set". Here it means
        "the AWS SDK can find credentials" - from an instance role, a shared profile, or
        the environment. Checking at selection time rather than mid-analysis is what
        lets :func:`get_llm_provider` log one clear warning and fall back to the mock,
        instead of failing the first pull request that arrives.

        This deliberately does NOT verify model access; that is an account-level
        entitlement and surfaces as ``AccessDeniedException`` on the first call, with a
        log line saying exactly which console page fixes it.
        """
        try:
            import boto3
        except ImportError:  # pragma: no cover - boto3 is in requirements.txt
            self._unavailable_reason = "boto3 is not installed"
            return False

        try:
            credentials = boto3.Session(region_name=self.region).get_credentials()
        except Exception as exc:  # noqa: BLE001 - any resolution failure means unusable
            self._unavailable_reason = redact_secrets(str(exc))[:200]
            return False

        if credentials is None:
            self._unavailable_reason = (
                "no AWS credentials found (instance role, shared profile or environment)"
            )
            return False
        return True

    def _invoke(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:
        """Call ``Converse`` and normalise the reply."""
        system_prompt, turns = _split_system(messages)

        # Converse rejects an empty message list, and a conversation that was nothing
        # but system prompts would produce one.
        if not turns:
            turns = [LLMMessage(role="user", content=system_prompt or "Continue.")]
            system_prompt = ""

        request: dict[str, Any] = {
            "modelId": self.model,
            "messages": [
                {
                    "role": ("assistant" if m.role == "assistant" else "user"),
                    "content": [{"text": m.content}],
                }
                for m in turns
            ],
            "inferenceConfig": {"maxTokens": max_tokens, "temperature": temperature},
        }
        if system_prompt:
            request["system"] = [{"text": system_prompt}]

        body = self._converse(request, json_schema)

        text = _bedrock_text(body, structured=json_schema is not None)
        usage = body.get("usage") or {}
        tokens_in = int(usage.get("inputTokens") or 0)
        tokens_out = int(usage.get("outputTokens") or 0)
        return LLMResponse(
            text=text,
            model=self.model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=estimate_cost_usd(tokens_in, tokens_out),
            provider=self.name,
            finish_reason=body.get("stopReason"),
            raw=body if isinstance(body, dict) else {},
        )

    def _tool_config(self, json_schema: Mapping[str, Any], *, force: bool) -> dict[str, Any]:
        """One tool whose input schema IS the requested schema."""
        config: dict[str, Any] = {
            "tools": [
                {
                    "toolSpec": {
                        "name": _ANTHROPIC_JSON_TOOL,
                        "description": (
                            "Return the structured result. Call this tool exactly once "
                            "and put the entire answer in its arguments."
                        ),
                        "inputSchema": {"json": dict(json_schema)},
                    }
                }
            ]
        }
        if force:
            config["toolChoice"] = {"tool": {"name": _ANTHROPIC_JSON_TOOL}}
        return config

    def _converse(
        self, request: dict[str, Any], json_schema: dict[str, Any] | None
    ) -> Mapping[str, Any]:
        """Issue the call, translating botocore failures into this module's taxonomy.

        Everything downstream - :func:`_classify_failure`, the degradation path, the
        metric labels - is written against ``_AuthFailure``, ``_RetryableStatusError``
        and :class:`ExternalServiceError`. Translating here stops botocore's exception
        hierarchy leaking into any of it.
        """
        from botocore.exceptions import BotoCoreError, ClientError

        if json_schema is not None:
            request["toolConfig"] = self._tool_config(json_schema, force=self._supports_forced_tool)

        try:
            return self.client.converse(**request)
        except ClientError as exc:
            # Some models accept tools but refuse to be pinned to one. That is a
            # capability difference, not a failure: drop the pin, remember it, retry.
            if self._supports_forced_tool and _is_tool_choice_rejection(exc):
                _warn_once(
                    f"bedrock:toolchoice:{self.model}",
                    "bedrock_forced_tool_unsupported",
                    model=self.model,
                    detail="falling back to unforced tool use; complete_json still validates",
                )
                self._supports_forced_tool = False
                if json_schema is not None:
                    request["toolConfig"] = self._tool_config(json_schema, force=False)
                try:
                    return self.client.converse(**request)
                except ClientError as retry_exc:
                    raise self._translate(retry_exc) from retry_exc
            raise self._translate(exc) from exc
        except BotoCoreError as exc:
            # Never reached the service: endpoint resolution, the connection itself, or
            # a credential refresh that failed mid-flight.
            raise ExternalServiceError(
                f"bedrock could not be reached in {self.region}",
                service=self.name,
                details={"error": redact_secrets(str(exc))[:300], "region": self.region},
                retryable=True,
            ) from exc

    def _translate(self, exc: Any) -> BaseException:
        """Map a botocore ``ClientError`` onto this module's exception taxonomy."""
        error = exc.response.get("Error") or {}
        code = str(error.get("Code") or "")
        status = int((exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0)
        message = redact_secrets(str(error.get("Message") or ""))[:500]

        if code in _BEDROCK_AUTH_CODES or status in _AUTH_STATUS_CODES:
            logger.error(
                "bedrock_access_denied",
                model=self.model,
                region=self.region,
                code=code,
                aws_message=message,
                hint=(
                    "if the model is Anthropic, submit the one-off use case details form "
                    "(Bedrock console -> any Anthropic model -> playground); Amazon Nova "
                    "models need no form. Also confirm the caller has bedrock:InvokeModel"
                ),
            )
            return _AuthFailure(status or 403)

        if code in _BEDROCK_THROTTLE_CODES or status == 429:
            return _RetryableStatusError(429, message)

        if status >= 500:
            return _RetryableStatusError(status, message)

        if code == "ResourceNotFoundException":
            # Bedrock returns this for several unrelated problems and only its own
            # message distinguishes them, so log that verbatim rather than guessing.
            logger.error(
                "bedrock_model_not_found",
                model=self.model,
                region=self.region,
                aws_message=message,
                hint=(
                    "one of: (a) an Anthropic model whose use case details form has not "
                    "been submitted for this account; (b) a bare model id where a "
                    "cross-region INFERENCE PROFILE id (the 'us.' prefix) is required; "
                    "(c) a model not offered in this region"
                ),
            )

        return ExternalServiceError(
            f"bedrock rejected the request ({code or status})",
            service=self.name,
            details={
                "code": code,
                "status": status,
                "model": self.model,
                "region": self.region,
                "message": message,
            },
        )


def _is_tool_choice_rejection(exc: Any) -> bool:
    """True when the model accepts tools but not a PINNED tool."""
    message = str((exc.response.get("Error") or {}).get("Message") or "")
    return "toolChoice" in message


def _bedrock_text(body: Mapping[str, Any], *, structured: bool) -> str:
    """Extract text, or the forced tool's JSON arguments, from a Converse response.

    Reasoning models return TWO content blocks: a ``reasoningContent`` block holding
    the chain of thought, then a ``text`` block with the answer. Only the answer is
    wanted, so reasoning blocks are skipped rather than concatenated -- otherwise the
    model's private deliberation would be published into a pull request comment.
    """
    blocks = ((body.get("output") or {}).get("message") or {}).get("content") or []

    if structured:
        for block in blocks:
            if isinstance(block, Mapping) and "toolUse" in block:
                return json.dumps((block["toolUse"] or {}).get("input") or {})

    text = "".join(
        str(block.get("text") or "")
        for block in blocks
        if isinstance(block, Mapping) and "text" in block
    )

    # A reasoning model that runs out of budget mid-thought emits reasoningContent and
    # no text at all, which would otherwise surface as a silently empty summary.
    if not text and body.get("stopReason") == "max_tokens":
        reasoned = any(
            isinstance(block, Mapping) and "reasoningContent" in block for block in blocks
        )
        if reasoned:
            _warn_once(
                "bedrock:reasoning_budget",
                "bedrock_reasoning_consumed_output_budget",
                stop_reason="max_tokens",
                hint=(
                    "the model spent its entire output budget reasoning and emitted no "
                    "answer; raise LLM_MAX_TOKENS or choose a non-reasoning model"
                ),
            )

    return text


# --------------------------------------------------------------------- Gemini provider ---


class GeminiProvider(_HTTPProvider):
    """Google Gemini via ``POST {base}/models/{model}:generateContent?key=…``.

    This is the intended hosted provider (build-contract §13.1): moving from local
    Ollama to Gemini is a one-line change to ``LLM_PROVIDER``. Gemini names the
    assistant role ``"model"``, keeps the system prompt in ``systemInstruction``, and
    takes the JSON schema as ``generationConfig.responseSchema`` in an OpenAPI dialect —
    all three are translated here.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        fallback_to_mock: bool = True,
    ) -> None:
        super().__init__(
            name="gemini",
            model=_resolve_model("gemini", model or settings.gemini_model),
            timeout_seconds=float(settings.llm_timeout_seconds),
            fallback_to_mock=fallback_to_mock,
        )
        self.api_key = api_key or settings.gemini_api_key or settings.llm_api_key or ""
        self.base_url = (base_url or settings.gemini_base_url).rstrip("/")

    @property
    def available(self) -> bool:
        """``True`` when an API key is configured."""
        return bool(self.api_key)

    def _invoke(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:
        """Call ``:generateContent`` and normalise the reply."""
        system_prompt, turns = _split_system(messages)
        generation_config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        }
        if json_schema is not None:
            generation_config["responseMimeType"] = "application/json"
            generation_config["responseSchema"] = _to_gemini_schema(json_schema)

        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "model" if message.role == "assistant" else "user",
                    "parts": [{"text": message.content}],
                }
                for message in turns
            ],
            "generationConfig": generation_config,
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

        endpoint = f"{self.base_url}/models/{self.model}:generateContent"
        body = self._post_with_retry(
            f"{endpoint}?key={self.api_key}",
            payload=payload,
            headers={"Content-Type": "application/json"},
        )

        candidates = body.get("candidates") or []
        first = candidates[0] if candidates else {}
        parts = ((first.get("content") or {}).get("parts")) or []
        text = "".join(str(part.get("text") or "") for part in parts if isinstance(part, Mapping))
        usage = body.get("usageMetadata") or {}
        tokens_in = int(usage.get("promptTokenCount") or 0)
        tokens_out = int(usage.get("candidatesTokenCount") or 0)
        return LLMResponse(
            text=text,
            model=str(body.get("modelVersion") or self.model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=estimate_cost_usd(tokens_in, tokens_out),
            provider=self.name,
            finish_reason=first.get("finishReason"),
            raw=body if isinstance(body, dict) else {},
        )


# --------------------------------------------------------------------- Ollama provider ---


class OllamaProvider(_HTTPProvider):
    """A local model through Ollama's native ``POST /api/chat``.

    The native endpoint is used rather than the OpenAI-compatible shim because its
    ``format`` field accepts a **JSON Schema**, which is how structured findings are
    forced out of a 3B model (build-contract §15).

    Two deliberate differences from the hosted providers: the read timeout is much
    longer, because a cold local model can take a minute to produce its first token; and
    a timeout is *not* retried, because re-queuing a request the GPU is still chewing on
    only makes the queue longer.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        fallback_to_mock: bool = True,
    ) -> None:
        resolved_timeout = float(
            timeout_seconds
            if timeout_seconds is not None
            else max(settings.llm_timeout_seconds, _OLLAMA_MIN_TIMEOUT_SECONDS)
        )
        super().__init__(
            name="ollama",
            model=model or settings.ollama_model,
            timeout_seconds=resolved_timeout,
            retry_attempts=OLLAMA_RETRY_ATTEMPTS,
            retry_on_timeout=False,
            fallback_to_mock=fallback_to_mock,
        )
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")

    @property
    def available(self) -> bool:
        """``True`` when a base URL is configured; reachability is proven per call."""
        return bool(self.base_url)

    def _invoke(
        self,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
        temperature: float,
        json_schema: dict[str, Any] | None,
    ) -> LLMResponse:
        """Call ``/api/chat`` and normalise the reply."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [message.to_dict() for message in messages],
            "stream": False,
            "keep_alive": settings.ollama_keep_alive,
            "options": {
                "temperature": temperature,
                "num_ctx": settings.ollama_num_ctx,
                "num_predict": max_tokens,
            },
        }
        if json_schema is not None:
            payload["format"] = inline_schema_refs(json_schema)

        body = self._post_with_retry(
            f"{self.base_url}/api/chat",
            payload=payload,
            headers={"Content-Type": "application/json"},
        )

        message = body.get("message") or {}
        tokens_in = int(body.get("prompt_eval_count") or 0)
        tokens_out = int(body.get("eval_count") or 0)
        return LLMResponse(
            text=str(message.get("content") or ""),
            model=str(body.get("model") or self.model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=0.0,
            provider=self.name,
            finish_reason=body.get("done_reason"),
            raw=body if isinstance(body, dict) else {},
        )


# ------------------------------------------------------------------------- the factory ---


def _build_provider(name: str) -> _ProviderBase:
    """Construct the provider named ``name`` without validating availability."""
    if name == "openai":
        return OpenAIProvider()
    if name == "anthropic":
        return AnthropicProvider()
    if name == "bedrock":
        return BedrockProvider()
    if name == "gemini":
        return GeminiProvider()
    if name == "ollama":
        return OllamaProvider()
    return _mock_singleton()


@lru_cache(maxsize=len(SUPPORTED_LLM_PROVIDERS) + 1)
def _cached_provider(name: str) -> LLMProvider:
    """Build and cache one provider instance per name."""
    if name not in SUPPORTED_LLM_PROVIDERS:
        _warn_once(
            f"unknown:{name}",
            "llm_provider_unknown",
            provider=name,
            supported=list(SUPPORTED_LLM_PROVIDERS),
        )
        return _mock_singleton()
    try:
        provider = _build_provider(name)
    except Exception as exc:  # pragma: no cover - construction is trivial
        _warn_once(
            f"init:{name}",
            "llm_provider_init_failed",
            provider=name,
            error=redact_secrets(str(exc))[:300],
        )
        return _mock_singleton()

    if not provider.available:
        _warn_once(
            f"unavailable:{name}",
            "llm_provider_unavailable",
            provider=name,
            reason="missing_api_key",
            fallback="mock",
        )
        return _mock_singleton()

    logger.info("llm_provider_selected", provider=provider.name, model=provider.model)
    return provider


def get_llm_provider(name: str | None = None) -> LLMProvider:
    """Return the configured LLM provider, falling back to the mock.

    The result is cached per name for the life of the process, so a degraded
    deployment logs exactly one warning rather than one per pull request.

    Args:
        name: Provider name; ``None`` uses ``settings.llm_provider``.

    Returns:
        A ready :class:`LLMProvider`. Never raises: an unknown name, a missing API key
        or a failed construction all yield :class:`MockLLMProvider` (build-contract §15).
    """
    resolved = (name or settings.llm_provider or "mock").strip().lower()
    return _cached_provider(resolved)


def reset_llm_provider_cache() -> None:
    """Drop the cached providers and the one-shot warning state (tests, config reload)."""
    _cached_provider.cache_clear()
    _WARNED_PROVIDERS.clear()


# --------------------------------------------------------------------- structured calls ---


def complete_json(
    provider: LLMProvider,
    messages: Sequence[LLMMessage],
    schema: Mapping[str, Any],
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
) -> tuple[dict[str, Any], LLMResponse]:
    """Run a completion and return a **schema-valid** object.

    This is the single entry point every structured caller uses. It is defensive by
    design, because even providers with a native structured-output mode occasionally
    wrap JSON in prose or a markdown fence:

    1. ask the provider with its native schema mode;
    2. strip code fences and, failing that, extract the first balanced JSON document;
    3. validate against ``schema`` with :func:`validate_against_schema`;
    4. on failure, re-ask **once** with the offending output and the exact validation
       errors quoted back;
    5. still invalid — raise, rather than hand a half-parsed object to the finding
       pipeline.

    Args:
        provider: The provider to call.
        messages: The conversation.
        schema: JSON schema the response must satisfy, e.g.
            ``LLMFindingList.json_schema()``.
        max_tokens: Output cap; ``None`` uses ``settings.llm_max_tokens``.
        temperature: Sampling temperature; ``None`` uses ``settings.llm_temperature``.

    Returns:
        ``(payload, response)`` — the validated object and the final
        :class:`LLMResponse` (whose ``provider`` field reveals a mock fallback).

    Raises:
        ExternalServiceError: The provider could not be made to produce valid JSON.
    """
    schema_dict = dict(schema)
    turns = list(messages)
    last_error: str = "unknown"
    last_response: LLMResponse | None = None

    for attempt in range(MAX_JSON_REPAIR_ATTEMPTS + 1):
        try:
            response = provider.complete(
                turns,
                max_tokens=max_tokens,
                temperature=temperature,
                json_schema=schema_dict,
            )
        except ExternalServiceError:
            raise
        except Exception as exc:  # pragma: no cover - providers degrade internally
            raise ExternalServiceError(
                "The LLM provider failed while producing structured output.",
                service=getattr(provider, "name", "llm"),
                details={"error": redact_secrets(str(exc))[:300]},
            ) from exc

        last_response = response
        payload, parse_error = _parse_json_payload(response.text)
        if parse_error is not None:
            last_error = parse_error
        elif not isinstance(payload, dict):
            last_error = f"expected a JSON object, got {_json_type_of(payload)}"
        else:
            errors = validate_against_schema(payload, schema_dict)
            if not errors:
                return payload, response
            last_error = "; ".join(errors)

        if attempt >= MAX_JSON_REPAIR_ATTEMPTS:
            break

        logger.warning(
            "llm_json_invalid",
            provider=response.provider,
            model=response.model,
            attempt=attempt + 1,
            error=last_error[:300],
        )
        turns = [
            *messages,
            LLMMessage(role="assistant", content=response.text[:_REPAIR_ECHO_CHARS]),
            LLMMessage(role="user", content=_repair_instruction(last_error)),
        ]

    raise ExternalServiceError(
        "The LLM did not return output matching the required schema.",
        service=getattr(provider, "name", "llm"),
        details={
            "validation_error": last_error[:500],
            "model": getattr(last_response, "model", None),
            "attempts": MAX_JSON_REPAIR_ATTEMPTS + 1,
        },
    )


def _repair_instruction(error: str) -> str:
    """Build the single repair turn sent after invalid structured output."""
    return (
        "Your previous response did not satisfy the required JSON schema.\n\n"
        f"Validation errors:\n{error[:800]}\n\n"
        "Reply with the corrected JSON document only. No prose, no markdown fence, no "
        "explanation — just the object. If you have nothing to report, return the "
        'schema\'s empty form (for findings, that is {"findings": []}).'
    )
