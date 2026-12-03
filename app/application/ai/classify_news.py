"""Use cases for classifying draft or submitted news items via the AI layer."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.ai.classification import NewsClassificationService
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
    ) -> ClassifyManualResult:
        """Classify an unsaved manual draft against configured categories."""
        with self._uow_factory() as uow:
            categories = uow.categories.list_all()
        if not categories:
            raise ClassificationConfigurationError("No categories are configured.")

        category_inputs = [
            ClassificationCategoryInput(
                id=item.id,
                category=item.category,
                description=item.description,
            )
            for item in categories
        ]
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

            results = self._service.classify(
                news=[
                    ClassificationNewsInput(
                        id=item.id,
                        title=item.title,
                        summary=item.summary,
                        content=item.content,
                    )
                    for item in selected_news
                ],
                categories=[
                    ClassificationCategoryInput(
                        id=cat.id,
                        category=cat.category,
                        description=cat.description,
                    )
                    for cat in categories
                ],
            )
            if persist and results:
                uow.news.update_categories(
                    [
                        NewsCategoryAssignment(
                            news_id=item.id,
                            category_id=item.category_id,
                        )
                        for item in results
                    ]
                )
                uow.commit()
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
