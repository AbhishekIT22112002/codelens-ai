"""Swappable embedding providers.

Semantic code search needs a vector for every chunk the analyzer produces. Which model
makes those vectors is configuration (``EMBEDDING_PROVIDER``), not architecture — the
rest of the system only ever sees :class:`Embedder`.

The default is :class:`HashingEmbedder`, and that is a deliberate product decision
(ADR-0011): a clone of this repository with no API keys, no GPU and no model download
still gets working semantic retrieval. It is not a placeholder — it tokenises the way
code is actually written (splitting ``calculateDraft`` and ``calculate_draft`` into the
same subword tokens), adds character trigrams so a near-miss identifier still lands
nearby, and applies the same sublinear term weighting and L2 normalisation a classical
retrieval system would. On identifier-shaped queries it is competitive with a small
neural model; on natural-language questions it is worse, which is exactly why hybrid
retrieval also does symbol search and graph expansion (ADR-0010).

Dimension is load-bearing
-------------------------
A Qdrant collection's vector width is fixed at creation. ``nomic-embed-text`` emits 768
dimensions and ``text-embedding-004`` emits 768, while the ``all-MiniLM-L6-v2`` default
emits 384 — switching provider without recreating the collection is the single most
likely operational mistake here. So every embedder reports its **true** width through
:attr:`Embedder.dimension`, and a per-batch fallback always uses that same width so a
partial failure can never write a vector of the wrong shape.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any, Final, Protocol, runtime_checkable

import httpx

from app.core.config import settings
from app.core.logging import get_logger
from app.core.metrics import EMBEDDING_LATENCY, observe
from codelens_analyzer.security.redaction import redact_secrets

__all__ = [
    "DEFAULT_MODEL_DIMENSIONS",
    "NGRAM_SIZE",
    "SUPPORTED_EMBEDDING_PROVIDERS",
    "BedrockEmbedder",
    "Embedder",
    "GeminiEmbedder",
    "HashingEmbedder",
    "OllamaEmbedder",
    "OpenAIEmbedder",
    "SentenceTransformerEmbedder",
    "get_embedder",
    "reset_embedder_cache",
    "split_identifier",
    "tokenize_code",
]

logger = get_logger(__name__)

#: Accepted values of ``EMBEDDING_PROVIDER`` (aliases are resolved in
#: :func:`_normalise_provider`).
SUPPORTED_EMBEDDING_PROVIDERS: Final[tuple[str, ...]] = (
    "hash",
    "sentence-transformers",
    "openai",
    "bedrock",
    "gemini",
    "ollama",
)

#: True output width of the models we know about. Used so that
#: ``QdrantStore.ensure_collection`` is told the real width rather than the configured
#: one — see the module docstring.
DEFAULT_MODEL_DIMENSIONS: Final[Mapping[str, int]] = {
    # OpenAI
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
    # AWS Bedrock. Titan v2 is Matryoshka-truncatable to 512 or 256; the entry here
    # is its native width and BedrockEmbedder reports the configured one instead.
    "amazon.titan-embed-text-v2:0": 1024,
    "amazon.titan-embed-text-v1": 1536,
    "cohere.embed-english-v3": 1024,
    "cohere.embed-multilingual-v3": 1024,
    # Google
    "text-embedding-004": 768,
    "embedding-001": 768,
    # Ollama
    "nomic-embed-text": 768,
    "mxbai-embed-large": 1024,
    "all-minilm": 384,
    "snowflake-arctic-embed": 1024,
    # sentence-transformers
    "all-MiniLM-L6-v2": 384,
    "all-MiniLM-L12-v2": 384,
    "all-mpnet-base-v2": 768,
    "BAAI/bge-small-en-v1.5": 384,
}

#: OpenAI models that accept a ``dimensions`` parameter to truncate their output.
_OPENAI_TRUNCATABLE: Final[frozenset[str]] = frozenset(
    {"text-embedding-3-small", "text-embedding-3-large"}
)

#: Character n-gram size used by :class:`HashingEmbedder`.
NGRAM_SIZE: Final[int] = 3
#: Weight of a whole-token feature.
_TOKEN_WEIGHT: Final[float] = 1.0
#: Weight of a character-trigram feature, below the token weight so exact identifier
#: matches dominate fuzzy subword overlap.
_NGRAM_WEIGHT: Final[float] = 0.35
#: Longest text hashed per chunk; beyond this the tail adds noise, not signal.
_MAX_HASH_CHARS: Final[int] = 20000
#: Longest token that contributes trigrams (guards against minified bundles).
_MAX_NGRAM_TOKEN_CHARS: Final[int] = 40

#: Request timeout for remote embedding endpoints, in seconds.
_EMBED_TIMEOUT_SECONDS: Final[float] = 60.0
#: Connect timeout for remote embedding endpoints, in seconds.
_CONNECT_TIMEOUT_SECONDS: Final[float] = 10.0

#: Providers already warned about, so a degraded deployment logs once, not per batch.
_WARNED: set[str] = set()


def _warn_once(key: str, event: str, **fields: Any) -> None:
    """Emit ``event`` at warning level the first time ``key`` degrades."""
    if key in _WARNED:
        logger.debug(event, **fields)
        return
    _WARNED.add(key)
    logger.warning(event, **fields)


def _batched(items: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    """Yield consecutive slices of ``items`` of at most ``size`` elements.

    ``itertools.batched`` is 3.12+ and this code must also run on 3.11
    (build-contract §0).
    """
    step = max(1, size)
    for start in range(0, len(items), step):
        yield items[start : start + step]


# ------------------------------------------------------------------------- protocol ---


@runtime_checkable
class Embedder(Protocol):
    """The contract every embedding backend satisfies.

    Only ``isinstance`` checks are supported (the protocol has data members).
    """

    #: Stable provider name, used in logs and in the vector-store payload.
    name: str

    @property
    def dimension(self) -> int:
        """The true width of the vectors this embedder produces."""
        ...

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a list of texts, returning one vector per input in the same order."""
        ...

    def embed_one(self, text: str) -> list[float]:
        """Embed a single text."""
        ...


# ------------------------------------------------------------------- tokenisation ---

_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")
#: Splits ``camelCase`` and ``HTTPServer`` at the right places.
_CAMEL_RE: Final[re.Pattern[str]] = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def split_identifier(identifier: str) -> list[str]:
    """Split a code identifier into lower-cased subword tokens.

    ``calculate_draft``, ``calculateDraft`` and ``CalculateDraft`` all become
    ``["calculate", "draft"]``, and ``HTTPServerFactory`` becomes
    ``["http", "server", "factory"]``. This is the single most important difference
    between a hashing embedder that works on code and one that does not: without it,
    two names for the same concept share no features at all.

    Args:
        identifier: A single identifier (no whitespace expected).

    Returns:
        Lower-cased subword tokens, in order, empty parts dropped.
    """
    parts: list[str] = []
    for chunk in identifier.replace("-", "_").split("_"):
        if not chunk:
            continue
        parts.extend(piece.lower() for piece in _CAMEL_RE.split(chunk) if piece)
    return parts


def tokenize_code(text: str) -> list[str]:
    """Tokenise source code (or a natural-language query) for lexical matching.

    Emits the whole identifier *and* its subword parts, so both ``calculate_draft``
    (exact) and ``draft`` (partial) queries hit. Also used by keyword search in the
    retrieval layer, which is why it is public.

    Args:
        text: Source text, a docstring, or a user's question.

    Returns:
        Lower-cased tokens, with duplicates preserved so term frequency is meaningful.
    """
    tokens: list[str] = []
    for match in _WORD_RE.findall(text[:_MAX_HASH_CHARS]):
        lowered = match.lower()
        tokens.append(lowered)
        parts = split_identifier(match)
        if len(parts) > 1:
            tokens.extend(parts)
    return tokens


def _char_ngrams(token: str) -> list[str]:
    """Character n-grams of ``token``, with boundary markers.

    The ``^``/``$`` markers make prefixes and suffixes distinct features, so
    ``get_user`` and ``user_getter`` do not collapse onto each other.
    """
    if len(token) > _MAX_NGRAM_TOKEN_CHARS:
        return []
    padded = f"^{token}$"
    if len(padded) <= NGRAM_SIZE:
        return [padded]
    return [padded[i : i + NGRAM_SIZE] for i in range(len(padded) - NGRAM_SIZE + 1)]


def _signed_bucket(feature: str, dimension: int) -> tuple[int, float]:
    """Hash ``feature`` to a bucket and a sign.

    ``blake2b`` rather than :func:`hash` because Python randomises string hashing per
    process: a vector written by the indexer must be reproducible by the query path in a
    different worker, tomorrow.
    """
    digest = hashlib.blake2b(feature.encode("utf-8", "replace"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    return value % dimension, (1.0 if value >> 63 else -1.0)


# ------------------------------------------------------------------- base embedder ---


class _BaseEmbedder:
    """Shared batching, metrics and per-batch degradation."""

    def __init__(self, *, name: str, dimension: int) -> None:
        self.name = name
        self._dimension = int(dimension)

    @property
    def dimension(self) -> int:
        """The true width of the vectors this embedder produces."""
        return self._dimension

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:  # pragma: no cover
        """Embed one batch. Subclasses must override."""
        raise NotImplementedError

    def _fallback_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Vectors used when :meth:`_embed_batch` fails for this batch only."""
        return _hashing_fallback(self.dimension)._embed_batch(texts)

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed ``texts`` in batches of ``settings.embedding_batch_size``.

        A batch that fails degrades to :class:`HashingEmbedder` **for that batch only**,
        at this embedder's dimension, so one flaky HTTP call cannot fail a whole
        repository index or write a vector of the wrong width.

        Args:
            texts: Texts to embed.

        Returns:
            One vector per input, in input order.
        """
        if not texts:
            return []
        vectors: list[list[float]] = []
        for batch in _batched(texts, settings.embedding_batch_size):
            with observe(EMBEDDING_LATENCY):
                vectors.extend(self._embed_batch_safely(batch))
        return vectors

    def _embed_batch_safely(self, batch: Sequence[str]) -> list[list[float]]:
        """Embed one batch, degrading to the hashing embedder on any failure."""
        try:
            result = self._embed_batch(batch)
        except Exception as exc:
            _warn_once(
                f"{self.name}:batch",
                "embedding_batch_failed",
                provider=self.name,
                dimension=self.dimension,
                batch_size=len(batch),
                error=redact_secrets(str(exc))[:300],
                fallback="hash",
            )
            return self._fallback_batch(batch)
        if len(result) != len(batch):
            _warn_once(
                f"{self.name}:count",
                "embedding_batch_incomplete",
                provider=self.name,
                expected=len(batch),
                received=len(result),
                fallback="hash",
            )
            return self._fallback_batch(batch)
        return result

    def embed_one(self, text: str) -> list[float]:
        """Embed a single text.

        Args:
            text: The text to embed.

        Returns:
            One vector of length :attr:`dimension`.
        """
        vectors = self.embed([text])
        return vectors[0] if vectors else [0.0] * self.dimension


# ---------------------------------------------------------------- hashing embedder ---


class HashingEmbedder(_BaseEmbedder):
    """Deterministic, dependency-free embeddings of hashed code features.

    The pipeline, per text:

    1. tokenise with :func:`tokenize_code` — whole identifiers *and* their camelCase /
       snake_case subwords, lower-cased;
    2. add character trigrams of each distinct token, with boundary markers;
    3. weight each feature by sublinear term frequency (``1 + log(count)``), which stops
       a loop variable repeated forty times from dominating the vector;
    4. hash each feature into one of :attr:`dimension` buckets with a **signed** hash,
       so colliding features cancel on average instead of always reinforcing;
    5. L2-normalise, which makes Qdrant's cosine distance equal a dot product.

    Identical input always produces an identical vector, in any process, on any machine.
    """

    def __init__(self, dimension: int | None = None) -> None:
        super().__init__(
            name="hash",
            dimension=max(8, int(dimension or settings.embedding_dimension)),
        )

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed a batch. Purely local, so batching only shapes the metrics."""
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        """Build one normalised feature vector."""
        dimension = self.dimension
        vector = [0.0] * dimension
        tokens = tokenize_code(text or "")
        if not tokens:
            return vector

        token_counts = Counter(tokens)
        for token, count in token_counts.items():
            weight = _TOKEN_WEIGHT * (1.0 + math.log(count))
            bucket, sign = _signed_bucket(f"t:{token}", dimension)
            vector[bucket] += sign * weight

        gram_counts: Counter[str] = Counter()
        for token in token_counts:
            gram_counts.update(_char_ngrams(token))
        for gram, count in gram_counts.items():
            weight = _NGRAM_WEIGHT * (1.0 + math.log(count))
            bucket, sign = _signed_bucket(f"g:{gram}", dimension)
            vector[bucket] += sign * weight

        norm = math.sqrt(sum(value * value for value in vector))
        if norm > 0.0:
            vector = [value / norm for value in vector]
        return vector


@lru_cache(maxsize=8)
def _hashing_fallback(dimension: int) -> HashingEmbedder:
    """Cached hashing embedder at a specific width, used as everyone's fallback."""
    return HashingEmbedder(dimension)


# -------------------------------------------------- sentence-transformers embedder ---


class SentenceTransformerEmbedder(_BaseEmbedder):
    """A local sentence-transformers model, loaded once per process.

    ``sentence-transformers`` is **not** a pinned dependency (build-contract §14): it
    drags in torch, which more than triples the image. It is imported lazily so that a
    deployment which installs it gets a better embedder, and one that does not still
    works.
    """

    def __init__(self, model_name: str | None = None) -> None:
        self.model_name = model_name or settings.embedding_model
        super().__init__(
            name="sentence-transformers",
            dimension=DEFAULT_MODEL_DIMENSIONS.get(self.model_name, settings.embedding_dimension),
        )
        self._model: Any | None = None

    def ensure_loaded(self) -> None:
        """Load the model, updating :attr:`dimension` to the model's real width.

        Raises:
            RuntimeError: ``sentence-transformers`` is missing or the model failed to
                load. Callers (see :func:`get_embedder`) treat that as "use hashing".
        """
        if self._model is not None:
            return
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError(
                "sentence-transformers is not installed; install it or set EMBEDDING_PROVIDER=hash"
            ) from exc
        try:
            model = SentenceTransformer(self.model_name)
            width = int(model.get_sentence_embedding_dimension() or self._dimension)
        except Exception as exc:
            raise RuntimeError(f"could not load {self.model_name!r}: {exc}") from exc
        self._model = model
        self._dimension = width
        logger.info(
            "embedder_loaded",
            provider=self.name,
            model=self.model_name,
            dimension=width,
        )

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Encode one batch with the loaded model."""
        self.ensure_loaded()
        model = self._model
        if model is None:  # pragma: no cover - ensure_loaded raises instead
            raise RuntimeError("the sentence-transformers model is not loaded")
        raw = model.encode(
            list(texts),
            batch_size=settings.embedding_batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        return [[float(value) for value in row] for row in raw]


# ------------------------------------------------------------- HTTP embedder base ---


class _HTTPEmbedder(_BaseEmbedder):
    """Base class for remote embedding endpoints: one client, one timeout."""

    def __init__(self, *, name: str, dimension: int) -> None:
        super().__init__(name=name, dimension=dimension)
        self._client: httpx.Client | None = None

    @property
    def client(self) -> httpx.Client:
        """The lazily-created, long-lived HTTP client for this embedder."""
        if self._client is None:
            self._client = httpx.Client(
                timeout=httpx.Timeout(_EMBED_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS),
                follow_redirects=False,
            )
        return self._client

    def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def _post(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> Any:
        """POST and decode, raising on any non-2xx so the batch can degrade.

        The error is built by hand rather than by ``response.raise_for_status()``,
        because httpx puts the **full request URL** in that message — and Gemini carries
        its API key in the query string. A credential must not be able to reach a log
        line by way of an exception message.
        """
        response = self.client.post(url, json=payload, headers=headers)
        if response.status_code >= 400:
            raise RuntimeError(
                f"{self.name} embeddings returned HTTP {response.status_code}: "
                f"{redact_secrets(response.text)[:200]}"
            )
        return response.json()

    def _coerce(self, vectors: Sequence[Sequence[float]]) -> list[list[float]]:
        """Coerce provider output to floats and check the width once."""
        out = [[float(value) for value in vector] for vector in vectors]
        for vector in out:
            if len(vector) != self.dimension:
                raise ValueError(
                    f"{self.name} returned {len(vector)} dimensions, expected {self.dimension}"
                )
        return out


class OpenAIEmbedder(_HTTPEmbedder):
    """OpenAI (or an OpenAI-compatible endpoint) via ``POST /embeddings``.

    ``text-embedding-3-*`` supports Matryoshka truncation, so when
    ``EMBEDDING_DIMENSION`` is smaller than the model's native width the ``dimensions``
    parameter is sent and the smaller width is reported — that keeps an existing 384-wide
    Qdrant collection usable after switching to OpenAI.
    """

    #: Default endpoint when ``LLM_BASE_URL`` is unset.
    DEFAULT_BASE_URL: Final[str] = "https://api.openai.com/v1"
    #: Model used when ``EMBEDDING_MODEL`` names a non-OpenAI model.
    DEFAULT_MODEL: Final[str] = "text-embedding-3-small"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ) -> None:
        configured = (model or settings.embedding_model or "").strip()
        self.model = configured if configured.startswith("text-embedding") else self.DEFAULT_MODEL
        native = DEFAULT_MODEL_DIMENSIONS.get(self.model, 1536)
        self._truncate_to: int | None = None
        width = native
        if self.model in _OPENAI_TRUNCATABLE and 0 < settings.embedding_dimension < native:
            self._truncate_to = settings.embedding_dimension
            width = settings.embedding_dimension
        super().__init__(name="openai", dimension=width)
        self.api_key = api_key or settings.llm_api_key or ""
        self.base_url = (base_url or settings.llm_base_url or self.DEFAULT_BASE_URL).rstrip("/")

    @property
    def available(self) -> bool:
        """``True`` when an API key is configured."""
        return bool(self.api_key)

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed one batch through ``/embeddings``."""
        payload: dict[str, Any] = {"model": self.model, "input": list(texts)}
        if self._truncate_to:
            payload["dimensions"] = self._truncate_to
        body = self._post(
            f"{self.base_url}/embeddings",
            payload,
            {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        items = sorted(body.get("data") or [], key=lambda item: int(item.get("index") or 0))
        return self._coerce([item.get("embedding") or [] for item in items])


class GeminiEmbedder(_HTTPEmbedder):
    """Google Gemini via ``POST {base}/models/{model}:batchEmbedContents``.

    ``text-embedding-004`` is **768** dimensions, not the 384 default: switching to it
    requires a new Qdrant collection, which ``QdrantStore.ensure_collection`` refuses to
    corrupt (build-contract §15).
    """

    #: Model used when ``EMBEDDING_MODEL`` names a non-Gemini model.
    DEFAULT_MODEL: Final[str] = "text-embedding-004"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ) -> None:
        configured = (model or settings.gemini_embedding_model or "").strip()
        self.model = configured or self.DEFAULT_MODEL
        super().__init__(
            name="gemini",
            dimension=DEFAULT_MODEL_DIMENSIONS.get(self.model, 768),
        )
        self.api_key = api_key or settings.gemini_api_key or settings.llm_api_key or ""
        self.base_url = (base_url or settings.gemini_base_url).rstrip("/")

    @property
    def available(self) -> bool:
        """``True`` when an API key is configured."""
        return bool(self.api_key)

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed one batch through ``:batchEmbedContents``."""
        model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        payload = {
            "requests": [
                {
                    "model": model_path,
                    "content": {"parts": [{"text": text}]},
                    "taskType": "RETRIEVAL_DOCUMENT",
                }
                for text in texts
            ]
        }
        body = self._post(
            f"{self.base_url}/{model_path}:batchEmbedContents?key={self.api_key}",
            payload,
            {"Content-Type": "application/json"},
        )
        embeddings = body.get("embeddings") or []
        return self._coerce([item.get("values") or [] for item in embeddings])


class OllamaEmbedder(_HTTPEmbedder):
    """A local embedding model through Ollama's ``POST /api/embed``.

    The batch endpoint (``input`` as a list) is used rather than the older
    ``/api/embeddings`` single-text endpoint, so ``EMBEDDING_BATCH_SIZE`` translates
    into one HTTP round trip instead of many. ``nomic-embed-text`` is **768**
    dimensions.
    """

    def __init__(self, *, base_url: str | None = None, model: str | None = None) -> None:
        self.model = model or settings.ollama_embedding_model
        super().__init__(
            name="ollama",
            dimension=DEFAULT_MODEL_DIMENSIONS.get(self.model.split(":")[0], 768),
        )
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")

    @property
    def available(self) -> bool:
        """``True`` when a base URL is configured; reachability is proven per batch."""
        return bool(self.base_url)

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed one batch through ``/api/embed``."""
        body = self._post(
            f"{self.base_url}/api/embed",
            {"model": self.model, "input": list(texts), "keep_alive": settings.ollama_keep_alive},
            {"Content-Type": "application/json"},
        )
        raw = body.get("embeddings")
        if raw is None and body.get("embedding") is not None:
            raw = [body["embedding"]]
        return self._coerce(raw or [])


# --------------------------------------------------------------------- the factory ---

#: ``EMBEDDING_PROVIDER`` aliases -> canonical provider name.
#: Titan embeds exactly one text per InvokeModel call, so a batch of N is N calls.
#: Cohere on Bedrock takes up to 96 texts in one call, which is why it is worth the
#: extra branch in :meth:`BedrockEmbedder._embed_batch`.
_COHERE_MAX_BATCH: Final[int] = 96


class BedrockEmbedder(_BaseEmbedder):
    """Embeddings from Amazon Bedrock, with no API key.

    Like :class:`~app.services.ai.llm.BedrockProvider`, authentication is SigV4 over the
    ambient AWS credential chain - the EC2 instance role on a deployed box - so there is
    no secret to store or rotate.

    Two model families are handled because they have genuinely different shapes:

    ``amazon.titan-embed-text-v2:0`` (default)
        One text per request, Matryoshka-truncatable to 1024, 512 or 256 dimensions via
        the ``dimensions`` field. A batch therefore becomes N concurrent requests, capped
        by ``BEDROCK_EMBEDDING_CONCURRENCY`` - unbounded fan-out would trip Bedrock's
        per-account request quota and blow the worker's memory ceiling at the same time.

    ``cohere.embed-*-v3``
        Up to 96 texts per request, fixed 1024 dimensions. Much better for indexing a
        whole repository, and used as a single call when selected.

    ``EMBEDDING_DIMENSION`` is honoured only where the model actually supports it; for a
    fixed-width model the true width is reported instead, so
    ``QdrantStore.ensure_collection`` is told the real number and cannot create a
    collection that silently mismatches the vectors written into it.
    """

    #: Model used when ``EMBEDDING_MODEL`` names something that is not a Bedrock model.
    DEFAULT_MODEL: Final[str] = "amazon.titan-embed-text-v2:0"

    #: Widths Titan v2 can be truncated to.
    _TITAN_V2_DIMENSIONS: Final[frozenset[int]] = frozenset({256, 512, 1024})

    def __init__(
        self,
        *,
        region: str | None = None,
        model: str | None = None,
    ) -> None:
        configured = (model or settings.bedrock_embedding_model or "").strip()
        self.model = configured or self.DEFAULT_MODEL
        self.is_cohere = self.model.startswith("cohere.")
        self.is_titan_v2 = self.model.startswith("amazon.titan-embed-text-v2")

        native = DEFAULT_MODEL_DIMENSIONS.get(self.model, 1024)
        if self.is_titan_v2 and settings.embedding_dimension in self._TITAN_V2_DIMENSIONS:
            width = int(settings.embedding_dimension)
        else:
            width = native
            if self.is_titan_v2 and settings.embedding_dimension != native:
                _warn_once(
                    "bedrock:dimension",
                    "bedrock_embedding_dimension_unsupported",
                    configured=settings.embedding_dimension,
                    using=native,
                    supported=sorted(self._TITAN_V2_DIMENSIONS),
                )

        super().__init__(name="bedrock", dimension=width)

        self.region = (
            region
            or settings.bedrock_region
            or os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION")
            or "us-east-1"
        )
        self._client: Any | None = None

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
                    retries={"max_attempts": 3, "mode": "standard"},
                    connect_timeout=_CONNECT_TIMEOUT_SECONDS,
                    read_timeout=_EMBED_TIMEOUT_SECONDS,
                    # botocore's default pool is 10; a larger fan-out would queue on it.
                    max_pool_connections=max(10, settings.bedrock_embedding_concurrency * 2),
                    user_agent_extra="codelens-ai",
                ),
            )
        return self._client

    def close(self) -> None:
        """Drop the client; botocore owns its own connection-pool teardown."""
        self._client = None

    @property
    def available(self) -> bool:
        """``True`` when boto3 is importable and the AWS credential chain resolves."""
        try:
            import boto3
        except ImportError:  # pragma: no cover - boto3 is in requirements.txt
            return False
        try:
            return boto3.Session(region_name=self.region).get_credentials() is not None
        except Exception:  # noqa: BLE001 - any resolution failure means unusable
            return False

    def _invoke(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """One InvokeModel round trip, returning the decoded body.

        Errors are raised as plain ``RuntimeError`` on purpose: ``_embed_batch_safely``
        catches everything and degrades that batch to the hashing embedder at the same
        width, so a Bedrock outage slows retrieval quality rather than failing an index.
        """
        response = self.client.invoke_model(
            modelId=self.model,
            accept="application/json",
            contentType="application/json",
            body=json.dumps(payload),
        )
        return json.loads(response["body"].read())

    def _embed_one(self, text: str) -> list[float]:
        """Embed a single text with Titan."""
        payload: dict[str, Any] = {"inputText": text}
        if self.is_titan_v2:
            payload["dimensions"] = self.dimension
            payload["normalize"] = True
        body = self._invoke(payload)
        return [float(value) for value in (body.get("embedding") or [])]

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed one batch, using whichever shape the selected model supports."""
        if not texts:
            return []

        if self.is_cohere:
            vectors: list[list[float]] = []
            for start in range(0, len(texts), _COHERE_MAX_BATCH):
                chunk = texts[start : start + _COHERE_MAX_BATCH]
                body = self._invoke(
                    {"texts": list(chunk), "input_type": "search_document", "truncate": "END"}
                )
                vectors.extend(body.get("embeddings") or [])
            return self._coerce(vectors)

        # Titan: one call per text. Sequentially this would dominate index time, so the
        # batch fans out - bounded, because Bedrock enforces per-account request quotas.
        workers = max(1, min(int(settings.bedrock_embedding_concurrency), len(texts)))
        if workers == 1:
            return self._coerce([self._embed_one(text) for text in texts])

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bedrock-embed") as pool:
            # executor.map preserves input order, which _BaseEmbedder.embed relies on.
            return self._coerce(list(pool.map(self._embed_one, texts)))

    def _coerce(self, vectors: Sequence[Sequence[float]]) -> list[list[float]]:
        """Coerce to floats and verify the width, as ``_HTTPEmbedder`` does."""
        out = [[float(value) for value in vector] for vector in vectors]
        for vector in out:
            if len(vector) != self.dimension:
                raise ValueError(
                    f"{self.name} returned {len(vector)} dimensions, expected {self.dimension}"
                )
        return out


_PROVIDER_ALIASES: Final[Mapping[str, str]] = {
    "hash": "hash",
    "hashing": "hash",
    "local": "hash",
    "none": "hash",
    "sentence-transformers": "sentence-transformers",
    "sentence_transformers": "sentence-transformers",
    "sentencetransformers": "sentence-transformers",
    "st": "sentence-transformers",
    "minilm": "sentence-transformers",
    "openai": "openai",
    "bedrock": "bedrock",
    "aws": "bedrock",
    "titan": "bedrock",
    "gemini": "gemini",
    "google": "gemini",
    "ollama": "ollama",
}


def _normalise_provider(value: str | None) -> str:
    """Resolve a configured provider name to a canonical one."""
    return _PROVIDER_ALIASES.get((value or "hash").strip().lower(), "")


def _build_embedder(provider: str) -> Embedder:
    """Construct the named embedder, raising when it is not usable."""
    if provider == "sentence-transformers":
        embedder = SentenceTransformerEmbedder()
        embedder.ensure_loaded()
        return embedder
    if provider == "openai":
        remote: OpenAIEmbedder | GeminiEmbedder | OllamaEmbedder | BedrockEmbedder = (
            OpenAIEmbedder()
        )
    elif provider == "bedrock":
        remote = BedrockEmbedder()
    elif provider == "gemini":
        remote = GeminiEmbedder()
    elif provider == "ollama":
        remote = OllamaEmbedder()
    else:
        return HashingEmbedder()
    if not remote.available:
        raise RuntimeError(f"{provider} embeddings are not configured (missing credentials)")
    return remote


@lru_cache(maxsize=1)
def get_embedder() -> Embedder:
    """Return the process-wide embedder selected by ``EMBEDDING_PROVIDER``.

    Never raises. An unknown provider, a missing API key or a model that will not load
    logs one warning and yields :class:`HashingEmbedder`, so indexing and retrieval keep
    working with no credentials at all (build-contract §15).

    Returns:
        A cached :class:`Embedder`.
    """
    configured = settings.embedding_provider
    provider = _normalise_provider(configured)
    if not provider:
        _warn_once(
            f"unknown:{configured}",
            "embedding_provider_unknown",
            provider=configured,
            supported=list(SUPPORTED_EMBEDDING_PROVIDERS),
            fallback="hash",
        )
        return HashingEmbedder()

    try:
        embedder = _build_embedder(provider)
    except Exception as exc:
        _warn_once(
            f"init:{provider}",
            "embedding_provider_unavailable",
            provider=provider,
            error=redact_secrets(str(exc))[:300],
            fallback="hash",
        )
        return HashingEmbedder()

    if embedder.dimension != settings.embedding_dimension:
        logger.warning(
            "embedding_dimension_mismatch",
            provider=embedder.name,
            model_dimension=embedder.dimension,
            configured_dimension=settings.embedding_dimension,
            hint=(
                "EMBEDDING_DIMENSION does not match the model. The vector store uses the "
                "model's width; an existing collection of a different width must be "
                "recreated."
            ),
        )
    logger.info("embedder_selected", provider=embedder.name, dimension=embedder.dimension)
    return embedder


def reset_embedder_cache() -> None:
    """Drop the cached embedder and the one-shot warning state (tests, config reload)."""
    get_embedder.cache_clear()
    _hashing_fallback.cache_clear()
    _WARNED.clear()
