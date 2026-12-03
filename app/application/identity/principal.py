"""Framework-neutral authenticated identity values."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class UserRole(StrEnum):
    """Roles observed in the legacy user table and approved API contract."""

    ADMIN = "admin"
    STAFF = "staff"


class AuthenticationMethod(StrEnum):
    """Transport used to present a signed access token."""

    COOKIE = "cookie"
    BEARER = "bearer"


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Current enabled user identity plus private cookie-CSRF binding data."""

    user_id: int
    username: str
    role: UserRole
    authentication_method: AuthenticationMethod
    csrf_claim: str = field(repr=False)
