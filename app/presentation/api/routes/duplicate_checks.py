"""REST boundary for deterministic duplicate-news checks."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.news.duplicate_checks import (
    CheckDuplicateNews,
    DuplicateCheckUnavailable,
    NewsCandidate,
)
from app.presentation.api.auth_dependencies import require_staff_or_admin

router = APIRouter(tags=["news"])


class DuplicateCandidateRequest(BaseModel):
    """Submitted article values; no article body is echoed by the response."""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    title: str | None = None
    summary: str | None = None
    content: str | None = None


class DuplicateChecksRequest(BaseModel):
    """Canonical request for comparing items with stored and batch news."""

    model_config = ConfigDict(extra="forbid")

    items: list[DuplicateCandidateRequest] = Field(min_length=1)
    threshold: Literal[70] = 70


class DuplicateResultResponse(BaseModel):
    """Compatible match metadata without returning submitted article text."""

    id: int | None
    is_duplicate: bool
    duplicate_with_id: int | None
    duplicate_with_index: int | None
    duplicate_with_source: Literal["newsStore", "listNews"] | None
    similarity: float = Field(ge=0, le=100)


class DuplicateChecksResponse(BaseModel):
    """One decision per submitted item."""

    results: list[DuplicateResultResponse]


def get_duplicate_check_use_case(request: Request) -> CheckDuplicateNews:
    """Resolve the duplicate-check use case from application wiring."""
    use_case = getattr(request.app.state, "check_duplicate_news", None)
    if not callable(getattr(use_case, "execute", None)):
        raise HTTPException(status_code=503, detail="Duplicate checking is unavailable.")
    return use_case


@router.post(
    "/news/duplicate-checks",
    response_model=DuplicateChecksResponse,
)
def check_for_duplicates(
    payload: DuplicateChecksRequest,
    request: Request,
    _principal: Annotated[
        AuthenticatedPrincipal,
        Depends(require_staff_or_admin),
    ],
) -> DuplicateChecksResponse:
    """Compare request items against recent database news and one another."""
    use_case = get_duplicate_check_use_case(request)
    try:
        results = use_case.execute(
            [
                NewsCandidate(
                    id=item.id,
                    title=item.title,
                    summary=item.summary,
                    content=item.content,
                )
                for item in payload.items
            ]
        )
    except DuplicateCheckUnavailable as error:
        raise HTTPException(
            status_code=503,
            detail="Duplicate checking is unavailable.",
        ) from error

    return DuplicateChecksResponse(
        results=[
            DuplicateResultResponse(
                id=result.id,
                is_duplicate=result.is_duplicate,
                duplicate_with_id=result.duplicate_with_id,
                duplicate_with_index=result.duplicate_with_index,
                duplicate_with_source=result.duplicate_with_source,
                similarity=result.similarity,
            )
            for result in results
        ]
    )
