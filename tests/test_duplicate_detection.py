from __future__ import annotations

from dataclasses import dataclass

import pytest

from app.application.news.duplicate_checks import (
    CheckDuplicateNews,
    DuplicateCheckUnavailable,
    NewsCandidate,
)
from app.business.news.duplicate_detection import DuplicateNewsMatcher, text_similarity


@dataclass(frozen=True)
class Item:
    id: int | None
    title: str | None = None
    summary: str | None = None
    content: str | None = None


def test_similarity_ignores_vietnamese_accents_case_and_punctuation() -> None:
    assert text_similarity("FPT: Khai giảng!", "fpt khai giang") == 100.0


def test_matcher_reports_store_match_and_preserves_null_candidate_id() -> None:
    results = DuplicateNewsMatcher().find_duplicates(
        [Item(None, "A new article", "Short summary", "Article body")],
        [Item(12, "A new article", "Different summary", "Different body")],
    )

    assert len(results) == 1
    assert results[0].id is None
    assert results[0].is_duplicate is True
    assert results[0].duplicate_with_id == 12
    assert results[0].duplicate_with_index == 0
    assert results[0].duplicate_with_source == "newsStore"
    assert results[0].similarity == 100.0


def test_matcher_checks_batch_peers_and_ignores_self() -> None:
    matcher = DuplicateNewsMatcher()
    submitted = [Item(1, "First headline"), Item(2, "First headline")]

    results = matcher.find_duplicates(submitted, [Item(1, "First headline")])

    assert [result.is_duplicate for result in results] == [True, True]
    assert [result.duplicate_with_source for result in results] == ["listNews", "newsStore"]


def test_matcher_respects_threshold_and_returns_one_result_per_input() -> None:
    results = DuplicateNewsMatcher().find_duplicates(
        [Item(1, "Completely unrelated headline")],
        [Item(2, "Another topic")],
        threshold=100,
    )

    assert len(results) == 1
    assert results[0].is_duplicate is False
    assert results[0].similarity == 0.0


class _NewsRepository:
    def __init__(self, records: list[Item]) -> None:
        self.records = records
        self.days: int | None = None

    def list_recent(self, days_ago: int) -> list[Item]:
        self.days = days_ago
        return self.records


class _UnitOfWork:
    def __init__(self, repository: _NewsRepository, *, fail: bool = False) -> None:
        self.news = repository
        self.fail = fail

    def __enter__(self) -> _UnitOfWork:
        if self.fail:
            raise RuntimeError("database unavailable")
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        return None


def test_use_case_uses_approved_three_day_window_and_fixed_threshold() -> None:
    repository = _NewsRepository([Item(3, "FPT opens new campus")])
    use_case = CheckDuplicateNews(lambda: _UnitOfWork(repository))

    results = use_case.execute([NewsCandidate(None, "FPT opens new campus", None, None)])

    assert repository.days == 3
    assert results[0].is_duplicate is True


def test_use_case_fails_closed_when_persistence_is_unavailable() -> None:
    repository = _NewsRepository([])
    use_case = CheckDuplicateNews(lambda: _UnitOfWork(repository, fail=True))

    with pytest.raises(DuplicateCheckUnavailable):
        use_case.execute([NewsCandidate(None, "Article", None, None)])
