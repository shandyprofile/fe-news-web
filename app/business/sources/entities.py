"""Framework-free source catalog and settings domain entities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Site:
    """Represents a configured web or RSS news source."""

    id: int
    name: str
    type: str
    base_url: str
    slug: str | None
    is_listing: bool
    enabled: bool


@dataclass(frozen=True)
class Setting:
    """Represents a persisted application setting key-value pair."""

    key: str
    value: str
    updated_at: datetime | None
