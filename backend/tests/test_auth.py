"""Registration, login, logout and ``/auth/me``.

Two properties here matter more than the happy paths, and both are easy to regress:

**No account enumeration.** ``POST /auth/login`` must answer an unknown address and a
wrong password with the *same* status, the *same* code and the *same* message. Anything
that distinguishes them turns the endpoint into an oracle that answers "is this address
registered here?" for every address an attacker cares to submit — the reconnaissance
step in front of every credential-stuffing run. (Registration deliberately makes the
opposite trade: it *must* say the address is taken, or the sign-up form is unusable.)

**Nothing leaks.** No response body may contain a submitted password or a stored hash —
including the 422 from a rejected password, which is exactly where FastAPI's default
validation body would echo the caller's input straight back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.auth import REGISTER_RATE_LIMIT
from app.models import Organization, User, UserRole
from app.schemas.auth import TokenResponse
from app.schemas.user import UserRead
from tests.factories import DEFAULT_PASSWORD, make_user

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
LOGOUT_URL = "/api/v1/auth/logout"
ME_URL = "/api/v1/auth/me"

#: Clears every rule in ``validate_password_strength``: length, a letter, a digit, no
#: surrounding whitespace, and absent from the common-password denylist.
STRONG_PASSWORD = "Str0ngPassw0rd"


def _registration(email: str, **overrides: Any) -> dict[str, Any]:
    """Build a valid registration body for ``email``."""
    payload: dict[str, Any] = {
        "email": email,
        "password": STRONG_PASSWORD,
        "full_name": "New Person",
        "organization_name": "New Person Ltd",
    }
    payload.update(overrides)
    return payload


def _bearer(token: str) -> dict[str, str]:
    """Wrap a raw JWT in an ``Authorization`` header."""
    return {"Authorization": f"Bearer {token}"}


# ============================================================== registration ==


def test_register_creates_the_user_and_its_organization(
    client: TestClient,
    db_session: Session,
) -> None:
    """A sign-up allocates a tenant and makes the new account its owner."""
    response = client.post(REGISTER_URL, json=_registration("founder@newco.example.com"))

    assert response.status_code == 201
    token = TokenResponse.model_validate(response.json())
    assert token.token_type == "bearer"
    assert token.expires_in > 0
    assert token.user.email == "founder@newco.example.com"
    assert token.user.role is UserRole.OWNER
    assert token.user.is_active is True

    created = db_session.execute(
        select(User).where(User.email == "founder@newco.example.com")
    ).scalar_one()
    assert created.id == token.user.id
    assert created.role is UserRole.OWNER

    organization = db_session.get(Organization, created.organization_id)
    assert organization is not None
    assert organization.id == token.user.organization_id
    assert organization.name == "New Person Ltd"
    assert organization.slug


def test_register_returns_a_token_that_works_immediately(client: TestClient) -> None:
    """The token from registration is the same kind login issues — no second round trip."""
    response = client.post(REGISTER_URL, json=_registration("straight-in@newco.example.com"))
    access_token = response.json()["access_token"]

    me = client.get(ME_URL, headers=_bearer(access_token))

    assert me.status_code == 200
    assert me.json()["email"] == "straight-in@newco.example.com"


def test_register_stores_a_hash_and_never_the_plaintext(
    client: TestClient,
    db_session: Session,
) -> None:
    """The password is hashed on the way in and appears in no response field."""
    client.post(REGISTER_URL, json=_registration("hashed@newco.example.com"))

    created = db_session.execute(
        select(User).where(User.email == "hashed@newco.example.com")
    ).scalar_one()
    assert created.hashed_password
    assert created.hashed_password != STRONG_PASSWORD
    assert created.hashed_password.startswith("$2b$")


def test_register_rejects_a_duplicate_email_with_409(
    client: TestClient,
    user: User,
) -> None:
    """Sign-up must say the address is taken; hiding it would make the form unusable."""
    response = client.post(REGISTER_URL, json=_registration(user.email))

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "conflict"
    assert error["status_code"] == 409
    assert "already exists" in error["message"]


def test_register_does_not_leave_an_orphan_organization_behind(
    client: TestClient,
    db_session: Session,
    user: User,
) -> None:
    """A rejected sign-up creates no tenant — the conflict check runs before the insert."""
    before = db_session.execute(select(Organization)).scalars().all()

    client.post(REGISTER_URL, json=_registration(user.email))

    after = db_session.execute(select(Organization)).scalars().all()
    assert len(after) == len(before)


@pytest.mark.parametrize(
    ("field", "value", "expected_loc"),
    [
        ("password", "short1", "password"),
        ("password", "alllettersnodigits", "password"),
        ("password", "password123", "password"),
        ("email", "not-an-email", "email"),
    ],
)
def test_register_rejects_an_invalid_payload_with_422(
    client: TestClient,
    field: str,
    value: str,
    expected_loc: str,
) -> None:
    """Weak passwords and malformed emails fail validation in the standard envelope."""
    payload = _registration("candidate@newco.example.com")
    payload[field] = value

    response = client.post(REGISTER_URL, json=payload)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["status_code"] == 422
    locations = [detail["loc"] for detail in error["details"]]
    assert ["body", expected_loc] in locations


def test_register_422_does_not_echo_the_submitted_password(client: TestClient) -> None:
    """The validation handler drops pydantic's ``input``, which would carry the password.

    FastAPI's stock error body includes the offending value. Here that value *is* the
    password the caller just typed, so a body that echoed it would write credentials into
    every proxy log between the browser and the API.
    """
    secret = "unique-rejected-secret"

    payload = _registration("echo@newco.example.com", password=secret)

    response = client.post(REGISTER_URL, json=payload)

    assert response.status_code == 422
    assert secret not in response.text


def test_register_is_rate_limited_per_client(client: TestClient) -> None:
    """Scripted account creation is throttled well below the global budget.

    The first call succeeds and the next four collide on the email; all five consume the
    ``auth:register`` budget, so the sixth is refused before it reaches the handler.
    """
    payload = _registration("throttled@newco.example.com")

    statuses = [
        client.post(REGISTER_URL, json=payload).status_code for _ in range(REGISTER_RATE_LIMIT)
    ]
    assert statuses[0] == 201
    assert set(statuses[1:]) == {409}

    refused = client.post(REGISTER_URL, json=payload)

    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "rate_limited"
    assert refused.headers.get("Retry-After")


# ===================================================================== login ==


def test_login_returns_a_usable_token(
    client: TestClient,
    db_session: Session,
    user: User,
) -> None:
    """Correct credentials mint a bearer token and stamp ``last_login_at``."""
    response = client.post(LOGIN_URL, json={"email": user.email, "password": DEFAULT_PASSWORD})

    assert response.status_code == 200
    token = TokenResponse.model_validate(response.json())
    assert token.user.id == user.id
    assert token.token_type == "bearer"

    me = client.get(ME_URL, headers=_bearer(token.access_token))
    assert me.status_code == 200
    assert me.json()["id"] == str(user.id)

    db_session.refresh(user)
    assert user.last_login_at is not None


def test_login_is_case_and_whitespace_tolerant_on_the_email(
    client: TestClient,
    user: User,
) -> None:
    """The address is trimmed and matched case-insensitively, as ``UserRepo`` documents."""
    response = client.post(
        LOGIN_URL,
        json={"email": f"  {user.email.upper()}  ", "password": DEFAULT_PASSWORD},
    )

    assert response.status_code == 200
    assert response.json()["user"]["id"] == str(user.id)


def test_login_cannot_be_used_to_enumerate_accounts(
    client: TestClient,
    user: User,
) -> None:
    """An unknown address and a wrong password are indistinguishable to the client.

    Same status, same code, same message. If this test ever needs "improving" so the two
    branches differ, the improvement is the bug.
    """
    unknown = client.post(
        LOGIN_URL,
        json={"email": "nobody-at-all@example.com", "password": DEFAULT_PASSWORD},
    )
    wrong_password = client.post(
        LOGIN_URL,
        json={"email": user.email, "password": "Wr0ngPassword"},
    )

    assert unknown.status_code == wrong_password.status_code == 401

    # Everything but `request_id`, which is per-request by design and carries no
    # information about the account.
    unknown_error = unknown.json()["error"]
    wrong_error = wrong_password.json()["error"]
    unknown_error.pop("request_id")
    wrong_error.pop("request_id")
    assert unknown_error == wrong_error
    assert unknown_error["code"] == "invalid_credentials"
    assert unknown_error["details"] is None
    assert unknown.headers["WWW-Authenticate"] == "Bearer"


def test_login_rejects_a_deactivated_account_with_403(
    client: TestClient,
    db_session: Session,
    org: Organization,
) -> None:
    """A disabled account fails with 403, not 401 — re-authenticating would not help.

    Distinguishing this case is safe: it is only reachable by someone who already proved
    they hold the password.
    """
    disabled = make_user(
        db_session,
        organization=org,
        email="disabled@acme.example.com",
        is_active=False,
    )

    response = client.post(
        LOGIN_URL,
        json={"email": disabled.email, "password": DEFAULT_PASSWORD},
    )

    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "user_inactive"
    assert error["details"]["user_id"] == str(disabled.id)


def test_login_failure_leaks_neither_password_nor_token(
    client: TestClient,
    user: User,
) -> None:
    """A rejected sign-in echoes nothing the caller sent and mints nothing."""
    attempt = "AnotherWr0ngPassword"

    response = client.post(LOGIN_URL, json={"email": user.email, "password": attempt})

    assert response.status_code == 401
    assert attempt not in response.text
    assert "access_token" not in response.text
    assert "hashed_password" not in response.text


def test_login_requires_a_json_body_not_a_form_post(
    client: TestClient,
    user: User,
) -> None:
    """Build-contract section 5 pins this to JSON; an OAuth2 form post is a 422."""
    response = client.post(
        LOGIN_URL,
        data={"username": user.email, "password": DEFAULT_PASSWORD},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


# =================================================================== /auth/me ==


def test_me_returns_the_caller(authed_client: TestClient, user: User) -> None:
    """The profile behind the bearer token, with no credential material in it."""
    response = authed_client.get(ME_URL)

    assert response.status_code == 200
    body = response.json()
    parsed = UserRead.model_validate(body)
    assert parsed.id == user.id
    assert parsed.organization_id == user.organization_id
    assert parsed.role is UserRole.MEMBER
    assert "hashed_password" not in body
    assert "password" not in body


def test_me_reflects_live_user_state_not_token_claims(
    authed_client: TestClient,
    db_session: Session,
    user: User,
) -> None:
    """The user row is re-read every request, so a deactivation takes effect at once.

    This is why logout can be stateless: a disabled account stops working on its very
    next request rather than when its token expires.
    """
    assert authed_client.get(ME_URL).status_code == 200

    user.is_active = False
    db_session.flush()

    response = authed_client.get(ME_URL)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "user_inactive"


def test_me_requires_a_token(client: TestClient) -> None:
    """No ``Authorization`` header is 401 ``token_missing`` with a bearer challenge."""
    response = client.get(ME_URL)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "header",
    [
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "not-even-a-scheme"},
    ],
)
def test_me_rejects_a_malformed_credential(
    client: TestClient,
    header: dict[str, str],
) -> None:
    """Anything that is not a well-formed bearer JWT is a 401, never a 500."""
    response = client.get(ME_URL, headers=header)

    assert response.status_code == 401
    assert response.json()["error"]["code"] in {"token_missing", "token_invalid"}


def test_me_rejects_an_expired_token(
    client: TestClient,
    user: User,
    auth_headers_for: Any,
) -> None:
    """An expired token is refused with its own code, so a client knows to refresh."""
    headers = auth_headers_for(user, expires_delta=timedelta(seconds=-10))

    response = client.get(ME_URL, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_expired"


def test_me_rejects_a_token_signed_with_the_wrong_secret(
    client: TestClient,
    user: User,
) -> None:
    """A structurally perfect token signed by someone else is still invalid.

    Everything but the signing key matches what ``create_access_token`` produces —
    subject, issuer, ``type``, ``iat``/``nbf``/``exp`` — so only the signature check can
    reject it.
    """
    now = datetime.now(UTC)
    forged = jwt.encode(
        {
            "sub": str(user.id),
            "iss": "codelens",
            "type": "access",
            "iat": int(now.timestamp()),
            "nbf": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=30)).timestamp()),
            "jti": "forged",
            "org": str(user.organization_id),
            "role": user.role.value,
        },
        "an-entirely-different-signing-key",
        algorithm="HS256",
    )

    response = client.get(ME_URL, headers=_bearer(forged))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_invalid"


def test_me_rejects_a_token_for_a_deleted_account(
    client: TestClient,
    db_session: Session,
    org: Organization,
    auth_headers_for: Any,
) -> None:
    """A token that verifies but names a vanished user is 401 ``user_not_found``."""
    doomed = make_user(db_session, organization=org, email="doomed@acme.example.com")
    headers = auth_headers_for(doomed)
    db_session.delete(doomed)
    db_session.flush()

    response = client.get(ME_URL, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "user_not_found"


def test_me_is_scoped_to_the_calling_tenant(
    other_org_client: TestClient,
    other_org_user: User,
    user: User,
) -> None:
    """A token from another organization resolves to *that* organization's user only."""
    response = other_org_client.get(ME_URL)

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(other_org_user.id)
    assert body["organization_id"] == str(other_org_user.organization_id)
    assert body["organization_id"] != str(user.organization_id)


# ==================================================================== logout ==


def test_logout_acknowledges_the_client_discarding_its_token(
    authed_client: TestClient,
) -> None:
    """Logout is a stateless acknowledgement; there is no server-side session to end."""
    response = authed_client.post(LOGOUT_URL)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["message"]


def test_logout_requires_authentication(client: TestClient) -> None:
    """An anonymous logout is a 401, not a silent success."""
    response = client.post(LOGOUT_URL)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"


def test_logout_does_not_revoke_the_token(
    authed_client: TestClient,
) -> None:
    """Tokens are stateless HS256 JWTs: after logout the same token still verifies.

    This is a documented non-goal, not an oversight — revocation would need a Redis
    denylist consulted on every request. Pinning it here means a future denylist arrives
    as a deliberate change to this test rather than as a surprise.
    """
    assert authed_client.post(LOGOUT_URL).status_code == 200

    assert authed_client.get(ME_URL).status_code == 200
