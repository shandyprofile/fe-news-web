"""Framework-independent contracts and error types for AI operations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol


class ClassificationError(Exception):
    """Base error safe to surface to API and web callers."""


class ClassificationConfigurationError(ClassificationError):
    """Raised when LLM provider configuration or credentials are missing/invalid."""


class LLMRequestError(ClassificationError):
    """Raised when an upstream LLM call fails."""


class LLMTimeoutError(LLMRequestError):
    """Raised when an upstream LLM call times out."""


class InvalidLLMResponseError(ClassificationError):
    """Raised when an LLM response fails schema or business validation."""


class CrawlPipelineError(Exception):
    """Raised when background crawl pipeline execution fails or times out."""

    def __init__(self, message: str, *, code: str = "CRAWL_PIPELINE_ERROR") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ClassificationCategoryInput:
    """Category metadata supplied to the news classification prompt."""

    id: int
    category: str
    description: str | None = None


@dataclass(frozen=True)
class ClassificationNewsInput:
    """News item supplied to the news classification prompt."""

    id: int
    title: str
    summary: str | None = None
    content: str | None = None


@dataclass(frozen=True)
class ClassificationResultItem:
    """Validated classification output for one news item."""

    id: int
    category_id: int
    confidence: float


ProgressCallback = Callable[[str, str | None, int | None], None]


class LLMChatPort(Protocol):
    """Port for executing structured JSON chat completions."""

    def classify_json(self, *, system_prompt: str, user_prompt: str) -> dict[str, Any]: ...
