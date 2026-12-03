from __future__ import annotations

from dataclasses import dataclass

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.application.identity.authenticate_account import AuthenticateAccount
from app.application.identity.password_authentication import AuthenticatePassword
from app.application.identity.principal import AuthenticatedPrincipal
from app.application.ports.repositories import PasswordCredential
from app.business.identity.entities import User
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher
from app.infrastructure.security.jwt_access_tokens import (
    AccessTokenConfiguration,
    InvalidAccessToken,
    JwtAccessTokenService,
)
from app.presentation.api.auth_dependencies import (
    require_admin,
    require_cookie_csrf,
    require_staff_or_admin,
)
from app.presentation.api.routes.auth import router as auth_router
from app.presentation.api.routes.auth import LoginRequest


@dataclass
class _MemoryUserRepository:
    credential_value: str
    role: str = "staff"
    enabled: bool = True
    user_id: int = 12
    username: str = "editor"

    def get_password_credential(self, username: str) -> PasswordCredential | None:
        if username != self.username:
            return None
        return PasswordCredential(
            user_id=self.user_id,
            credential_value=self.credential_value,
            enabled=self.enabled,
        )

    def get_password_credential_by_id(self, user_id: int) -> PasswordCredential | None:
        if user_id != self.user_id:
            return None
        return PasswordCredential(
            user_id=self.user_id,
            credential_value=self.credential_value,
            enabled=self.enabled,
        )

    def update_password_hash_if_unchanged(
        self,
        user_id: int,
        expected_credential: str,
        password_hash: str,
    ) -> bool:
        if user_id != self.user_id or expected_credential != self.credential_value:
            return False
        self.credential_value = password_hash
        return True

    def get_by_id(self, user_id: int) -> User | None:
        if user_id != self.user_id:
            return None
        return User(
            id=self.user_id,
            username=self.username,
            full_name=None,
            email=None,
            role=self.role,
            enabled=self.enabled,
            created_at=None,
        )


class _MemoryUnitOfWork:
    def __init__(self, users: _MemoryUserRepository) -> None:
        self.users = users

    def __enter__(self) -> _MemoryUnitOfWork:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def commit(self) -> None:
        return None


def _build_client(
    password_hasher: Argon2idPasswordHasher,
    *,
    stored_password: str = "legacy-password",
    role: str = "staff",
    enabled: bool = True,
) -> tuple[TestClient, _MemoryUserRepository, JwtAccessTokenService]:
    users = _MemoryUserRepository(
        credential_value=stored_password,
        role=role,
        enabled=enabled,
    )

    def make_uow() -> _MemoryUnitOfWork:
        return _MemoryUnitOfWork(users)

    authenticator = AuthenticatePassword(make_uow, password_hasher)
    account_authenticator = AuthenticateAccount(authenticator, make_uow)
    token_service = JwtAccessTokenService(
        AccessTokenConfiguration(
            signing_secret="test-signing-key-with-at-least-thirty-two-bytes",
            issuer="news-test",
            audience="news-test-client",
            lifetime_seconds=300,
            secure_cookies=True,
        )
    )

    app = FastAPI()
    app.state.authenticate_account = account_authenticator
    app.state.auth_unit_of_work_factory = make_uow
    app.state.access_token_service = token_service
    app.include_router(auth_router, prefix="/api/v1")

    @app.post("/test/cookie-write")
    def cookie_write(
        _principal: AuthenticatedPrincipal = Depends(require_cookie_csrf),
    ) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/test/admin")
    def admin_only(
        _principal: AuthenticatedPrincipal = Depends(require_admin),
    ) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/test/staff-or-admin")
    def staff_or_admin(
        _principal: AuthenticatedPrincipal = Depends(require_staff_or_admin),
    ) -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app, base_url="https://testserver"), users, token_service


def test_login_upgrades_legacy_password_and_sets_secure_cookie_pair(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, users, token_service = _build_client(password_hasher)

    response = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["user"] == {"id": 12, "username": "editor", "role": "staff"}
    assert body["expires_in"] == 300
    assert users.credential_value.startswith("$argon2id$")
    assert password_hasher.verify("legacy-password", users.credential_value)

    access_cookie = response.cookies[token_service.configuration.access_cookie_name]
    csrf_cookie = response.cookies[token_service.configuration.csrf_cookie_name]
    assert access_cookie == body["access_token"]
    assert csrf_cookie == body["csrf_token"]
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "Secure" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]


def test_invalid_and_reset_required_credentials_have_same_safe_response(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, _, _ = _build_client(password_hasher, stored_password="$2b$unsupported")

    reset_required = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "candidate"},
    )
    invalid_password = client.post(
        "/api/v1/auth/login",
        json={"username": "missing", "password": "candidate"},
    )

    assert reset_required.status_code == invalid_password.status_code == 401
    assert reset_required.json() == invalid_password.json()
    assert reset_required.json()["error"]["code"] == "invalid_credentials"
    assert "candidate" not in reset_required.text
    assert "$2b$unsupported" not in reset_required.text
    assert "set-cookie" not in reset_required.headers


def test_bearer_token_works_and_user_role_is_reloaded_from_persistence(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, users, _ = _build_client(password_hasher, role="admin")
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )
    token = login.json()["access_token"]

    response = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    admin_response = client.get(
        "/test/admin",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.json()["user"]["role"] == "admin"
    assert admin_response.status_code == 200

    users.role = "staff"
    changed_role_response = client.get(
        "/test/admin",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert changed_role_response.status_code == 403


def test_staff_role_allows_staff_or_admin_but_not_admin_only(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, _, _ = _build_client(password_hasher, role="staff")
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )
    token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    assert client.get("/test/staff-or-admin", headers=headers).status_code == 200
    assert client.get("/test/admin", headers=headers).status_code == 403


def test_cookie_authenticated_write_requires_csrf_cookie_header_and_token_match(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, _, token_service = _build_client(password_hasher)
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )
    csrf_cookie = login.cookies[token_service.configuration.csrf_cookie_name]

    missing_header = client.post("/test/cookie-write")
    mismatch = client.post(
        "/test/cookie-write",
        headers={"X-CSRF-Token": "incorrect-value"},
    )
    valid = client.post(
        "/test/cookie-write",
        headers={"X-CSRF-Token": csrf_cookie},
    )

    assert missing_header.status_code == 403
    assert mismatch.status_code == 403
    assert valid.status_code == 200


def test_bearer_write_does_not_require_csrf_header(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, _, _ = _build_client(password_hasher)
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )
    token = login.json()["access_token"]

    response = client.post(
        "/test/cookie-write",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200


def test_cookie_logout_requires_csrf_then_clears_both_cookies(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, _, token_service = _build_client(password_hasher)
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )

    denied = client.post("/api/v1/auth/logout")
    accepted = client.post(
        "/api/v1/auth/logout",
        headers={
            "X-CSRF-Token": login.cookies[token_service.configuration.csrf_cookie_name]
        },
    )

    assert denied.status_code == 403
    assert accepted.status_code == 204
    assert token_service.configuration.access_cookie_name in accepted.headers["set-cookie"]
    assert token_service.configuration.csrf_cookie_name in accepted.headers["set-cookie"]


def test_disabled_accounts_cannot_use_an_issued_token(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, users, _ = _build_client(password_hasher)
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )
    users.enabled = False

    response = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )

    assert response.status_code == 401


def test_token_service_rejects_short_secrets_and_tampered_tokens() -> None:
    with pytest.raises(ValueError, match="at least 32 bytes"):
        AccessTokenConfiguration(
            signing_secret="too-short",
            issuer="test",
            audience="test",
        )

    token_service = JwtAccessTokenService(
        AccessTokenConfiguration(
            signing_secret="test-signing-key-with-at-least-thirty-two-bytes",
            issuer="news-test",
            audience="news-test-client",
        )
    )
    assert token_service.configuration.lifetime_seconds == 28_800
    token = token_service.issue(user_id=12, role="staff").access_token
    with pytest.raises(InvalidAccessToken):
        token_service.decode(token + "tampered")


def test_authentication_request_and_response_do_not_expose_passwords(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    client, _, _ = _build_client(password_hasher)
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "editor", "password": "legacy-password"},
    )

    assert response.status_code == 200
    assert "sensitive-password" not in response.text
    assert "sensitive-password" not in repr(
        LoginRequest(username="editor", password="sensitive-password")
    )
