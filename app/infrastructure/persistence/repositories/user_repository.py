"""SQLAlchemy implementation of ``UserRepository``."""

from __future__ import annotations

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.application.ports.repositories import (
    NewUserInput,
    PasswordCredential,
    UpdateUserInput,
)
from app.business.identity.entities import User
from app.infrastructure.persistence.models import UserModel
from app.infrastructure.persistence.repositories.mappers import to_user_entity


class SqlAlchemyUserRepository:
    """Persists and retrieves ``users`` rows via an injected SQLAlchemy session."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_all(self) -> list[User]:
        stmt = select(UserModel).order_by(UserModel.created_at.desc(), UserModel.id.desc())
        return [to_user_entity(row) for row in self._session.scalars(stmt)]

    def get_by_id(self, user_id: int) -> User | None:
        row = self._session.get(UserModel, user_id)
        return to_user_entity(row) if row is not None else None

    def get_by_username(self, username: str) -> User | None:
        stmt = select(UserModel).where(UserModel.username == username)
        row = self._session.scalar(stmt)
        return to_user_entity(row) if row is not None else None

    def get_password_credential(self, username: str) -> PasswordCredential | None:
        """Load only credential data needed by the authentication use case."""
        stmt = select(
            UserModel.id,
            UserModel.credential_value,
            UserModel.enabled,
        ).where(UserModel.username == username)
        row = self._session.execute(stmt).one_or_none()
        if row is None:
            return None
        return PasswordCredential(
            user_id=row.id,
            credential_value=row.credential_value,
            enabled=bool(row.enabled if row.enabled is not None else 1),
        )

    def get_password_credential_by_id(self, user_id: int) -> PasswordCredential | None:
        """Load a credential projection by the stable internal user ID."""
        stmt = select(
            UserModel.id,
            UserModel.credential_value,
            UserModel.enabled,
        ).where(UserModel.id == user_id)
        row = self._session.execute(stmt).one_or_none()
        if row is None:
            return None
        return PasswordCredential(
            user_id=row.id,
            credential_value=row.credential_value,
            enabled=bool(row.enabled if row.enabled is not None else 1),
        )

    def update_password_hash_if_unchanged(
        self,
        user_id: int,
        expected_credential: str,
        password_hash: str,
    ) -> bool:
        """Upgrade a credential only if its previously read value is unchanged."""
        _require_argon2id_hash(password_hash)
        stmt = (
            update(UserModel)
            .where(
                UserModel.id == user_id,
                UserModel.credential_value == expected_credential,
            )
            .values(credential_value=password_hash)
        )
        result = self._session.execute(stmt)
        self._session.flush()
        return (result.rowcount or 0) == 1

    def get_by_email(self, email: str) -> User | None:
        stmt = select(UserModel).where(UserModel.email == email)
        row = self._session.scalar(stmt)
        return to_user_entity(row) if row is not None else None

    def create(self, payload: NewUserInput) -> User:
        _require_argon2id_hash(payload.password_hash)
        row = UserModel(
            username=payload.username,
            credential_value=payload.password_hash,
            full_name=payload.full_name,
            email=payload.email,
            role=payload.role,
            enabled=1 if payload.enabled else 0,
        )
        self._session.add(row)
        self._session.flush()
        return to_user_entity(row)

    def update(self, user_id: int, payload: UpdateUserInput) -> User | None:
        row = self._session.get(UserModel, user_id)
        if row is None:
            return None

        if payload.username is not None:
            row.username = payload.username
        if payload.password_hash is not None and payload.password_hash != "":
            _require_argon2id_hash(payload.password_hash)
            row.credential_value = payload.password_hash
        if payload.clear_full_name:
            row.full_name = None
        elif payload.full_name is not None:
            row.full_name = payload.full_name
        if payload.clear_email:
            row.email = None
        elif payload.email is not None:
            row.email = payload.email
        if payload.role is not None:
            row.role = payload.role
        if payload.enabled is not None:
            row.enabled = 1 if payload.enabled else 0

        self._session.flush()
        return to_user_entity(row)

    def set_enabled(self, user_id: int, enabled: bool) -> bool:
        stmt = (
            update(UserModel)
            .where(UserModel.id == user_id)
            .values(enabled=1 if enabled else 0)
        )
        result = self._session.execute(stmt)
        self._session.flush()
        return (result.rowcount or 0) > 0

    def delete(self, user_id: int) -> bool:
        stmt = delete(UserModel).where(UserModel.id == user_id)
        result = self._session.execute(stmt)
        self._session.flush()
        return (result.rowcount or 0) > 0


def _require_argon2id_hash(value: str) -> None:
    """Reject new writes that could put a plaintext or other hash in storage."""
    if not value.startswith("$argon2id$"):
        raise ValueError("User credentials must be Argon2id hashes.")
