"""Framework-free taxonomy domain entities."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Category:
    """Represents an editorial news category."""

    id: int
    category: str
    image_url: str | None
    description: str | None
    sort_order: int
