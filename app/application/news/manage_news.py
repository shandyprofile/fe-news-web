"""News use cases for admin news and owner-scoped manual drafts."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import logging

from app.application.news.duplicate_checks import (
    CheckDuplicateNews,
    DuplicateCheckUnavailable,
    NewsCandidate,
)
from app.application.ports.repositories import (
    CreateNewsInput,
    NewsCategoryAssignment,
    UpdateManualDraftInput,
    UpdateNewsInput,
)
from app.application.unit_of_work import UnitOfWork
from app.business.news.duplicate_detection import DuplicateCheckResult
from app.business.news.entities import News, NewsListItem, PagedNews
from app.business.news.url_normalization import normalize_source_url

logger = logging.getLogger(__name__)


class NewsValidationError(ValueError):
    """Raised when a manual draft is missing required content."""


class DuplicateNewsDetected(Exception):
    """Raised when a manual draft conflicts with recent or batch news."""

    def __init__(self, results: tuple[DuplicateCheckResult, ...]) -> None:
        super().__init__("This news may already exist.")
        self.results = results


@dataclass(frozen=True)
class CrawlerImportResult:
    """Inserted crawler drafts and duplicate matches skipped from this batch."""

    created_news: tuple[News, ...]
    skipped_duplicates: tuple[DuplicateCheckResult, ...]


class ManageNews:
    """Coordinate news persistence and fail-closed manual duplicate checks."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], UnitOfWork],
        duplicate_checker: CheckDuplicateNews,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._duplicate_checker = duplicate_checker

    def list_news(
        self,
        *,
        page: int = 1,
        limit: int = 10,
        search: str = "",
    ) -> PagedNews:
        """Return paged administrator news results."""
        with self._unit_of_work_factory() as uow:
            return uow.news.list_paged(page=page, limit=limit, search=search)

    def list_manual_news(
        self,
        user_id: int,
        *,
        page: int = 1,
        limit: int = 10,
        search: str = "",
    ) -> PagedNews:
        """Return the signed-in user's manual records, matching legacy scope."""
        with self._unit_of_work_factory() as uow:
            return uow.news.list_paged(
                page=page,
                limit=limit,
                search=search,
                created_by=user_id,
                created_type="manual",
            )

    def list_drafts(self) -> list[NewsListItem]:
        """Return draft news items for editorial curation."""
        with self._unit_of_work_factory() as uow:
            return uow.news.list_drafts()

    def get_news(self, news_id: int) -> News | None:
        """Return one news record by ID."""
        with self._unit_of_work_factory() as uow:
            return uow.news.get_by_id(news_id)

    def create_news(
        self,
        payload: CreateNewsInput,
        *,
        acting_user_id: int,
    ) -> News:
        """Create an administrator-managed record without changing legacy rules."""
        if payload.status in {"approved", "published"}:
            command = replace(
                payload,
                created_by=acting_user_id,
                approved_by=acting_user_id,
                approved_at=datetime.now(UTC).replace(tzinfo=None),
            )
        else:
            command = replace(
                payload,
                created_by=acting_user_id,
                approved_by=None,
                approved_at=None,
            )
        with self._unit_of_work_factory() as uow:
            news = uow.news.create(command)
            uow.commit()
            return news

    def create_manual_draft(
        self,
        payload: CreateNewsInput,
        *,
        author_id: int,
    ) -> News:
        """Create an owner-scoped manual draft after fail-closed duplicate checks."""
        if not payload.title.strip() or not payload.content.strip():
            raise NewsValidationError("Title and content are required.")

        draft = replace(
            payload,
            summary=payload.summary or payload.content,
            status="draft",
            created_type="manual",
            created_by=author_id,
            approved_by=None,
            approved_at=None,
        )
        self._ensure_not_duplicate(
            NewsCandidate(
                id=None,
                title=draft.title,
                summary=draft.summary,
                content=draft.content,
            )
        )
        with self._unit_of_work_factory() as uow:
            news = uow.news.create(draft)
            uow.commit()
            return news

    def import_crawler_drafts(
        self,
        payloads: Sequence[CreateNewsInput],
        *,
        created_by: int | None = None,
    ) -> CrawlerImportResult:
        """Filter duplicates and atomically create the remaining crawler drafts.

        Duplicate-check failure aborts the operation. The pipeline output is not
        partially imported because partial success has not been approved.
        """
        if not payloads:
            return CrawlerImportResult(created_news=(), skipped_duplicates=())

        with self._unit_of_work_factory() as uow:
            list_urls_fn = getattr(uow.news, "list_source_urls", None)
            raw_urls = list_urls_fn() if callable(list_urls_fn) else []
            existing_urls = {
                normalized
                for raw_url in raw_urls
                if (normalized := normalize_source_url(raw_url)) is not None
            }

        seen_batch_urls: set[str] = set()
        url_unique_payloads: list[CreateNewsInput] = []
        skipped_by_url: list[DuplicateCheckResult] = []

        for payload in payloads:
            norm_url = normalize_source_url(payload.source_url)
            if norm_url and (norm_url in existing_urls or norm_url in seen_batch_urls):
                logger.info(
                    "Skipping duplicate crawler article by normalized source_url=%s",
                    norm_url,
                )
                skipped_by_url.append(
                    DuplicateCheckResult(
                        id=None,
                        is_duplicate=True,
                        duplicate_with_id=None,
                        duplicate_with_index=None,
                        duplicate_with_source="source_url",
                        similarity=100.0,
                    )
                )
                continue
            if norm_url:
                seen_batch_urls.add(norm_url)
            url_unique_payloads.append(payload)

        if not url_unique_payloads:
            return CrawlerImportResult(
                created_news=(),
                skipped_duplicates=tuple(skipped_by_url),
            )

        candidates = [
            NewsCandidate(
                id=None,
                title=payload.title,
                summary=payload.summary,
                content=payload.content,
            )
            for payload in url_unique_payloads
        ]
        duplicate_results = self._duplicate_checker.execute(candidates)
        if len(duplicate_results) != len(url_unique_payloads):
            raise DuplicateCheckUnavailable(
                "Duplicate checker returned an incomplete result set."
            )

        to_create = [
            replace(
                payload,
                summary=payload.summary or payload.content,
                source_url=normalize_source_url(payload.source_url) or payload.source_url,
                status="draft",
                created_type="crawler",
                created_by=created_by,
                approved_by=None,
                approved_at=None,
            )
            for payload, result in zip(url_unique_payloads, duplicate_results, strict=True)
            if not result.is_duplicate
        ]
        skipped = tuple(skipped_by_url) + tuple(
            result for result in duplicate_results if result.is_duplicate
        )
        if not to_create:
            return CrawlerImportResult(created_news=(), skipped_duplicates=skipped)

        with self._unit_of_work_factory() as uow:
            created = tuple(uow.news.create(payload) for payload in to_create)
            uow.commit()
            return CrawlerImportResult(
                created_news=created,
                skipped_duplicates=skipped,
            )

    def update_news(
        self,
        news_id: int,
        payload: UpdateNewsInput,
        *,
        acting_user_id: int,
    ) -> News | None:
        """Update an admin-managed record and maintain legacy approval metadata."""
        with self._unit_of_work_factory() as uow:
            existing = uow.news.get_by_id(news_id)
            if existing is None:
                return None

            if payload.status in {"approved", "published"}:
                update_payload = replace(
                    payload,
                    approved_by=existing.approved_by or acting_user_id,
                    approved_at=existing.approved_at or datetime.now(UTC).replace(tzinfo=None),
                )
            else:
                update_payload = replace(payload, approved_by=None, approved_at=None)
            updated = uow.news.update(news_id, update_payload)
            if updated is not None:
                uow.commit()
            return updated

    def update_manual_draft(
        self,
        news_id: int,
        author_id: int,
        payload: UpdateManualDraftInput,
    ) -> News | None:
        """Update only a draft owned by this author; duplicates fail closed."""
        if not payload.title.strip() or not payload.content.strip():
            raise NewsValidationError("Title and content are required.")

        with self._unit_of_work_factory() as uow:
            existing = uow.news.get_by_id(news_id)
            if (
                existing is None
                or existing.created_by != author_id
                or existing.status != "draft"
                or existing.created_type != "manual"
            ):
                return None

        self._ensure_not_duplicate(
            NewsCandidate(
                id=news_id,
                title=payload.title,
                summary=payload.summary,
                content=payload.content,
            )
        )
        update_payload = replace(payload, summary=payload.summary or None)
        with self._unit_of_work_factory() as uow:
            updated = uow.news.update_draft_by_owner(
                news_id,
                author_id,
                update_payload,
            )
            if updated is not None:
                uow.commit()
            return updated

    def update_draft_categories(
        self,
        assignments: Sequence[NewsCategoryAssignment],
    ) -> int:
        """Persist drag-and-drop category assignments on the curation board."""
        if not assignments:
            return 0
        with self._unit_of_work_factory() as uow:
            updated = uow.news.update_categories(assignments)
            uow.commit()
            return updated

    def delete_news(self, news_id: int) -> bool:
        """Delete one administrator-managed record if it exists."""
        with self._unit_of_work_factory() as uow:
            deleted = uow.news.delete(news_id)
            if deleted:
                uow.commit()
            return deleted

    def delete_manual_draft(self, news_id: int, author_id: int) -> bool:
        """Delete only the author's own manual draft."""
        with self._unit_of_work_factory() as uow:
            deleted = uow.news.delete_draft_by_owner(news_id, author_id)
            if deleted:
                uow.commit()
            return deleted

    def _ensure_not_duplicate(self, candidate: NewsCandidate) -> None:
        """Propagate checker outages and reject matching records before writes."""
        try:
            results = self._duplicate_checker.execute([candidate])
        except DuplicateCheckUnavailable:
            raise
        if any(result.is_duplicate for result in results):
            raise DuplicateNewsDetected(tuple(results))
