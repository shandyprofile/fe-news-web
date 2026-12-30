"""LLM-backed news classification with strict response validation."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import json
from typing import Any
import unicodedata

from .contracts import (
    ClassificationCategoryInput,
    ClassificationNewsInput,
    ClassificationResultItem,
    InvalidLLMResponseError,
    LLMChatPort,
)


_FEATURED_CATEGORY_NAMES = {"tiêu điểm", "tieu diem"}
_DEFAULT_CLASSIFICATION_BATCH_SIZE = 15


def _coerce_strict_int(value: Any) -> int | None:
    """Coerce an int or integer-only string while rejecting bools and floats."""
    if type(value) is int:
        return value
    if isinstance(value, str):
        trimmed = value.strip()
        if trimmed and (trimmed.isdigit() or (trimmed.startswith("-") and trimmed[1:].isdigit())):
            return int(trimmed)
    return None


def find_featured_category_id(
    categories: Iterable[ClassificationCategoryInput],
) -> int | None:
    """Return the ID of the 'Tiêu điểm' category if present (Unicode NFC normalized)."""
    for item in categories:
        normalized = unicodedata.normalize("NFC", item.category or "").strip().casefold()
        if normalized in _FEATURED_CATEGORY_NAMES:
            return item.id
    return None


_find_featured_category_id = find_featured_category_id


def prepare_news_for_prompt(
    news: Iterable[ClassificationNewsInput],
    *,
    content_limit: int = 2500,
) -> list[dict[str, Any]]:
    """Keep title and summary intact while bounding long article content."""
    prepared: list[dict[str, Any]] = []
    for item in news:
        content = item.content or ""
        if len(content) > content_limit:
            content = content[:content_limit] + "…"
        prepared.append(
            {
                "id": item.id,
                "title": item.title or "",
                "summary": item.summary or "",
                "content": content,
            }
        )
    return prepared


def build_classification_prompt(
    categories: Iterable[ClassificationCategoryInput],
    news: Iterable[ClassificationNewsInput],
) -> str:
    """Build the Vietnamese classification prompt with 'Tiêu điểm' prioritized and capped at 1."""
    category_list = list(categories)
    featured_id = _find_featured_category_id(category_list)
    if featured_id is not None:
        category_list = sorted(
            category_list,
            key=lambda item: 0 if item.id == featured_id else 1,
        )

    category_payload = [
        {
            "id": item.id,
            "category": item.category,
            "description": item.description or "",
        }
        for item in category_list
    ]
    news_payload = prepare_news_for_prompt(news)
    example_news_id = news_payload[0]["id"] if news_payload else 1
    example_cat_id = (
        featured_id
        if featured_id is not None
        else (category_list[0].id if category_list else 1)
    )
    featured_rule = (
        '5. Đặc biệt với category "Tiêu điểm": đây là mục đặc biệt chỉ chứa TỐI ĐA 1 tin duy nhất. '
        'Hãy ưu tiên xét chọn "Tiêu điểm" trước và chỉ xếp tối đa 1 tin thực sự tiêu biểu, quan trọng nhất '
        '(có confidence cao nhất) vào "Tiêu điểm"; tất cả các tin còn lại bắt buộc xếp vào các category khác.\n'
        if featured_id is not None
        else ""
    )
    example_json = json.dumps(
        {
            "results": [
                {
                    "id": example_news_id,
                    "category_id": example_cat_id,
                    "confidence": 0.95,
                }
            ]
        },
        separators=(",", ":"),
    )
    return (
        "Bạn là hệ thống phân loại tin tức.\n\n"
        "Nhiệm vụ của bạn là phân loại từng tin tức vào chính xác một category trong danh sách được cung cấp.\n"
        "Bạn chỉ được chọn category có trong danh sách. Không được tạo category mới.\n\n"
        "Danh sách category:\n"
        f"{json.dumps(category_payload, ensure_ascii=False)}\n\n\n"
        "Danh sách news:\n"
        f"{json.dumps(news_payload, ensure_ascii=False)}\n\n"
        "Yêu cầu:\n"
        "1. Mỗi news phải được phân loại đúng một lần và giữ nguyên news ID.\n"
        "2. category_id phải tồn tại trong danh sách category.\n"
        "3. confidence phải là số trong khoảng từ 0 đến 1.\n"
        "4. Chỉ trả về JSON hợp lệ theo format bên dưới. Không Markdown và không giải thích.\n"
        f"{featured_rule}\n"
        f"{example_json}"
    )


def validate_classification_result(
    payload: Any,
    *,
    news_ids: set[int],
    category_ids: set[int],
) -> list[ClassificationResultItem]:
    """Validate that the LLM classified every news ID into a valid category."""
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise InvalidLLMResponseError("LLM returned a response without a valid results list.")

    results = payload["results"]
    if len(results) != len(news_ids):
        raise InvalidLLMResponseError("LLM returned an incomplete or unexpected number of results.")

    seen_ids: set[int] = set()
    validated: list[ClassificationResultItem] = []
    for result in results:
        if not isinstance(result, dict):
            raise InvalidLLMResponseError("LLM returned an invalid result item.")
        news_id = _coerce_strict_int(result.get("id"))
        category_id = _coerce_strict_int(result.get("category_id"))
        confidence = result.get("confidence")
        if news_id is None or news_id not in news_ids:
            raise InvalidLLMResponseError("LLM returned an unknown news id.")
        if news_id in seen_ids:
            raise InvalidLLMResponseError("LLM returned duplicate news ids.")
        if category_id is None or category_id not in category_ids:
            raise InvalidLLMResponseError("LLM returned a category id outside the supplied categories.")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0 <= confidence <= 1
        ):
            raise InvalidLLMResponseError("LLM returned confidence outside the range 0 to 1.")
        seen_ids.add(news_id)
        validated.append(
            ClassificationResultItem(
                id=news_id,
                category_id=category_id,
                confidence=float(confidence),
            )
        )

    if seen_ids != news_ids:
        raise InvalidLLMResponseError("LLM did not classify every news item.")
    return validated


class NewsClassificationService:
    """Framework-independent news classification service."""

    def __init__(
        self,
        llm_client: LLMChatPort,
        *,
        batch_size: int = _DEFAULT_CLASSIFICATION_BATCH_SIZE,
    ) -> None:
        self._llm_client = llm_client
        self._batch_size = max(1, batch_size)

    def classify(
        self,
        *,
        news: Sequence[ClassificationNewsInput],
        categories: Sequence[ClassificationCategoryInput],
    ) -> list[ClassificationResultItem]:
        """Classify news items in bounded batches and enforce at most one item in 'Tiêu điểm'."""
        if not news or not categories:
            return []
        validated = self._classify_batched(news=news, categories=categories)

        featured_id = _find_featured_category_id(categories)
        if featured_id is None or len(categories) <= 1:
            return validated

        featured_items = [item for item in validated if item.category_id == featured_id]
        if len(featured_items) <= 1:
            return validated

        winner = max(featured_items, key=lambda item: item.confidence)
        overflow_ids = {item.id for item in featured_items if item.id != winner.id}
        overflow_news = [item for item in news if item.id in overflow_ids]
        non_featured_categories = [cat for cat in categories if cat.id != featured_id]

        reclassified = self._classify_batched(
            news=overflow_news,
            categories=non_featured_categories,
        )
        reclassified_by_id = {item.id: item for item in reclassified}
        return [
            reclassified_by_id.get(item.id, item)
            for item in validated
        ]

    def _classify_batched(
        self,
        *,
        news: Sequence[ClassificationNewsInput],
        categories: Sequence[ClassificationCategoryInput],
    ) -> list[ClassificationResultItem]:
        items = list(news)
        if len(items) <= self._batch_size:
            return self._classify_once(news=items, categories=categories)

        aggregated: list[ClassificationResultItem] = []
        for idx in range(0, len(items), self._batch_size):
            chunk = items[idx : idx + self._batch_size]
            aggregated.extend(self._classify_once(news=chunk, categories=categories))
        return aggregated

    def _classify_once(
        self,
        *,
        news: Sequence[ClassificationNewsInput],
        categories: Sequence[ClassificationCategoryInput],
    ) -> list[ClassificationResultItem]:
        prompt = build_classification_prompt(categories, news)
        payload = self._llm_client.classify_json(
            system_prompt="You return only valid JSON.",
            user_prompt=prompt,
        )
        return validate_classification_result(
            payload,
            news_ids={item.id for item in news},
            category_ids={item.id for item in categories},
        )
