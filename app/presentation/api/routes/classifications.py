"""REST endpoint for AI-assisted news category classification."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.ai.contracts import (
    ClassificationCategoryInput,
    ClassificationConfigurationError,
    ClassificationNewsInput,
    InvalidLLMResponseError,
    LLMRequestError,
    LLMTimeoutError,
)
from app.application.ai.classify_news import ClassifyNews
from app.application.identity.principal import AuthenticatedPrincipal
from app.presentation.api.auth_dependencies import (
    require_cookie_csrf,
    require_staff_or_admin,
)

router = APIRouter(prefix="/ai", tags=["ai"])


class ClassificationCategoryItem(BaseModel):
    """Category descriptor supplied by API callers."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(ge=1)
    category: str = Field(min_length=1)
    description: str | None = None


class ClassificationNewsItem(BaseModel):
    """News item supplied for stateless classification."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(ge=1)
    title: str = Field(min_length=1)
    summary: str | None = None
    content: str | None = None


class ClassificationRequest(BaseModel):
    """Accepts either explicit news payloads or stored draft IDs."""

    model_config = ConfigDict(extra="forbid")

    news: list[ClassificationNewsItem] | None = None
    categories: list[ClassificationCategoryItem] | None = None
    news_ids: list[int] | None = None
    persist: bool = False


class ClassificationResultSchema(BaseModel):
    """Single validated classification decision."""

    id: int
    category_id: int
    confidence: float


class ClassificationResponse(BaseModel):
    """Structured AI classification response."""

    status: str = "success"
    results: list[ClassificationResultSchema]


def _classify_uc(request: Request) -> ClassifyNews:
    return request.app.state.classify_news


@router.post("/classifications", response_model=ClassificationResponse)
def classify_news_api(
    payload: ClassificationRequest,
    request: Request,
    _: Annotated[AuthenticatedPrincipal, Depends(require_staff_or_admin)],
    __: Annotated[None, Depends(require_cookie_csrf)],
) -> ClassificationResponse:
    """Classify news items into configured categories."""
    use_case = _classify_uc(request)
    try:
        if payload.news is not None:
            results = use_case.classify_payload(
                news=[
                    ClassificationNewsInput(
                        id=item.id,
                        title=item.title,
                        summary=item.summary,
                        content=item.content,
                    )
                    for item in payload.news
                ],
                categories=(
                    [
                        ClassificationCategoryInput(
                            id=cat.id,
                            category=cat.category,
                            description=cat.description,
                        )
                        for cat in payload.categories
                    ]
                    if payload.categories is not None
                    else None
                ),
            )
        else:
            results = use_case.classify_drafts(
                news_ids=payload.news_ids,
                persist=payload.persist,
            )
    except ClassificationConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LLMTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except (LLMRequestError, InvalidLLMResponseError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return ClassificationResponse(
        results=[
            ClassificationResultSchema(
                id=item.id,
                category_id=item.category_id,
                confidence=item.confidence,
            )
            for item in results
        ]
    )
