"""Application configuration.

A single :class:`Settings` object (pydantic-settings v2) is the only place environment
variables are read. Every field maps to an environment variable with the same name in
UPPER CASE (``database_url`` -> ``DATABASE_URL``), optionally loaded from a ``.env`` file.

Import the cached singleton::

    from app.core.config import settings
"""

from __future__ import annotations

import base64
import json
import warnings
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Final

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

__all__ = ["DEV_SECRET_KEY", "Settings", "get_settings", "settings"]

#: Placeholder secret used for local development. Refused when ``ENVIRONMENT=production``.
DEV_SECRET_KEY: Final[str] = "dev-insecure-secret-key-change-me"

_PEM_MARKER: Final[str] = "-----BEGIN"

#: ``list[str]`` fields that must accept a bare comma-separated env value. ``NoDecode``
#: disables pydantic-settings' automatic JSON decoding so our ``mode="before"`` validator
#: sees the raw string.
CsvList = Annotated[list[str], NoDecode]


class Settings(BaseSettings):
    """Typed application settings, resolved from the environment and ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---------------------------------------------------------------- application ----
    app_name: str = "CodeLens AI"
    environment: str = "development"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"

    # ------------------------------------------------------------------- security ----
    secret_key: str = DEV_SECRET_KEY
    access_token_expire_minutes: int = 60 * 24
    algorithm: str = "HS256"

    # ------------------------------------------------------------------- database ----
    database_url: str = "postgresql+psycopg://codelens:codelens@localhost:5432/codelens"
    database_pool_size: int = 10
    database_max_overflow: int = 20

    # -------------------------------------------------------------- redis / celery ----
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # --------------------------------------------------------------------- qdrant ----
    qdrant_url: str | None = None
    qdrant_api_key: str | None = None
    qdrant_collection: str = "codelens_symbols"

    # ----------------------------------------------------------------- github app ----
    github_app_id: str = ""
    github_app_private_key: str | None = None
    github_app_private_key_path: str | None = None
    github_webhook_secret: str = ""
    github_client_id: str = ""
    github_client_secret: str = ""
    github_api_url: str = "https://api.github.com"
    github_oauth_redirect_uri: str = "http://localhost:8000/api/v1/github/callback"

    # ------------------------------------------------------------------------ llm ----
    llm_provider: str = "mock"
    llm_model: str = "gpt-4o-mini"
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_max_tokens: int = 2048
    llm_temperature: float = 0.1
    llm_timeout_seconds: int = 60
    llm_cost_per_1k_input: float = 0.00015
    llm_cost_per_1k_output: float = 0.0006

    # Ollama — the recommended way to run a real model locally with no API key.
    # Served by the profile-gated `ollama` compose service; see ADR-0011.
    ollama_base_url: str = "http://ollama:11434"
    ollama_model: str = "qwen2.5-coder:3b"
    ollama_embedding_model: str = "nomic-embed-text"
    ollama_keep_alive: str = "10m"
    ollama_num_ctx: int = 8192

    # Gemini — the intended hosted provider once CodeLens is deployed. Selecting it is a
    # pure configuration change (LLM_PROVIDER=gemini); see build-contract section 13.1.
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-2.0-flash"
    gemini_embedding_model: str = "text-embedding-004"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"

    # AWS Bedrock — Anthropic models with NO API key anywhere in the system.
    #
    # Every other provider needs a secret in the environment. Bedrock authenticates with
    # SigV4 over the ambient AWS credential chain, which on a deployed instance is the
    # EC2 instance role: there is no LLM credential to store, rotate, leak or commit.
    #
    # ``bedrock_region`` falls back to AWS_REGION/AWS_DEFAULT_REGION and then us-east-1.
    # ``bedrock_model_id`` is usually an INFERENCE PROFILE id (the ``us.`` prefix), not a
    # bare model id: current Anthropic models on Bedrock can only be invoked through one,
    # and a bare id fails with ValidationException.
    bedrock_region: str | None = None
    bedrock_model_id: str = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    bedrock_embedding_model: str = "amazon.titan-embed-text-v2:0"
    #: Titan Text Embeddings V2 embeds ONE text per call, so a batch is N calls issued
    #: concurrently. Kept low: the worker container is memory-capped and Bedrock applies
    #: per-account request quotas.
    bedrock_embedding_concurrency: int = 4

    # ------------------------------------------------------------ code at rest ----
    #
    # Whether the vector store keeps the source text of each chunk beside its vector.
    #
    # FALSE BY DEFAULT, AND THAT IS A PRODUCT DECISION, NOT A TUNABLE. Retrieval needs
    # the text to build a prompt, so the obvious implementation writes every indexed
    # function body into Qdrant -- which means an analysed repository's source lives, in
    # full and in plaintext, in a second datastore for as long as the index does. For a
    # tool customers point at private code, "we do not store your code" is worth more
    # than the round trip it costs to honour.
    #
    # With this off, a point holds the vector plus where the code came from (path,
    # commit, line range) and the retriever re-reads those lines from GitHub through the
    # installation token when it actually needs them. Nothing is at rest.
    #
    # Turning it on is legitimate for a single-tenant self-hosted deployment where the
    # index and the source already share a trust boundary, and it removes the GitHub
    # round trip from every answer.
    store_chunk_text: bool = False

    #: Whether a working copy survives the analysis that created it.
    #:
    #: Off by default, for the same reason as ``store_chunk_text``: a retained clone is
    #: the customer's source, in full, on the analysis host. Turning it on trades that
    #: for a much cheaper re-index (a fetch rather than a clone) and is reasonable on a
    #: single-tenant self-hosted box.
    retain_clones: bool = False

    #: Chunks hydrated per answer. Retrieval ranks far more than it shows, so this bounds
    #: the GitHub round trips to the handful actually put in front of the model.
    hydrate_chunk_limit: int = 12

    # ----------------------------------------------------------------- embeddings ----
    embedding_provider: str = "hash"
    embedding_model: str = "all-MiniLM-L6-v2"
    embedding_dimension: int = 384
    embedding_batch_size: int = 32

    # -------------------------------------------------------- ingestion / analysis ----
    clone_dir: str = "/tmp/codelens/repos"  # overridden in every real deployment
    max_repo_size_mb: int = 500
    max_file_size_kb: int = 1024
    max_files_per_repo: int = 20000
    analysis_timeout_seconds: int = 900
    clone_timeout_seconds: int = 300
    static_analysis_timeout_seconds: int = 120

    # ------------------------------------------------------------------- findings ----
    finding_confidence_threshold: float = 0.7
    max_inline_comments: int = 15
    min_severity_to_publish: str = "medium"

    # ------------------------------------------------------------------ http/cors ----
    rate_limit_per_minute: int = 120
    cors_origins: CsvList = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://localhost:8080",
            "http://127.0.0.1:5173",
        ]
    )
    frontend_url: str = "http://localhost:5173"

    # -------------------------------------------------------------- observability ----
    otel_enabled: bool = False
    otel_exporter_otlp_endpoint: str | None = None
    prometheus_enabled: bool = True
    log_level: str = "INFO"
    log_json: bool = True

    # ------------------------------------------------------------------ validators ----

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: Any) -> Any:
        """Accept a JSON list, a comma-separated string, or an actual list."""
        if value is None or value == "":
            return []
        if isinstance(value, str):
            raw = value.strip()
            if raw.startswith("["):
                try:
                    decoded = json.loads(raw)
                except ValueError as exc:  # pragma: no cover - defensive
                    raise ValueError(f"CORS_ORIGINS is not valid JSON: {exc}") from exc
                if not isinstance(decoded, list):
                    raise ValueError("CORS_ORIGINS JSON must be a list of strings")
                return [str(item).strip() for item in decoded if str(item).strip()]
            return [part.strip() for part in raw.split(",") if part.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("CORS_ORIGINS must be a list or a comma-separated string")

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: Any) -> str:
        level = str(value or "INFO").strip().upper()
        allowed = {"CRITICAL", "ERROR", "WARNING", "WARN", "INFO", "DEBUG", "NOTSET"}
        if level not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}, got {value!r}")
        return "WARNING" if level == "WARN" else level

    @field_validator("min_severity_to_publish", mode="before")
    @classmethod
    def _normalise_min_severity(cls, value: Any) -> str:
        severity = str(value or "medium").strip().lower()
        allowed = {"info", "low", "medium", "high", "critical"}
        if severity not in allowed:
            raise ValueError(
                f"MIN_SEVERITY_TO_PUBLISH must be one of {sorted(allowed)}, got {value!r}"
            )
        return severity

    @field_validator("environment", mode="before")
    @classmethod
    def _normalise_environment(cls, value: Any) -> str:
        return str(value or "development").strip().lower()

    @field_validator("api_v1_prefix", mode="before")
    @classmethod
    def _normalise_prefix(cls, value: Any) -> str:
        prefix = str(value or "/api/v1").strip().rstrip("/")
        return prefix if prefix.startswith("/") else f"/{prefix}"

    @field_validator("finding_confidence_threshold")
    @classmethod
    def _check_confidence(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("FINDING_CONFIDENCE_THRESHOLD must be between 0 and 1")
        return value

    @field_validator("embedding_dimension")
    @classmethod
    def _check_dimension(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("EMBEDDING_DIMENSION must be a positive integer")
        return value

    @model_validator(mode="after")
    def _check_production_hardening(self) -> Settings:
        """Refuse obviously unsafe configuration when running in production."""
        if self.is_production and self.secret_key == DEV_SECRET_KEY:
            raise ValueError(
                "SECRET_KEY must be set to a strong random value when ENVIRONMENT=production"
            )
        if self.is_production and self.debug:
            warnings.warn(
                "DEBUG is enabled while ENVIRONMENT=production; disable it.",
                RuntimeWarning,
                stacklevel=2,
            )
        return self

    # ------------------------------------------------------------------ properties ----

    @property
    def is_production(self) -> bool:
        """True when running in a production-like environment."""
        return self.environment in {"production", "prod"}

    @property
    def is_development(self) -> bool:
        """True when running locally in development mode."""
        return self.environment in {"development", "dev", "local"}

    @property
    def is_testing(self) -> bool:
        """True when running under the test suite."""
        return self.environment in {"test", "testing", "ci"}

    @property
    def sqlalchemy_url(self) -> str:
        """``database_url`` normalised to an explicit SQLAlchemy driver (psycopg 3)."""
        url = self.database_url.strip()
        for legacy in ("postgres://", "postgresql://"):
            if url.startswith(legacy):
                return "postgresql+psycopg://" + url[len(legacy) :]
        return url

    @property
    def clone_path(self) -> Path:
        """``clone_dir`` as a :class:`pathlib.Path`."""
        return Path(self.clone_dir).expanduser()

    @property
    def max_file_size_bytes(self) -> int:
        """``max_file_size_kb`` expressed in bytes."""
        return self.max_file_size_kb * 1024

    @property
    def max_repo_size_bytes(self) -> int:
        """``max_repo_size_mb`` expressed in bytes."""
        return self.max_repo_size_mb * 1024 * 1024

    @property
    def github_private_key_pem(self) -> str | None:
        """Resolve the GitHub App private key from its inline value or from disk.

        Accepts a literal PEM, a PEM with escaped ``\\n`` sequences (the usual way of
        stuffing a key into a ``.env`` file), or a base64-encoded PEM. Falls back to
        ``github_app_private_key_path``. Returns ``None`` when no key is configured.
        """
        raw = self.github_app_private_key
        if raw:
            key = raw.strip().strip('"').strip("'").replace("\\n", "\n")
            if _PEM_MARKER not in key:
                decoded = _try_b64_decode(key)
                if decoded and _PEM_MARKER in decoded:
                    key = decoded
            if _PEM_MARKER in key:
                return key if key.endswith("\n") else key + "\n"

        path_value = self.github_app_private_key_path
        if path_value:
            path = Path(path_value).expanduser()
            try:
                if path.is_file():
                    return path.read_text(encoding="utf-8")
            except OSError as exc:  # pragma: no cover - filesystem dependent
                warnings.warn(
                    f"Could not read GITHUB_APP_PRIVATE_KEY_PATH={path}: {exc}",
                    RuntimeWarning,
                    stacklevel=2,
                )
        return None

    @property
    def github_app_configured(self) -> bool:
        """True when enough GitHub App credentials exist to sign installation tokens."""
        return bool(self.github_app_id and self.github_private_key_pem)

    @property
    def github_oauth_configured(self) -> bool:
        """True when the GitHub OAuth (login) client credentials are present."""
        return bool(self.github_client_id and self.github_client_secret)

    @property
    def github_webhooks_configured(self) -> bool:
        """True when webhook payload signatures can be verified."""
        return bool(self.github_webhook_secret)

    @property
    def qdrant_configured(self) -> bool:
        """True when a Qdrant endpoint is configured."""
        return bool(self.qdrant_url)


def _try_b64_decode(value: str) -> str | None:
    """Best-effort base64 decode used when a PEM is supplied base64-encoded."""
    try:
        return base64.b64decode(value, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide cached :class:`Settings` instance."""
    return Settings()


#: Module-level singleton. Prefer importing this over calling ``get_settings()``.
settings: Settings = get_settings()
