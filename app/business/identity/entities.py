"""Framework-free identity domain entities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class User:
    """Represents a user record from persistence without exposing ORM state."""

    id: int
    username: str
    full_name: str | None
    email: str | None
    role: str | None
    enabled: bool
    created_at: datetime | None
