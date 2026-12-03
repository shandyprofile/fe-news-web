"""Authenticate a user and return only the account data needed for access tokens."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from app.application.identity.password_authentication import (
    AuthenticatePassword,
    AuthenticationStatus,
)
from app.application.unit_of_work import UnitOfWork


@dataclass(frozen=True)
class AccountAuthenticationResult:
    """Safe authentication result without password or credential values."""

    status: AuthenticationStatus
    user_id: int | None = None
    username: str | None = None
    role: str | None = None


class AuthenticateAccount:
    """Authenticate credentials and resolve current account identity and role."""

    def __init__(
        self,
        password_authenticator: AuthenticatePassword,
        unit_of_work_factory: Callable[[], UnitOfWork],
    ) -> None:
        self._password_authenticator = password_authenticator
        self._unit_of_work_factory = unit_of_work_factory

    def execute(self, username: str, password: str) -> AccountAuthenticationResult:
        """Verify and upgrade credentials, then read the current enabled account."""
        authentication = self._password_authenticator.execute(username, password)
        if authentication.status is not AuthenticationStatus.AUTHENTICATED:
            return AccountAuthenticationResult(status=authentication.status)

        if authentication.user_id is None:
            return AccountAuthenticationResult(
                status=AuthenticationStatus.INVALID_CREDENTIALS
            )

        with self._unit_of_work_factory() as uow:
            user = uow.users.get_by_id(authentication.user_id)
            if (
                user is None
                or not user.enabled
                or user.role not in {"admin", "staff"}
            ):
                return AccountAuthenticationResult(
                    status=AuthenticationStatus.INVALID_CREDENTIALS
                )
            return AccountAuthenticationResult(
                status=AuthenticationStatus.AUTHENTICATED,
                user_id=user.id,
                username=user.username,
                role=user.role,
            )
