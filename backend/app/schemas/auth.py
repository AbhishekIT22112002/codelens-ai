from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.schemas.user import UserRead

__all__ = [
    "LoginRequest",
    "RegisterRequest",
    "TokenResponse",
    "validate_password_strength",
]

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128

_LETTER_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"\d")

_WEAK_PASSWORDS = frozenset(
    {
        "password",
        "password1",
        "password123",
        "passw0rd",
        "12345678",
        "123456789",
        "1234567890",
        "qwerty123",
        "letmein1",
        "iloveyou1",
        "admin123",
        "welcome1",
        "changeme",
        "codelens",
        "codelens1",
    }
)


def validate_password_strength(value: str) -> str:
    """Reject passwords that are too short, too weak, or badly formed.

    A password must be at least :data:`PASSWORD_MIN_LENGTH` characters, contain at least
    one letter and one digit, carry no leading/trailing whitespace, and not appear on the
    small denylist of very common passwords.

    Args:
        value: The raw plaintext password supplied by the client.

    Returns:
        The password unchanged, when it passes every check.

    Raises:
        ValueError: If the password fails any strength requirement.
    """
    if value != value.strip():
        raise ValueError("password must not start or end with whitespace")
    if len(value) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"password must be at least {PASSWORD_MIN_LENGTH} characters long")
    if len(value) > PASSWORD_MAX_LENGTH:
        raise ValueError(f"password must be at most {PASSWORD_MAX_LENGTH} characters long")
    if not _LETTER_RE.search(value):
        raise ValueError("password must contain at least one letter")
    if not _DIGIT_RE.search(value):
        raise ValueError("password must contain at least one digit")
    if value.lower() in _WEAK_PASSWORDS:
        raise ValueError("password is too common; choose a less predictable password")
    return value


class RegisterRequest(BaseModel):
    """Body of ``POST /auth/register``.

    Registration creates both a user and the organization that owns them.
    """

    model_config = ConfigDict(from_attributes=True)

    email: EmailStr
    password: str = Field(
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description="At least 8 characters, containing a letter and a digit.",
    )
    full_name: str | None = Field(default=None, max_length=200)
    organization_name: str | None = Field(
        default=None,
        max_length=200,
        description="Name for the new organization; derived from the email when omitted.",
    )

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        """Apply :func:`validate_password_strength` to the submitted password."""
        return validate_password_strength(value)

    @field_validator("full_name", "organization_name")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        """Trim surrounding whitespace and normalise empty strings to ``None``."""
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class LoginRequest(BaseModel):
    """Body of ``POST /auth/login``. JSON, not an OAuth2 form post."""

    model_config = ConfigDict(from_attributes=True)

    email: EmailStr
    password: str = Field(min_length=1, max_length=PASSWORD_MAX_LENGTH)


class TokenResponse(BaseModel):
    """Successful authentication result: a bearer token plus the authenticated user."""

    model_config = ConfigDict(from_attributes=True)

    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Token lifetime in seconds.")
    user: UserRead
