"""Application error hierarchy.

Every failure that should reach a client as a structured response is a subclass of
:class:`CodeLensError`. ``app/main.py`` registers exception handlers that render
:meth:`CodeLensError.to_dict` as JSON::

    {"error": {"code": "not_found", "message": "...", "details": {...}}}

Workers use the retryability markers: Celery tasks are declared with
``autoretry_for=(TransientError,)``, so anything that may succeed on a later attempt
must be raised (or re-raised) as :class:`TransientError`, and anything that never will
must be raised as :class:`PermanentError`.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "AnalysisError",
    "AuthError",
    "CodeLensError",
    "ConflictError",
    "ExternalServiceError",
    "NotFoundError",
    "PermanentError",
    "PermissionDeniedError",
    "RateLimitError",
    "TransientError",
    "ValidationError",
]


class CodeLensError(Exception):
    """Base class for every application error.

    Args:
        message: Human-readable message. Defaults to the class-level ``message``.
        status_code: HTTP status used by the FastAPI exception handler.
        code: Stable machine-readable error code (snake_case).
        details: Optional JSON-serialisable payload with extra context.
    """

    #: Default HTTP status for this error class.
    status_code: int = 500
    #: Default machine-readable code for this error class.
    code: str = "internal_error"
    #: Default human-readable message for this error class.
    message: str = "An unexpected internal error occurred."
    #: Whether a worker should retry the operation that raised this error.
    retryable: bool = False

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.message = message or type(self).message
        self.status_code = status_code if status_code is not None else type(self).status_code
        self.code = code or type(self).code
        self.details: dict[str, Any] = dict(details or {})
        self.retryable = type(self).retryable if retryable is None else retryable
        self.headers: dict[str, str] = dict(headers or {})
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        """Render the error as the JSON body returned to API clients."""
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }

    def with_details(self, **details: Any) -> CodeLensError:
        """Attach extra context and return ``self`` (handy while re-raising)."""
        self.details.update(details)
        return self

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(code={self.code!r}, status_code={self.status_code!r}, "
            f"message={self.message!r}, details={self.details!r})"
        )

    def __str__(self) -> str:
        return self.message


class NotFoundError(CodeLensError):
    """A requested resource does not exist (or is not visible to the caller)."""

    status_code = 404
    code = "not_found"
    message = "The requested resource was not found."


class PermissionDeniedError(CodeLensError):
    """The caller is authenticated but not allowed to perform the operation."""

    status_code = 403
    code = "permission_denied"
    message = "You do not have permission to perform this action."


class AuthError(CodeLensError):
    """Authentication is missing, malformed or expired."""

    status_code = 401
    code = "unauthorized"
    message = "Authentication credentials were missing or invalid."

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            details=details,
            retryable=retryable,
            headers=headers,
        )
        self.headers.setdefault("WWW-Authenticate", "Bearer")


class ValidationError(CodeLensError):
    """Input failed semantic validation (schema validation is handled by FastAPI)."""

    status_code = 422
    code = "validation_error"
    message = "The request payload failed validation."


class ConflictError(CodeLensError):
    """The operation conflicts with the current state of the resource."""

    status_code = 409
    code = "conflict"
    message = "The request conflicts with the current state of the resource."


class RateLimitError(CodeLensError):
    """The caller exceeded a rate limit."""

    status_code = 429
    code = "rate_limited"
    message = "Rate limit exceeded. Please retry later."

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after: int | None = None,
        limit: int | None = None,
        remaining: int = 0,
        reset_at: int | None = None,
        status_code: int | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            details=details,
            headers=headers,
        )
        self.retry_after = retry_after
        if retry_after is not None:
            self.details.setdefault("retry_after", retry_after)
            self.headers.setdefault("Retry-After", str(retry_after))
        if limit is not None:
            self.details.setdefault("limit", limit)
            self.headers.setdefault("X-RateLimit-Limit", str(limit))
            self.headers.setdefault("X-RateLimit-Remaining", str(max(remaining, 0)))
        if reset_at is not None:
            self.details.setdefault("reset_at", reset_at)
            self.headers.setdefault("X-RateLimit-Reset", str(reset_at))


class ExternalServiceError(CodeLensError):
    """An upstream dependency (GitHub, LLM provider, Qdrant, ...) failed."""

    status_code = 502
    code = "external_service_error"
    message = "An upstream service failed to respond correctly."

    def __init__(
        self,
        message: str | None = None,
        *,
        service: str | None = None,
        status_code: int | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            details=details,
            retryable=retryable,
            headers=headers,
        )
        self.service = service
        if service:
            self.details.setdefault("service", service)


class AnalysisError(CodeLensError):
    """The analysis pipeline failed for a reason that is not the caller's fault."""

    status_code = 500
    code = "analysis_error"
    message = "The analysis pipeline failed."


class TransientError(CodeLensError):
    """A failure that is expected to succeed on a later attempt.

    Celery tasks declare ``autoretry_for=(TransientError,)``; raising this triggers the
    exponential-backoff retry policy instead of failing the job outright.
    """

    status_code = 503
    code = "transient_error"
    message = "A temporary failure occurred. The operation will be retried."
    retryable = True


class PermanentError(CodeLensError):
    """A failure that will never succeed on retry — fail the job immediately."""

    status_code = 500
    code = "permanent_error"
    message = "The operation failed permanently and will not be retried."
    retryable = False
