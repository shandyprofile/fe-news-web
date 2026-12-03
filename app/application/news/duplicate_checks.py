"""Application use case for fail-closed news duplicate checks."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.application.unit_of_work import UnitOfWork
from app.business.news.duplicate_detection import (
    DuplicateCheckResult,
    DuplicateNewsMatcher,
    NewsComparable,
)

DUPLICATE_WINDOW_DAYS = 3
DUPLICATE_THRESHOLD = 70.0


class DuplicateCheckUnavailable(Exception):
    """Stored-news comparison failed; callers must not continue with import."""


@dataclass(frozen=True)
class NewsCandidate:
    """Validated, framework-independent news fields used for duplicate checks."""

    id: int | None
    title: str | None
    summary: str | None
    content: str | None


class CheckDuplicateNews:
    """Compare submitted news to recent records and to each other."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], UnitOfWork],
        matcher: DuplicateNewsMatcher | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._matcher = matcher or DuplicateNewsMatcher()

    def execute(
        self,
        items: Sequence[NewsCandidate],
    ) -> list[DuplicateCheckResult]:
        """Return results using the approved 70% threshold and three-day window.

        Persistence or matching errors are mapped to a typed failure. Callers
        must fail the write/import operation closed instead of treating an
        unavailable duplicate check as a clean result.
        """
        try:
            with self._unit_of_work_factory() as uow:
                recent_news = uow.news.list_recent(DUPLICATE_WINDOW_DAYS)
        except Exception as exc:
            raise DuplicateCheckUnavailable from exc

        try:
            return self._matcher.find_duplicates(
                items,
                recent_news,
                threshold=DUPLICATE_THRESHOLD,
            )
        except Exception as exc:
            raise DuplicateCheckUnavailable from exc
