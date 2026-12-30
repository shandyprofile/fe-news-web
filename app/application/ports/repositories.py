"""Repository interface protocols for application use cases."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from app.business.identity.entities import User
from app.business.jobs.entities import CrawlJob
from app.business.news.entities import News, NewsListItem, PagedNews, RecentNewsSnippet
from app.business.publication.entities import (
    Newsletter,
    NewsletterDetail,
    NewsletterSummary,
)
from app.business.sources.entities import Site
from app.business.taxonomy.entities import Category


@dataclass(frozen=True)
class NewUserInput:
    """Fields required to persist a user with a pre-hashed credential."""

    username: str
    password_hash: str = field(repr=False)
    full_name: str | None = None
    email: str | None = None
    role: str = "staff"
    enabled: bool = True


@dataclass(frozen=True)
class UpdateUserInput:
    """Partial user update payload; None fields are left unchanged."""

    username: str | None = None
    password_hash: str | None = field(default=None, repr=False)
    full_name: str | None = None
    email: str | None = None
    role: str | None = None
    enabled: bool | None = None
    clear_full_name: bool = False
    clear_email: bool = False


@dataclass(frozen=True)
class SiteInput:
    """Fields required to create or update a source site."""

    name: str
    type: str
    base_url: str
    slug: str | None = None
    is_listing: bool = False
    enabled: bool = True


@dataclass(frozen=True)
class CategoryInput:
    """Fields required to create or update a category."""

    category: str
    image_url: str | None = None
    description: str | None = None
    sort_order: int = 99


@dataclass(frozen=True)
class CreateNewsInput:
    """Fields required to create a news record."""

    title: str
    content: str
    summary: str | None = None
    site_id: int | None = None
    category: str | None = None
    category_id: int | None = None
    tags: str | None = None
    image_url: str | None = None
    source_url: str | None = None
    status: str = "draft"
    created_type: str = "manual"
    created_by: int | None = None
    approved_by: int | None = None
    approved_at: datetime | None = None


@dataclass(frozen=True)
class UpdateNewsInput:
    """Fields for updating an existing news record."""

    title: str
    content: str
    summary: str | None = None
    site_id: int | None = None
    category: str | None = None
    category_id: int | None = None
    tags: str | None = None
    image_url: str | None = None
    source_url: str | None = None
    status: str = "draft"
    created_type: str = "manual"
    approved_by: int | None = None
    approved_at: datetime | None = None


@dataclass(frozen=True)
class UpdateManualDraftInput:
    """Fields an author can modify on their own manual draft."""

    title: str
    content: str
    summary: str | None = None
    site_id: int | None = None
    category_id: int | None = None
    tags: str | None = None
    source_url: str | None = None
    image_url: str | None = None


@dataclass(frozen=True)
class NewsCategoryAssignment:
    """Category assignment pair produced by editorial or AI classification."""

    news_id: int
    category_id: int | None


@dataclass(frozen=True)
class NewsletterNewsSelection:
    """Selected news item, target category, and curated display order for newsletter creation."""

    news_id: int
    category: str | None = None
    category_id: int | None = None
    sort_order: int | None = None


class UserRepository(Protocol):
    """Persistence contract for user accounts."""

    def list_all(self) -> list[User]: ...
    def get_by_id(self, user_id: int) -> User | None: ...
    def get_by_username(self, username: str) -> User | None: ...
    def get_password_credential(self, username: str) -> PasswordCredential | None: ...
    def get_password_credential_by_id(self, user_id: int) -> PasswordCredential | None: ...
    def update_password_hash_if_unchanged(
        self,
        user_id: int,
        expected_credential: str,
        password_hash: str,
    ) -> bool: ...
    def get_by_email(self, email: str) -> User | None: ...
    def create(self, payload: NewUserInput) -> User: ...
    def update(self, user_id: int, payload: UpdateUserInput) -> User | None: ...
    def set_enabled(self, user_id: int, enabled: bool) -> bool: ...
    def delete(self, user_id: int) -> bool: ...


@dataclass(frozen=True)
class PasswordCredential:
    """Private credential projection kept out of public user entities and reprs."""

    user_id: int
    credential_value: str = field(repr=False)
    enabled: bool


class SiteRepository(Protocol):
    """Persistence contract for crawl source sites."""

    def list_all(self) -> list[Site]: ...
    def list_enabled(self) -> list[Site]: ...
    def get_by_id(self, site_id: int) -> Site | None: ...
    def create(self, payload: SiteInput) -> Site: ...
    def update(self, site_id: int, payload: SiteInput) -> Site | None: ...
    def toggle_enabled(self, site_id: int) -> Site | None: ...
    def delete(self, site_id: int) -> bool: ...


class SettingRepository(Protocol):
    """Persistence contract for key-value application settings."""

    def get(self, key: str) -> str | None: ...
    def get_all(self) -> dict[str, str]: ...
    def upsert_many(self, values: dict[str, str]) -> None: ...


class CategoryRepository(Protocol):
    """Persistence contract for editorial taxonomy categories."""

    def list_all(self) -> list[Category]: ...
    def get_by_id(self, category_id: int) -> Category | None: ...
    def get_by_name(self, name: str) -> Category | None: ...
    def create(self, payload: CategoryInput) -> Category: ...
    def update(self, category_id: int, payload: CategoryInput) -> Category | None: ...
    def update_orders(self, orders: Sequence[tuple[int, int]]) -> None: ...
    def delete(self, category_id: int) -> bool: ...


class NewsRepository(Protocol):
    """Persistence contract for news records."""

    def get_by_id(self, news_id: int) -> News | None: ...
    def list_all(self) -> list[NewsListItem]: ...
    def list_paged(
        self,
        *,
        page: int = 1,
        limit: int = 10,
        search: str = "",
        created_by: int | None = None,
        created_type: str | None = None,
    ) -> PagedNews: ...
    def list_drafts(self) -> list[NewsListItem]: ...
    def list_recent(self, days_ago: int) -> list[RecentNewsSnippet]: ...
    def list_source_urls(self) -> list[str]: ...
    def create(self, payload: CreateNewsInput) -> News: ...
    def update(self, news_id: int, payload: UpdateNewsInput) -> News | None: ...
    def update_draft_by_owner(
        self,
        news_id: int,
        user_id: int,
        payload: UpdateManualDraftInput,
    ) -> News | None: ...
    def update_categories(self, assignments: Sequence[NewsCategoryAssignment]) -> int: ...
    def delete(self, news_id: int) -> bool: ...
    def delete_draft_by_owner(self, news_id: int, user_id: int) -> bool: ...


class NewsletterRepository(Protocol):
    """Persistence contract for newsletters and curated item assignment."""

    def list_all_with_stats(self) -> list[NewsletterSummary]: ...
    def get_by_id(self, newsletter_id: int) -> Newsletter | None: ...
    def get_detail(self, newsletter_id: int) -> NewsletterDetail | None: ...
    def create_with_news(
        self,
        *,
        title: str,
        created_by: int | None,
        selections: Sequence[NewsletterNewsSelection],
    ) -> Newsletter: ...
    def publish(
        self,
        newsletter_id: int,
        *,
        published_by: int | None = None,
    ) -> Newsletter | None: ...
    def delete_and_release_news(self, newsletter_id: int) -> int | None: ...


class CrawlJobRepository(Protocol):
    """Persistence contract for durable background crawl jobs."""

    def create(
        self,
        *,
        job_id: str,
        status: str,
        sources: list[dict[str, Any]],
        params: dict[str, Any],
        created_by: int | None = None,
        current_step: str | None = None,
        progress_logs: Sequence[str] = (),
    ) -> CrawlJob: ...
    def get_by_id(self, job_id: str) -> CrawlJob | None: ...
    def list_recent(self, *, limit: int = 50) -> list[CrawlJob]: ...
    def get_active_job(self) -> CrawlJob | None: ...
    def list_by_statuses(self, statuses: Sequence[str]) -> list[CrawlJob]: ...
    def mark_running(
        self,
        job_id: str,
        *,
        current_step: str | None = None,
        progress_pct: int = 0,
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None: ...
    def append_progress(
        self,
        job_id: str,
        *,
        current_step: str | None = None,
        progress_pct: int | None = None,
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None: ...
    def mark_completed(
        self,
        job_id: str,
        *,
        result: dict[str, Any],
        current_step: str = "Completed",
        progress_pct: int = 100,
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None: ...
    def mark_failed(
        self,
        job_id: str,
        *,
        error_code: str,
        error_message: str,
        current_step: str = "Failed",
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None: ...
    def mark_cancelled(
        self,
        job_id: str,
        *,
        current_step: str = "Cancelled",
        error_code: str = "JOB-STOP",
        error_message: str = "Crawling stopped by administrator.",
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None: ...
    def requeue(self, job_id: str, *, log_line: str | None = None) -> CrawlJob | None: ...
    def record_import_result(
        self,
        job_id: str,
        *,
        imported_news_ids: Sequence[int],
    ) -> CrawlJob | None: ...
    def try_start_classification(self, job_id: str) -> bool: ...
    def mark_classification_completed(
        self,
        job_id: str,
        *,
        results: list[dict[str, Any]],
    ) -> CrawlJob | None: ...
    def mark_classification_failed(
        self,
        job_id: str,
        *,
        error_message: str,
        error_code: str = "OAI-005",
    ) -> CrawlJob | None: ...
    def list_by_classification_status(self, status: str) -> list[CrawlJob]: ...
