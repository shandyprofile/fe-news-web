"""Newsletter curation and explicit publication use cases."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from app.application.ports.repositories import NewsletterNewsSelection
from app.application.unit_of_work import UnitOfWork
from app.business.publication.entities import Newsletter, NewsletterDetail, NewsletterSummary


class ManageNewsletters:
    """Coordinate newsletter records and their curated news associations."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], UnitOfWork],
        clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock

    def list_newsletters(self) -> list[NewsletterSummary]:
        """Return newsletters with creator, publisher, and item-count projections."""
        with self._unit_of_work_factory() as uow:
            return uow.newsletters.list_all_with_stats()

    def get_newsletter(self, newsletter_id: int) -> Newsletter | None:
        """Return newsletter metadata when it exists."""
        with self._unit_of_work_factory() as uow:
            return uow.newsletters.get_by_id(newsletter_id)

    def get_newsletter_detail(self, newsletter_id: int) -> NewsletterDetail | None:
        """Return newsletter details grouped by the existing category relationship."""
        with self._unit_of_work_factory() as uow:
            return uow.newsletters.get_detail(newsletter_id)

    def create_newsletter(
        self,
        selections: Sequence[NewsletterNewsSelection],
        *,
        created_by: int | None,
        title: str | None = None,
    ) -> Newsletter:
        """Create a draft newsletter and apply the legacy editorial selections.

        The repository keeps the submitted curation label in ``news.category``
        and does not synchronize ``category_id``. The intended display precedence
        for both fields remains unresolved in the compatibility report.
        """
        newsletter_title = title or self._clock().strftime("%d/%m/%Y %H:%M:%S")
        with self._unit_of_work_factory() as uow:
            newsletter = uow.newsletters.create_with_news(
                title=newsletter_title,
                created_by=created_by,
                selections=selections,
            )
            uow.commit()
            return newsletter

    def publish_newsletter(
        self,
        newsletter_id: int,
        *,
        published_by: int,
    ) -> Newsletter | None:
        """Publish explicitly through a state-changing application use case."""
        with self._unit_of_work_factory() as uow:
            newsletter = uow.newsletters.publish(
                newsletter_id,
                published_by=published_by,
            )
            if newsletter is not None:
                uow.commit()
            return newsletter

    def delete_newsletter(self, newsletter_id: int) -> int | None:
        """Delete a newsletter and release its news as drafts atomically."""
        with self._unit_of_work_factory() as uow:
            released_count = uow.newsletters.delete_and_release_news(newsletter_id)
            if released_count is not None:
                uow.commit()
            return released_count
