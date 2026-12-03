"""Framework-free newsletter publication domain entities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.business.news.entities import News
from app.business.taxonomy.entities import Category


@dataclass(frozen=True)
class Newsletter:
    """Represents a curated newsletter record."""

    id: int
    title: str
    status: str | None
    created_by: int | None
    created_at: datetime | None
    published_by: int | None
    published_at: datetime | None


@dataclass(frozen=True)
class NewsletterSummary:
    """Newsletter projection with creator/publisher usernames and news count."""

    newsletter: Newsletter
    created_by_username: str | None
    published_by_username: str | None
    total_news: int


@dataclass(frozen=True)
class NewsletterCategoryGroup:
    """Ordered category section containing its assigned newsletter items."""

    category: Category
    news_items: tuple[News, ...]


@dataclass(frozen=True)
class NewsletterDetail:
    """Newsletter along with its grouped categorized news."""

    newsletter: Newsletter
    groups: tuple[NewsletterCategoryGroup, ...]
    uncategorized_news: tuple[News, ...]
