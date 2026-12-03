"""Deterministic duplicate matching for editorial news candidates."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import unicodedata
from collections.abc import Iterable
from typing import Protocol


class NewsComparable(Protocol):
    """Minimal news fields needed by the duplicate matcher."""

    id: int | None
    title: str | None
    summary: str | None
    content: str | None


@dataclass(frozen=True)
class DuplicateMatch:
    """Strongest matching article and its source position."""

    source: str
    index: int
    id: int | None
    similarity: float


@dataclass(frozen=True)
class DuplicateCheckResult:
    """Result for one submitted item, compatible with the legacy JSON shape."""

    id: int | None
    is_duplicate: bool
    duplicate_with_id: int | None
    duplicate_with_index: int | None
    duplicate_with_source: str | None
    similarity: float


def _normalize(value: str | None) -> str:
    """Remove accents and punctuation so they do not dominate text matching."""
    decomposed = unicodedata.normalize("NFD", value or "")
    unaccented = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    return " ".join(re.findall(r"\w+", unaccented.lower(), flags=re.UNICODE))


def text_similarity(left: str | None, right: str | None) -> float:
    """Return a 0–100 fuzzy text score using ordered and token-sorted text."""
    normalized_left = _normalize(left)
    normalized_right = _normalize(right)
    if not normalized_left or not normalized_right:
        return 0.0
    if normalized_left == normalized_right:
        return 100.0

    ordered = SequenceMatcher(None, normalized_left, normalized_right).ratio()
    unordered = SequenceMatcher(
        None,
        " ".join(sorted(normalized_left.split())),
        " ".join(sorted(normalized_right.split())),
    ).ratio()
    return round(max(ordered, unordered) * 100, 2)


def news_similarity(left: NewsComparable, right: NewsComparable) -> float:
    """Return the strongest comparable score among title, summary, and content."""
    return max(
        text_similarity(left.title, right.title),
        text_similarity(left.summary, right.summary),
        text_similarity(left.content, right.content),
    )


class DuplicateNewsMatcher:
    """Match submitted items against stored news and their submitted batch."""

    def find_duplicates(
        self,
        submitted_items: Iterable[NewsComparable],
        stored_items: Iterable[NewsComparable],
        *,
        threshold: float = 70.0,
    ) -> list[DuplicateCheckResult]:
        """Return one deterministic result per submitted item.

        Stored copies of the same record are excluded. Submitted items are also
        compared with every other item in the batch, matching the legacy
        pipeline's behavior.
        """
        submitted = list(submitted_items)
        stored = list(stored_items)
        results: list[DuplicateCheckResult] = []

        for index, item in enumerate(submitted):
            best_match: DuplicateMatch | None = None
            for store_index, candidate in enumerate(stored):
                if item.id is not None and item.id == candidate.id:
                    continue
                best_match = self._better_match(
                    best_match,
                    DuplicateMatch(
                        "newsStore",
                        store_index,
                        candidate.id,
                        news_similarity(item, candidate),
                    ),
                )

            for candidate_index, candidate in enumerate(submitted):
                if candidate_index == index:
                    continue
                best_match = self._better_match(
                    best_match,
                    DuplicateMatch(
                        "listNews",
                        candidate_index,
                        candidate.id,
                        news_similarity(item, candidate),
                    ),
                )

            is_duplicate = best_match is not None and best_match.similarity >= threshold
            results.append(
                DuplicateCheckResult(
                    id=item.id,
                    is_duplicate=is_duplicate,
                    duplicate_with_id=best_match.id if is_duplicate else None,
                    duplicate_with_index=best_match.index if is_duplicate else None,
                    duplicate_with_source=best_match.source if is_duplicate else None,
                    similarity=best_match.similarity if is_duplicate else 0.0,
                )
            )
        return results

    @staticmethod
    def _better_match(
        current: DuplicateMatch | None,
        candidate: DuplicateMatch,
    ) -> DuplicateMatch:
        if current is None or candidate.similarity > current.similarity:
            return candidate
        return current
