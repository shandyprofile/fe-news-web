from __future__ import annotations

from dataclasses import dataclass

import pytest

from app.application.identity.password_authentication import (
    AuthenticatePassword,
    AuthenticationStatus,
)
from app.application.ports.repositories import NewUserInput, PasswordCredential
from app.infrastructure.security.argon2_password_hasher import (
    Argon2idPasswordHasher,
)


@dataclass
class _MemoryUserRepository:
    value: str
    enabled: bool = True
    user_id: int = 42
    conflict_value: str | None = None

    def get_password_credential(self, username: str) -> PasswordCredential | None:
        if username != "writer":
            return None
        return PasswordCredential(self.user_id, self.value, self.enabled)

    def get_password_credential_by_id(self, user_id: int) -> PasswordCredential | None:
        if user_id != self.user_id:
            return None
        return PasswordCredential(self.user_id, self.value, self.enabled)

    def update_password_hash_if_unchanged(
        self,
        user_id: int,
        expected_credential: str,
        password_hash: str,
    ) -> bool:
        if self.conflict_value is not None:
            self.value = self.conflict_value
            self.conflict_value = None
            return False
        if user_id != self.user_id or self.value != expected_credential:
            return False
        self.value = password_hash
        return True


class _MemoryUnitOfWork:
    def __init__(self, users: _MemoryUserRepository) -> None:
        self.users = users
        self.commits = 0

    def __enter__(self) -> _MemoryUnitOfWork:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def commit(self) -> None:
        self.commits += 1


def _service(
    users: _MemoryUserRepository,
    hasher: Argon2idPasswordHasher,
) -> tuple[AuthenticatePassword, _MemoryUnitOfWork]:
    uow = _MemoryUnitOfWork(users)
    return AuthenticatePassword(lambda: uow, hasher), uow


def test_legacy_plaintext_password_authenticates_and_upgrades_to_argon2id(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    users = _MemoryUserRepository(value="legacy-correct-horse")
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", "legacy-correct-horse")

    assert result.status is AuthenticationStatus.AUTHENTICATED
    assert result.user_id == 42
    assert users.value.startswith("$argon2id$")
    assert password_hasher.verify("legacy-correct-horse", users.value)
    assert uow.commits == 1
    assert "legacy-correct-horse" not in repr(
        PasswordCredential(42, "legacy-correct-horse", True)
    )


def test_legacy_plaintext_password_starting_with_dollar_authenticates_and_upgrades(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    legacy_password = "$StrongPass1!"
    users = _MemoryUserRepository(value=legacy_password)
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", legacy_password)

    assert result.status is AuthenticationStatus.AUTHENTICATED
    assert users.value.startswith("$argon2id$")
    assert password_hasher.verify(legacy_password, users.value)
    assert uow.commits == 1


def test_wrong_legacy_password_does_not_change_stored_value(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    users = _MemoryUserRepository(value="legacy-correct-horse")
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", "wrong-password")

    assert result.status is AuthenticationStatus.INVALID_CREDENTIALS
    assert users.value == "legacy-correct-horse"
    assert uow.commits == 0


def test_argon2id_password_authentication_succeeds_without_rewriting_current_hash(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    encoded = password_hasher.hash("new-password")
    users = _MemoryUserRepository(value=encoded)
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", "new-password")

    assert result.status is AuthenticationStatus.AUTHENTICATED
    assert users.value == encoded
    assert uow.commits == 0


def test_argon2id_password_rehashes_after_cost_policy_changes(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    old_policy = Argon2idPasswordHasher(time_cost=1, memory_cost=4096, parallelism=1)
    old_hash = old_policy.hash("new-password")
    users = _MemoryUserRepository(value=old_hash)
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", "new-password")

    assert result.status is AuthenticationStatus.AUTHENTICATED
    assert users.value != old_hash
    assert password_hasher.verify("new-password", users.value)
    assert not password_hasher.needs_rehash(users.value)
    assert uow.commits == 1


@pytest.mark.parametrize("stored_value", ["$2b$unsupported", "$argon2id$malformed", ""])
def test_unverifiable_stored_formats_require_password_reset(
    stored_value: str,
    password_hasher: Argon2idPasswordHasher,
) -> None:
    users = _MemoryUserRepository(value=stored_value)
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", "candidate")

    assert result.status is AuthenticationStatus.PASSWORD_RESET_REQUIRED
    assert uow.commits == 0


def test_disabled_user_cannot_authenticate_or_upgrade(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    users = _MemoryUserRepository(value="legacy-correct-horse", enabled=False)
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", "legacy-correct-horse")

    assert result.status is AuthenticationStatus.INVALID_CREDENTIALS
    assert users.value == "legacy-correct-horse"
    assert uow.commits == 0


def test_user_write_input_repr_hides_plaintext_and_encoded_values(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    secret = "new-sensitive-password"
    encoded = password_hasher.hash(secret)
    payload = NewUserInput(username="writer", password_hash=encoded)

    assert secret not in repr(payload)
    assert encoded not in repr(payload)


def test_concurrent_password_reset_wins_over_legacy_upgrade(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    replacement = password_hasher.hash("new-reset-password")
    users = _MemoryUserRepository(
        value="legacy-correct-horse",
        conflict_value=replacement,
    )
    service, uow = _service(users, password_hasher)

    result = service.execute("writer", "legacy-correct-horse")

    assert result.status is AuthenticationStatus.INVALID_CREDENTIALS
    assert users.value == replacement
    assert uow.commits == 0
