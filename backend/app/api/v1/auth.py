"""Registration, login, logout and "who am I".

Four endpoints and one hard rule: **nothing in this module may log an email address, a
password or a token.** Log lines here carry the user id and the organization id, which
are opaque UUIDs, and nothing else. An access log that records who tried to sign in is a
credential-stuffing target list; one that records a token is a session handover.

Two design points worth stating out loud, because both are easy to get subtly wrong:

**Login is a JSON endpoint, not an OAuth2 form post.** Build-contract section 5 and
``docs/api.md`` section 2 are explicit, and ``app.api.deps`` uses ``HTTPBearer`` rather
than ``OAuth2PasswordBearer`` to match. So the body is
:class:`~app.schemas.auth.LoginRequest`, not ``OAuth2PasswordRequestForm``.

**Login takes the same time whether or not the email exists.** See
:func:`login` — the unknown-email branch verifies against a throwaway hash so the
password-hashing cost is paid either way. Without that, response latency answers "is
this address registered?" for every address an attacker cares to try, which is a real
account-enumeration vector and the first step of most credential-stuffing campaigns.

Registration allocates a tenant: a new user always arrives with a brand-new
:class:`~app.models.organization.Organization`, and is its ``OWNER``. There is no
"join an existing organization" path here; invitations are a separate flow.
"""

from __future__ import annotations

import secrets
from typing import Annotated, Final

from fastapi import APIRouter, Body, Depends, status
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, SessionDep
from app.core.config import settings
from app.core.errors import AuthError, ConflictError, PermissionDeniedError
from app.core.logging import get_logger
from app.core.rate_limit import rate_limit
from app.core.security import create_access_token, hash_password, verify_password
from app.models.enums import UserRole
from app.models.user import User
from app.repositories.organization import OrganizationRepo
from app.repositories.user import UserRepo
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse
from app.schemas.common import Message
from app.schemas.user import UserRead

__all__ = ["LOGIN_RATE_LIMIT", "REGISTER_RATE_LIMIT", "router"]

logger = get_logger(__name__)

router = APIRouter()

#: Sign-in attempts allowed per minute, per client identity. Far below the global
#: ``rate_limit_per_minute`` because this endpoint is the one worth brute-forcing, and a
#: human who has typed their password wrong ten times in a minute is not helped by an
#: eleventh attempt.
LOGIN_RATE_LIMIT: Final[int] = 10

#: Sign-ups allowed per minute, per client identity — enough for a real person and a
#: retry, low enough that scripted account creation is not free.
REGISTER_RATE_LIMIT: Final[int] = 5

#: A valid bcrypt hash of a value nobody knows, used to burn the same CPU on the
#: "no such account" branch of :func:`login` as on the "wrong password" branch.
#:
#: Computed once at import (one bcrypt round at cost 12, ~0.3s of startup) rather than
#: per request. The plaintext is a fresh 32-byte random token that is never stored, so no
#: password can ever verify against it — the comparison result is discarded regardless.
_DUMMY_PASSWORD_HASH: Final[str] = hash_password(secrets.token_urlsafe(32))


# =========================================================== token construction ==


def _issue_token(user: User) -> TokenResponse:
    """Mint an access token for ``user`` and wrap it with their profile.

    ``organization_id`` and ``role`` ride along as non-authoritative claims: they make a
    token self-describing for debugging and let a client render the UI before its first
    API call, but nothing server-side trusts them. Authorization always re-reads the
    user row (``app.api.deps.get_current_user``), so a role change or a deactivation
    takes effect on the very next request instead of when the token expires.

    Args:
        user: The authenticated user.

    Returns:
        The bearer token, its lifetime in seconds, and the user profile.
    """
    expires_in = settings.access_token_expire_minutes * 60
    token = create_access_token(
        str(user.id),
        extra={"org": str(user.organization_id), "role": user.role.value},
    )
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        expires_in=expires_in,
        user=UserRead.model_validate(user),
    )


def _organization_name(payload: RegisterRequest) -> str:
    """Choose a display name for the organization allocated at registration.

    Preference order: the name the user gave, then their full name, then the local part
    of their email address. The slug is derived and de-duplicated downstream by
    :meth:`~app.repositories.organization.OrganizationRepo.create_for_user`.

    Args:
        payload: The validated registration body.

    Returns:
        A non-empty display name.
    """
    if payload.organization_name:
        return payload.organization_name
    if payload.full_name:
        return payload.full_name
    local_part = str(payload.email).split("@", 1)[0].strip()
    return local_part or "My organization"


# ====================================================================== routes ==


@router.post(
    "/auth/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an account and its organization",
    dependencies=[Depends(rate_limit(REGISTER_RATE_LIMIT, 60, scope="auth:register"))],
    responses={
        409: {"description": "An account already exists for this email address."},
        422: {"description": "The email is malformed or the password is too weak."},
        429: {"description": "Too many sign-up attempts from this client."},
    },
)
def register(
    payload: Annotated[RegisterRequest, Body(description="New account details.")],
    db: SessionDep,
) -> TokenResponse:
    """Register a new user together with the organization that will own their data.

    Requires: no authentication — this is how an account comes into existence.

    Registration is one atomic unit of work: an organization is created, the user is
    created inside it as its ``OWNER``, and both are committed together. Password
    strength is enforced by :class:`~app.schemas.auth.RegisterRequest` before this
    function runs, and the plaintext is hashed inside
    :meth:`~app.repositories.user.UserRepo.create_with_password` — it is never stored,
    logged, or echoed back in any response or error.

    The returned token is identical to the one ``POST /auth/login`` issues, so a client
    can sign the user straight in without a second round trip.

    Args:
        payload: Email, password, and optional display and organization names.
        db: Request-scoped session.

    Returns:
        A bearer token and the newly created user.

    Raises:
        ConflictError: 409 — the email is already registered. Deliberately *not*
            disguised: registration must tell you the address is taken, or the form is
            unusable. That is a different trade-off from :func:`login`, which must not.
    """
    users = UserRepo(db)
    email = str(payload.email).strip()

    if users.get_by_email(email) is not None:
        raise ConflictError("An account with this email address already exists.")

    organization = OrganizationRepo(db).create_for_user(_organization_name(payload))
    try:
        user = users.create_with_password(
            organization_id=organization.id,
            email=email,
            password=payload.password,
            full_name=payload.full_name,
            # The first member of a fresh tenant owns it; there is nobody to promote them.
            role=UserRole.OWNER,
        )
        users.touch_last_login(user)
        db.commit()
    except IntegrityError:
        # Two sign-ups for the same address raced past the check above; the unique index
        # on users.email is the real arbiter. Rolling back discards the orphan
        # organization along with the losing insert, because neither was committed.
        db.rollback()
        logger.info("registration_email_conflict")
        raise ConflictError("An account with this email address already exists.") from None

    logger.info(
        "user_registered",
        user_id=str(user.id),
        organization_id=str(organization.id),
    )
    return _issue_token(user)


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    summary="Exchange email and password for an access token",
    dependencies=[Depends(rate_limit(LOGIN_RATE_LIMIT, 60, scope="auth:login"))],
    responses={
        401: {"description": "Unknown email or wrong password — indistinguishable."},
        403: {"description": "The account exists but has been deactivated."},
        429: {"description": "Too many sign-in attempts from this client."},
    },
)
def login(
    payload: Annotated[LoginRequest, Body(description="Email and password.")],
    db: SessionDep,
) -> TokenResponse:
    """Authenticate with email and password and return a bearer token.

    Requires: no authentication.

    The body is **JSON**, not the form encoding of the OAuth2 password flow
    (build-contract section 5).

    **Constant-time by construction.** When no account matches the email, this still
    runs a full bcrypt verification against :data:`_DUMMY_PASSWORD_HASH` before failing.
    bcrypt at cost 12 dominates the request — roughly 300ms against a sub-millisecond
    indexed lookup — so skipping it on the unknown-email branch would make "no such
    user" visibly faster than "wrong password", and response latency alone would answer
    *"is this address registered here?"* for any address an attacker chose to submit.
    That is account enumeration, and it is the reconnaissance step in front of every
    credential-stuffing run. The same reasoning covers an account with no
    ``hashed_password`` (a GitHub-provisioned identity): it takes the dummy branch
    rather than short-circuiting.

    Both failures return the *same* status, code and message. Do not "improve" this by
    distinguishing them.

    Args:
        payload: Email and password.
        db: Request-scoped session.

    Returns:
        A bearer token and the authenticated user.

    Raises:
        AuthError: 401 ``invalid_credentials`` — unknown email *or* wrong password.
        PermissionDeniedError: 403 ``user_inactive`` — correct credentials, but the
            account is deactivated. Distinguishing this is safe: it is only reachable by
            someone who already proved they hold the password.
    """
    users = UserRepo(db)
    user = users.get_by_email(str(payload.email).strip())

    # Always hash. See the docstring: the comparison against the dummy hash exists purely
    # to make the two branches cost the same, and its result is never used.
    stored_hash = user.hashed_password if user is not None else None
    password_ok = verify_password(payload.password, stored_hash or _DUMMY_PASSWORD_HASH)

    if user is None or not stored_hash or not password_ok:
        # One message, one code, one status for every failure mode above.
        logger.info("login_failed", user_id=str(user.id) if user is not None else None)
        raise AuthError("Incorrect email or password.", code="invalid_credentials")

    if not user.is_active:
        logger.warning("login_rejected_inactive", user_id=str(user.id))
        raise PermissionDeniedError(
            "This account has been deactivated.",
            code="user_inactive",
            details={"user_id": str(user.id)},
        )

    users.touch_last_login(user)
    db.commit()

    logger.info("login_succeeded", user_id=str(user.id), organization_id=str(user.organization_id))
    return _issue_token(user)


@router.post(
    "/auth/logout",
    response_model=Message,
    summary="End the current session",
    responses={401: {"description": "Missing, expired or invalid bearer token."}},
)
async def logout(user: CurrentUser) -> Message:
    """Acknowledge that the client is discarding its access token.

    Requires: any authenticated, active user.

    Access tokens are stateless HS256 JWTs with no server-side session record, so there
    is nothing to invalidate: the token stops working when it expires
    (``ACCESS_TOKEN_EXPIRE_MINUTES``, 24h by default) and the client is expected to
    delete it now. The endpoint exists so the frontend has one place to call — and so
    the logout event lands in the audit log.

    Revoking a token before its expiry would need a denylist in Redis checked on every
    request; that is a deliberate non-goal at this token lifetime, and short-lived
    tokens plus the live ``is_active`` check in ``app.api.deps.get_current_active_user``
    cover the case that actually matters (a disabled account must stop working
    immediately, and it does).

    Declared ``async def``: it holds no session and does no I/O of its own.

    Args:
        user: The authenticated caller.

    Returns:
        ``{"status": "ok"}``.
    """
    logger.info("logout", user_id=str(user.id))
    return Message(status="ok", message="Signed out. Discard the access token.")


@router.get(
    "/auth/me",
    response_model=UserRead,
    summary="Return the authenticated user",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        403: {"description": "The account has been deactivated."},
    },
)
def me(user: CurrentUser) -> UserRead:
    """Return the profile of the caller behind the bearer token.

    Requires: any authenticated, active user.

    The user row is loaded fresh by ``app.api.deps.get_current_user`` on every request
    rather than being read out of the token's claims, so role changes, renames and
    deactivations show up here immediately. ``hashed_password`` is not part of
    :class:`~app.schemas.user.UserRead` and therefore cannot leak through it.

    Declared ``def``: the caller arrives through session-backed dependencies, so this
    runs in the threadpool alongside them rather than hopping onto the event loop.

    Args:
        user: The authenticated caller.

    Returns:
        The caller's profile.
    """
    return UserRead.model_validate(user)
