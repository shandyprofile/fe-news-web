"""Framework-free news domain entities and query projections."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class News:
    """Represents an editorial news record."""

    id: int
    newsletter_id: int | None
    site_id: int | None
    title: str
    summary: str | None
    content: str
    category: str | None
    category_id: int | None
    tags: str | None
    image_url: str | None
    source_url: str | None
    status: str | None
    created_type: str | None
    created_by: int | None
    created_at: datetime | None
    updated_at: datetime | None
    approved_by: int | None
    approved_at: datetime | None


@dataclass(frozen=True)
class NewsListItem:
    """News projection enriched with site, author, approver, and category labels."""

    news: News
    site_name: str | None
    created_by_username: str | None
    approved_by_username: str | None
    resolved_category: str | None


@dataclass(frozen=True)
class PagedNews:
    """Paginated news list result."""

    items: tuple[NewsListItem, ...]
    current_page: int
    limit: int
    total_items: int
    total_pages: int
    search: str


@dataclass(frozen=True)
class RecentNewsSnippet:
    """Lightweight recent news record used by duplicate detection."""

    id: int
    title: str
    summary: str | None
    content: str
