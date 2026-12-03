"""Framework-free background crawl job domain entities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class CrawlJobStatus(str, Enum):
    """Durable crawl job lifecycle states."""

    PENDING = "PENDING"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ClassificationStatus(str, Enum):
    """Lifecycle states for post-import AI classification."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


ACTIVE_CRAWL_JOB_STATUSES = frozenset(
    {
        CrawlJobStatus.PENDING.value,
        CrawlJobStatus.QUEUED.value,
        CrawlJobStatus.RUNNING.value,
    }
)


@dataclass(frozen=True)
class CrawlJob:
    """Represents a persisted crawl job without exposing ORM state."""

    id: str
    status: str
    sources: list[dict[str, Any]]
    params: dict[str, Any]
    current_step: str | None
    progress_pct: int
    progress_logs: list[str]
    result: dict[str, Any] | None
    error_code: str | None
    error_message: str | None
    created_by: int | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    imported_news_ids: list[int] = field(default_factory=list)
    classification_status: str | None = None
    classification_started_at: datetime | None = None
    classification_finished_at: datetime | None = None
    classification_result: list[dict[str, Any]] | None = None
    classification_error: str | None = None
