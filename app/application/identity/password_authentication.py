"""Framework-independent password verification and legacy credential upgrade."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from enum import StrEnum
from typing import Callable, Protocol

from app.application.unit_of_work import UnitOfWork


class InvalidStoredPasswordHash(Exception):
    """A stored Argon2 value is malformed and needs a password reset."""


class PasswordHasher(Protocol):
    """Hash and verify passwords without exposing implementation details."""

    def hash(self, password: str) -> str: ...
    def verify(self, password: str, encoded_hash: str) -> bool: ...
    def needs_rehash(self, encoded_hash: str) -> bool: ...


class AuthenticationStatus(StrEnum):
    """Internal result for password authentication; never a route response."""

    AUTHENTICATED = "authenticated"
    INVALID_CREDENTIALS = "invalid_credentials"
    PASSWORD_RESET_REQUIRED = "password_reset_required"


@dataclass(frozen=True)
class PasswordAuthenticationResult:
    """Safe result that contains only an internal user ID and status."""

    status: AuthenticationStatus
    user_id: int | None = None


class AuthenticatePassword:
    """Verify an account password and opportunistically upgrade legacy values.

    A successful legacy plaintext check is upgraded with a compare-and-swap
    update so concurrent password changes cannot be overwritten. Passwords in
    recognized non-Argon2 formats require an administrator-managed reset.
    """

    def __init__(
        self,
        unit_of_work_factory: Callable[[], UnitOfWork],
        password_hasher: PasswordHasher,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._password_hasher = password_hasher

    def execute(self, username: str, password: str) -> PasswordAuthenticationResult:
        """Authenticate, upgrading a matching legacy password in the same UoW."""
        if not username or not password:
            return _result(AuthenticationStatus.INVALID_CREDENTIALS)

        with self._unit_of_work_factory() as uow:
            credential = uow.users.get_password_credential(username)
            if credential is None or not credential.enabled:
                return _result(AuthenticationStatus.INVALID_CREDENTIALS)

            value = credential.credential_value
            if value.startswith("$argon2id$"):
                return self._authenticate_argon2(uow, credential.user_id, value, password)
            if _requires_reset(value):
                return _result(AuthenticationStatus.PASSWORD_RESET_REQUIRED)

            if not hmac.compare_digest(value.encode("utf-8"), password.encode("utf-8")):
                return _result(AuthenticationStatus.INVALID_CREDENTIALS)

            upgraded_hash = self._password_hasher.hash(password)
            if uow.users.update_password_hash_if_unchanged(
                credential.user_id,
                expected_credential=value,
                password_hash=upgraded_hash,
            ):
                uow.commit()
                return _result(AuthenticationStatus.AUTHENTICATED, credential.user_id)

            # A reset or another login won the race. Only accept the latest value
            # if it independently verifies against the presented password.
            latest = uow.users.get_password_credential(username)
            if latest is None or not latest.enabled:
                return _result(AuthenticationStatus.INVALID_CREDENTIALS)
            if latest.credential_value.startswith("$argon2id$"):
                return self._verify_current_argon2(latest.user_id, latest.credential_value, password)
            return _result(AuthenticationStatus.INVALID_CREDENTIALS)

    def _authenticate_argon2(
        self,
        uow: UnitOfWork,
        user_id: int,
        encoded_hash: str,
        password: str,
    ) -> PasswordAuthenticationResult:
        try:
            verified = self._password_hasher.verify(password, encoded_hash)
        except InvalidStoredPasswordHash:
            return _result(AuthenticationStatus.PASSWORD_RESET_REQUIRED)
        if not verified:
            return _result(AuthenticationStatus.INVALID_CREDENTIALS)

        try:
            should_upgrade = self._password_hasher.needs_rehash(encoded_hash)
        except InvalidStoredPasswordHash:
            return _result(AuthenticationStatus.PASSWORD_RESET_REQUIRED)
        if not should_upgrade:
            return _result(AuthenticationStatus.AUTHENTICATED, user_id)

        replacement = self._password_hasher.hash(password)
        if uow.users.update_password_hash_if_unchanged(
            user_id,
            expected_credential=encoded_hash,
            password_hash=replacement,
        ):
            uow.commit()
            return _result(AuthenticationStatus.AUTHENTICATED, user_id)

        latest = uow.users.get_password_credential_by_id(user_id)
        if latest is None or not latest.enabled:
            return _result(AuthenticationStatus.INVALID_CREDENTIALS)
        return self._verify_current_argon2(latest.user_id, latest.credential_value, password)

    def _verify_current_argon2(
        self,
        user_id: int,
        encoded_hash: str,
        password: str,
    ) -> PasswordAuthenticationResult:
        if not encoded_hash.startswith("$argon2id$"):
            return _result(AuthenticationStatus.PASSWORD_RESET_REQUIRED)
        try:
            verified = self._password_hasher.verify(password, encoded_hash)
        except InvalidStoredPasswordHash:
            return _result(AuthenticationStatus.PASSWORD_RESET_REQUIRED)
        return (
            _result(AuthenticationStatus.AUTHENTICATED, user_id)
            if verified
            else _result(AuthenticationStatus.INVALID_CREDENTIALS)
        )


def _requires_reset(credential_value: str) -> bool:
    """Recognize empty or known encoded credentials that cannot be auto-checked."""
    if not credential_value:
        return True
    return credential_value.startswith(
        (
            "$argon2",
            "$1$",
            "$2a$",
            "$2b$",
            "$2y$",
            "$5$",
            "$6$",
            "$y$",
            "$apr1$",
            "pbkdf2:",
            "pbkdf2_",
            "pbkdf2$",
            "scrypt:",
            "scrypt$",
            "bcrypt:",
            "bcrypt$",
            "{",
        )
    )


def _result(
    status: AuthenticationStatus,
    user_id: int | None = None,
) -> PasswordAuthenticationResult:
    return PasswordAuthenticationResult(status=status, user_id=user_id)
