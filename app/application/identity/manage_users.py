"""User administration use cases with hashed credentials and legacy role rules."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import re

from app.application.identity.password_authentication import PasswordHasher
from app.application.ports.repositories import NewUserInput, UpdateUserInput
from app.application.unit_of_work import UnitOfWork
from app.business.identity.entities import User

ALLOWED_ROLES = frozenset({"admin", "staff"})


class UserAlreadyExists(Exception):
    """Raised when a username or email already belongs to another account."""


class InvalidUserRole(ValueError):
    """Raised when user administration requests an unsupported role."""


class WeakPassword(ValueError):
    """Raised when a new or replacement password fails legacy strength rules."""


class CannotManageOwnAccount(Exception):
    """Raised when an administrator attempts to delete or disable themselves."""


@dataclass(frozen=True)
class CreateUserCommand:
    """Input for user creation; password is hidden from representations."""

    username: str
    password: str = field(repr=False)
    full_name: str | None = None
    email: str | None = None
    role: str = "staff"
    enabled: bool = False


@dataclass(frozen=True)
class UpdateUserCommand:
    """Partial account update input; empty password means no password change."""

    username: str | None = None
    password: str | None = field(default=None, repr=False)
    full_name: str | None = None
    email: str | None = None
    role: str | None = None
    enabled: bool | None = None
    clear_full_name: bool = False
    clear_email: bool = False


class ManageUsers:
    """Coordinate user repository operations and password hashing."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], UnitOfWork],
        password_hasher: PasswordHasher,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._password_hasher = password_hasher

    def list_users(self) -> list[User]:
        """Return users for the admin user-management screen."""
        with self._unit_of_work_factory() as uow:
            return uow.users.list_all()

    def get_user(self, user_id: int) -> User | None:
        """Return one user by ID, if present."""
        with self._unit_of_work_factory() as uow:
            return uow.users.get_by_id(user_id)

    def create_user(self, command: CreateUserCommand) -> User:
        """Validate, hash, and persist a new admin or staff account."""
        role = command.role or "staff"
        _validate_role(role)
        _validate_password(command.password)

        with self._unit_of_work_factory() as uow:
            _ensure_unique_identity(
                uow,
                username=command.username,
                email=command.email,
            )
            user = uow.users.create(
                NewUserInput(
                    username=command.username,
                    password_hash=self._password_hasher.hash(command.password),
                    full_name=command.full_name,
                    email=command.email,
                    role=role,
                    enabled=command.enabled,
                )
            )
            uow.commit()
            return user

    def update_user(
        self,
        user_id: int,
        command: UpdateUserCommand,
    ) -> User | None:
        """Update user fields, hashing a replacement password when supplied."""
        role = command.role
        if command.role is not None:
            role = command.role or "staff"
            _validate_role(role)
        password_hash: str | None = None
        if command.password not in (None, ""):
            _validate_password(command.password)
            password_hash = self._password_hasher.hash(command.password)

        with self._unit_of_work_factory() as uow:
            existing = uow.users.get_by_id(user_id)
            if existing is None:
                return None

            username = command.username
            email = command.email
            _ensure_unique_identity(
                uow,
                username=username if username != existing.username else None,
                email=email if email != existing.email else None,
                except_user_id=user_id,
            )
            user = uow.users.update(
                user_id,
                UpdateUserInput(
                    username=command.username,
                    password_hash=password_hash,
                    full_name=command.full_name,
                    email=command.email,
                    role=role,
                    enabled=command.enabled,
                    clear_full_name=command.clear_full_name,
                    clear_email=command.clear_email,
                ),
            )
            if user is not None:
                uow.commit()
            return user

    def delete_user(self, user_id: int, *, acting_user_id: int) -> bool:
        """Delete a user while retaining the legacy self-delete restriction."""
        _prevent_self_management(user_id, acting_user_id)
        with self._unit_of_work_factory() as uow:
            deleted = uow.users.delete(user_id)
            if deleted:
                uow.commit()
            return deleted

    def toggle_user_enabled(
        self,
        user_id: int,
        *,
        acting_user_id: int,
    ) -> User | None:
        """Toggle enabled state, preventing an admin from disabling themselves."""
        _prevent_self_management(user_id, acting_user_id)
        with self._unit_of_work_factory() as uow:
            existing = uow.users.get_by_id(user_id)
            if existing is None:
                return None
            enabled = not existing.enabled
            if not uow.users.set_enabled(user_id, enabled):
                return None
            uow.commit()
            return User(
                id=existing.id,
                username=existing.username,
                full_name=existing.full_name,
                email=existing.email,
                role=existing.role,
                enabled=enabled,
                created_at=existing.created_at,
            )


def _ensure_unique_identity(
    uow: UnitOfWork,
    *,
    username: str | None,
    email: str | None,
    except_user_id: int | None = None,
) -> None:
    if username is not None:
        existing_username = uow.users.get_by_username(username)
        if existing_username is not None and existing_username.id != except_user_id:
            raise UserAlreadyExists("Username is already in use.")
    if email is not None:
        existing_email = uow.users.get_by_email(email)
        if existing_email is not None and existing_email.id != except_user_id:
            raise UserAlreadyExists("Email is already in use.")


def _validate_role(role: str) -> None:
    if role not in ALLOWED_ROLES:
        raise InvalidUserRole("Role must be admin or staff.")


def _validate_password(password: str) -> None:
    """Apply the existing legacy password strength requirements."""
    missing: list[str] = []
    if len(password) < 8:
        missing.append("at least 8 characters")
    if not re.search(r"[a-z]", password):
        missing.append("at least 1 lowercase letter")
    if not re.search(r"[A-Z]", password):
        missing.append("at least 1 uppercase letter")
    if not re.search(r"\d", password):
        missing.append("at least 1 digit")
    if not re.search(r"[^a-zA-Z0-9]", password):
        missing.append("at least 1 special character")
    if missing:
        raise WeakPassword(f"Password must contain {', '.join(missing)}.")


def _prevent_self_management(user_id: int, acting_user_id: int) -> None:
    if user_id == acting_user_id:
        raise CannotManageOwnAccount("An administrator cannot disable or delete their own account.")
