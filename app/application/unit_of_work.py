"""Application unit-of-work protocol for explicit transaction boundaries."""

from __future__ import annotations

from typing import Protocol

from app.application.ports.repositories import (
    CategoryRepository,
    CrawlJobRepository,
    NewsRepository,
    NewsletterRepository,
    SettingRepository,
    SiteRepository,
    UserRepository,
)


class UnitOfWork(Protocol):
    """Coordinates repository access within one explicit transaction."""

    users: UserRepository
    sites: SiteRepository
    settings: SettingRepository
    categories: CategoryRepository
    news: NewsRepository
    newsletters: NewsletterRepository
    crawl_jobs: CrawlJobRepository

    def __enter__(self) -> UnitOfWork: ...
    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
