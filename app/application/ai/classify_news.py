"""Use cases for classifying draft or submitted news items via the AI layer."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.ai.classification import NewsClassificationService, find_featured_category_id
from app.ai.contracts import (
    ClassificationCategoryInput,
    ClassificationConfigurationError,
    ClassificationNewsInput,
    ClassificationResultItem,
)
from app.application.ports.repositories import NewsCategoryAssignment
from app.application.unit_of_work import UnitOfWork


@dataclass(frozen=True)
class ClassifyManualResult:
    """Resolved classification result for a single manual draft payload."""

    category_id: int
    category: str
    confidence: float


class ClassifyNews:
    """Coordinates category lookup, AI classification, and optional persistence."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        classification_service: NewsClassificationService,
    ) -> None:
        self._uow_factory = uow_factory
        self._service = classification_service

    def classify_manual_draft(
        self,
        *,
        title: str,
        summary: str = "",
        content: str = "",
        exclude_news_id: int | None = None,
    ) -> ClassifyManualResult:
        """Classify an unsaved or edited manual draft against configured categories."""
        with self._uow_factory() as uow:
            categories = uow.categories.list_all()
            draft_items = uow.news.list_drafts()
        if not categories:
            raise ClassificationConfigurationError("No categories are configured.")

        all_category_inputs = [
            ClassificationCategoryInput(
                id=item.id,
                category=item.category,
                description=item.description,
            )
            for item in categories
        ]
        featured_id = find_featured_category_id(all_category_inputs)
        featured_occupied = (
            featured_id is not None
            and len(all_category_inputs) > 1
            and any(
                d.news.category_id == featured_id and d.news.id != exclude_news_id
                for d in draft_items
            )
        )
        category_inputs = (
            [c for c in all_category_inputs if c.id != featured_id]
            if featured_occupied
            else all_category_inputs
        )
        results = self._service.classify(
            news=[
                ClassificationNewsInput(
                    id=1,
                    title=title,
                    summary=summary,
                    content=content,
                )
            ],
            categories=category_inputs,
        )
        matched = results[0]
        category_names = {item.id: item.category for item in categories}
        return ClassifyManualResult(
            category_id=matched.category_id,
            category=category_names[matched.category_id],
            confidence=matched.confidence,
        )

    def classify_drafts(
        self,
        *,
        news_ids: Sequence[int] | None = None,
        persist: bool = True,
        preserve_existing_featured: bool = False,
    ) -> list[ClassificationResultItem]:
        """Classify draft news items and optionally persist category assignments."""
        with self._uow_factory() as uow:
            categories = uow.categories.list_all()
            if not categories:
                raise ClassificationConfigurationError("No categories are configured.")

            draft_items = uow.news.list_drafts()
            if news_ids is not None:
                allowed = set(news_ids)
                selected_news = [item.news for item in draft_items if item.news.id in allowed]
                if not selected_news:
                    for news_id in news_ids:
                        found = uow.news.get_by_id(news_id)
                        if found is not None:
                            selected_news.append(found)
            else:
                selected_news = [item.news for item in draft_items]

            if not selected_news:
                return []

            category_inputs = [
                ClassificationCategoryInput(
                    id=cat.id,
                    category=cat.category,
                    description=cat.description,
                )
                for cat in categories
            ]
            featured_id = find_featured_category_id(category_inputs)
            selected_ids = {item.id for item in selected_news}
            external_featured_exists = (
                featured_id is not None
                and any(
                    draft.news.category_id == featured_id
                    and draft.news.id not in selected_ids
                    for draft in draft_items
                )
            )

            batch_news = list(selected_news)
            effective_categories = category_inputs
            if preserve_existing_featured:
                # Option A (FE News curation board): never touch or evict articles
                # already placed in Templates, and if Templates already has a
                # 'Tiêu điểm' article, exclude 'Tiêu điểm' from candidate categories.
                if external_featured_exists and len(category_inputs) > 1:
                    effective_categories = [
                        c for c in category_inputs if c.id != featured_id
                    ]
            elif persist and featured_id is not None and news_ids is not None:
                # Include any pre-existing 'Tiêu điểm' drafts so across ALL drafts
                # on the curation board, 'Tiêu điểm' never accumulates > 1 article.
                for draft in draft_items:
                    if (
                        draft.news.category_id == featured_id
                        and draft.news.id not in selected_ids
                    ):
                        batch_news.append(draft.news)

            results = self._service.classify(
                news=[
                    ClassificationNewsInput(
                        id=item.id,
                        title=item.title,
                        summary=item.summary,
                        content=item.content,
                    )
                    for item in batch_news
                ],
                categories=effective_categories,
            )
            if persist and results:
                assignments: dict[int, int | None] = {
                    item.id: item.category_id for item in results
                }
                if not preserve_existing_featured and featured_id is not None:
                    featured_winners = [
                        item.id for item in results if item.category_id == featured_id
                    ]
                    winner_id = featured_winners[0] if featured_winners else None
                    # Ensure no other draft in DB remains in 'Tiêu điểm'
                    for draft in draft_items:
                        if (
                            draft.news.category_id == featured_id
                            and draft.news.id != winner_id
                            and draft.news.id not in assignments
                        ):
                            assignments[draft.news.id] = None

                uow.news.update_categories(
                    [
                        NewsCategoryAssignment(
                            news_id=nid,
                            category_id=cid,
                        )
                        for nid, cid in assignments.items()
                    ]
                )
                uow.commit()

            if news_ids is not None:
                return [item for item in results if item.id in selected_ids]
            return results

    def classify_payload(
        self,
        *,
        news: Sequence[ClassificationNewsInput],
        categories: Sequence[ClassificationCategoryInput] | None = None,
    ) -> list[ClassificationResultItem]:
        """Classify an explicit API payload, falling back to stored categories."""
        resolved_categories = list(categories) if categories is not None else []
        if categories is None:
            with self._uow_factory() as uow:
                stored = uow.categories.list_all()
            if not stored:
                raise ClassificationConfigurationError("No categories are configured.")
            resolved_categories = [
                ClassificationCategoryInput(
                    id=cat.id,
                    category=cat.category,
                    description=cat.description,
                )
                for cat in stored
            ]
        return self._service.classify(news=news, categories=resolved_categories)
