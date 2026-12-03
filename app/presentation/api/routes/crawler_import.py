"""REST endpoint for importing approved crawler output as draft news."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.news.duplicate_checks import DuplicateCheckUnavailable
from app.application.news.manage_news import ManageNews
from app.application.ports.repositories import CreateNewsInput
from app.presentation.api.auth_dependencies import require_admin_cookie_csrf

router = APIRouter(prefix="/news", tags=["news"])


class CrawlerArticleRequest(BaseModel):
    """Fields accepted from the legacy crawl-result mapping."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    content: str = Field(min_length=1)
    summary: str | None = None
    site_id: int | None = None
    # The legacy browser sends a classifier label, but NewsModel.create did not
    # persist it. Keep accepting it at the boundary without changing that rule.
    category: str | None = None
    category_id: int | None = None
    tags: str | None = None
    image_url: str | None = None
    source_url: str | None = None


class CrawlerImportRequest(BaseModel):
    """Mapped crawler results to duplicate-check and persist atomically."""

    model_config = ConfigDict(extra="forbid")

    items: list[CrawlerArticleRequest]
    crawl_job_id: str | None = None


class CrawlerImportResponse(BaseModel):
    """Safe import summary without echoing article contents."""

    success: bool
    total: int
    created_ids: list[int]
    skipped_duplicates: int
    message: str | None = None


def get_manage_news(request: Request) -> ManageNews:
    """Resolve the configured news use case from the composition root."""
    use_case = getattr(request.app.state, "manage_news", None)
    if not callable(getattr(use_case, "import_crawler_drafts", None)):
        raise HTTPException(status_code=503, detail="News import is unavailable.")
    return use_case


@router.post("/crawler-import", response_model=CrawlerImportResponse)
def import_crawler_news(
    payload: CrawlerImportRequest,
    request: Request,
    use_case: Annotated[ManageNews, Depends(get_manage_news)],
    principal: Annotated[
        AuthenticatedPrincipal,
        Depends(require_admin_cookie_csrf),
    ],
) -> CrawlerImportResponse:
    """Filter duplicates and persist the remaining items as crawler drafts."""
    if not payload.items:
        return CrawlerImportResponse(
            success=False,
            total=0,
            created_ids=[],
            skipped_duplicates=0,
            message="No news.",
        )

    # The legacy controller passed the crawler's `category` text to its model,
    # but the model INSERT only persisted category_id. Preserve that behavior;
    # do not silently reinterpret text labels as taxonomy relationships.
    inputs = [
        CreateNewsInput(
            title=item.title,
            content=item.content,
            summary=item.summary,
            site_id=item.site_id,
            category=None,
            category_id=item.category_id,
            tags=item.tags,
            image_url=item.image_url,
            source_url=item.source_url,
            status="draft",
            created_type="crawler",
            created_by=principal.user_id,
        )
        for item in payload.items
    ]
    try:
        result = use_case.import_crawler_drafts(
            inputs,
            created_by=principal.user_id,
        )
    except DuplicateCheckUnavailable as error:
        raise HTTPException(
            status_code=503,
            detail="News import is unavailable because duplicate checking failed.",
        ) from error

    created_ids = [news.id for news in result.created_news]
    if payload.crawl_job_id:
        manage_jobs = getattr(request.app.state, "manage_crawl_jobs", None)
        if manage_jobs is not None:
            manage_jobs.record_import_result(
                payload.crawl_job_id,
                imported_news_ids=created_ids,
            )
    return CrawlerImportResponse(
        success=bool(created_ids),
        total=len(created_ids),
        created_ids=created_ids,
        skipped_duplicates=len(result.skipped_duplicates),
        message=None if created_ids else "No news to create.",
    )
