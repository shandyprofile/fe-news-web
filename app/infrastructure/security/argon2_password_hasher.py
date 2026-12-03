"""Argon2id password hashing adapter."""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError

try:
    from argon2.exceptions import InvalidHashError
except ImportError:  # argon2-cffi before the InvalidHashError rename
    from argon2.exceptions import InvalidHash as InvalidHashError
from argon2.low_level import Type

from app.application.identity.password_authentication import InvalidStoredPasswordHash


class Argon2idPasswordHasher:
    """Use argon2-cffi's salted Argon2id implementation.

    Production defaults come from argon2-cffi's PasswordHasher. Optional costs
    make tests cheaper while retaining the same Argon2id encoding and behavior.
    """

    def __init__(
        self,
        *,
        time_cost: int = 3,
        memory_cost: int = 65536,
        parallelism: int = 4,
    ) -> None:
        self._hasher = PasswordHasher(
            time_cost=time_cost,
            memory_cost=memory_cost,
            parallelism=parallelism,
            type=Type.ID,
        )

    def hash(self, password: str) -> str:
        """Return a salted Argon2id encoding for the given password."""
        return self._hasher.hash(password)

    def verify(self, password: str, encoded_hash: str) -> bool:
        """Verify a password, returning false only for a clean mismatch."""
        try:
            return self._hasher.verify(encoded_hash, password)
        except VerifyMismatchError:
            return False
        except (InvalidHashError, VerificationError) as exc:
            raise InvalidStoredPasswordHash from exc

    def needs_rehash(self, encoded_hash: str) -> bool:
        """Check whether the encoded value uses this adapter's current costs."""
        try:
            return self._hasher.check_needs_rehash(encoded_hash)
        except (InvalidHashError, VerificationError) as exc:
            raise InvalidStoredPasswordHash from exc
