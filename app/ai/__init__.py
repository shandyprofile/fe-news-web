"""Framework-independent AI contracts, classification, and pipeline interfaces."""

from .classification import (
    NewsClassificationService,
    build_classification_prompt,
    prepare_news_for_prompt,
    validate_classification_result,
)
from .contracts import (
    ClassificationCategoryInput,
    ClassificationConfigurationError,
    ClassificationError,
    ClassificationNewsInput,
    ClassificationResultItem,
    CrawlPipelineError,
    InvalidLLMResponseError,
    LLMChatPort,
    LLMRequestError,
    LLMTimeoutError,
    ProgressCallback,
)
from .pipeline import ProcessingPipeline

__all__ = [
    "ClassificationCategoryInput",
    "ClassificationConfigurationError",
    "ClassificationError",
    "ClassificationNewsInput",
    "ClassificationResultItem",
    "CrawlPipelineError",
    "InvalidLLMResponseError",
    "LLMChatPort",
    "LLMRequestError",
    "LLMTimeoutError",
    "NewsClassificationService",
    "ProcessingPipeline",
    "ProgressCallback",
    "build_classification_prompt",
    "prepare_news_for_prompt",
    "validate_classification_result",
]
