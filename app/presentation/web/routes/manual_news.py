"""Server-rendered manual news routes for staff and admin authors."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from app.ai.contracts import (
    ClassificationConfigurationError,
    InvalidLLMResponseError,
    LLMRequestError,
    LLMTimeoutError,
)
from app.ai.crawl_errors import redact_secrets
from app.application.ai.classify_news import ClassifyNews
from app.application.identity.principal import AuthenticatedPrincipal
from app.application.news.duplicate_checks import DuplicateCheckUnavailable
from app.application.news.manage_news import (
    DuplicateNewsDetected,
    ManageNews,
    NewsValidationError,
)
from app.application.ports.repositories import CreateNewsInput, UpdateManualDraftInput
from app.application.sources.manage_sources import ManageSources
from app.application.taxonomy.manage_categories import ManageCategories
from app.infrastructure.storage.media_store import InvalidImageUpload, save_uploaded_image
from app.presentation.web.dependencies import (
    render_page,
    require_web_staff_or_admin,
    verify_csrf_token,
)

router = APIRouter(prefix="/manual-news", include_in_schema=False)


def _news_uc(request: Request) -> ManageNews:
    return request.app.state.manage_news


def _sources_uc(request: Request) -> ManageSources:
    return request.app.state.manage_sources


def _categories_uc(request: Request) -> ManageCategories:
    return request.app.state.manage_categories


def _classify_uc(request: Request) -> ClassifyNews:
    return request.app.state.classify_news


class _ManualClassifyRequest(BaseModel):
    title: str
    summary: str = ""
    content: str = ""
    news_id: int | None = None


def _parse_optional_int(raw: str) -> int | None:
    trimmed = raw.strip()
    if not trimmed:
        return None
    try:
        return int(trimmed)
    except ValueError:
        return None


def _render_index(
    request: Request,
    principal: AuthenticatedPrincipal,
    *,
    page: int = 1,
    limit: int = 10,
    search: str = "",
    form_data: dict[str, object] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    paged = _news_uc(request).list_manual_news(
        principal.user_id,
        page=max(1, page),
        limit=max(1, limit),
        search=search,
    )
    sites = _sources_uc(request).list_sites()
    category_list = _categories_uc(request).list_categories()
    return render_page(
        request,
        "news/manual/index.html",
        {
            "title": "Manual News",
            "paged": paged,
            "sites": sites,
            "category_list": category_list,
            "form_data": form_data or {},
            "error": error,
        },
        principal=principal,
        status_code=status_code,
    )


@router.get("/", response_class=HTMLResponse)
def manual_news_index(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_staff_or_admin)],
    page: int = 1,
    limit: int = 10,
    search: str = "",
) -> HTMLResponse:
    """Render the current user's manual news creation form and paged list."""
    return _render_index(request, principal, page=page, limit=limit, search=search)


@router.post("/create", response_model=None)
async def manual_news_create(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_staff_or_admin)],
    csrf_token: str = Form(""),
    title: str = Form(""),
    content: str = Form(""),
    summary: str = Form(""),
    site_id: str = Form(""),
    category_id: str = Form(""),
    source_url: str = Form(""),
    image: UploadFile | None = File(None),
) -> HTMLResponse | RedirectResponse:
    """Create a manual draft after fail-closed duplicate checking."""
    verify_csrf_token(request, principal, csrf_token)
    form_snapshot: dict[str, object] = {
        "title": title,
        "content": content,
        "summary": summary,
        "site_id": site_id,
        "category_id": category_id,
        "source_url": source_url,
    }

    image_url: str | None = None
    if image is not None and image.filename:
        raw_bytes = await image.read()
        try:
            image_url = save_uploaded_image(
                raw_bytes,
                upload_dir=request.app.state.settings.upload_dir,
                subfolder="news",
            )
        except InvalidImageUpload as exc:
            return _render_index(
                request, principal, form_data=form_snapshot, error=str(exc), status_code=400
            )

    try:
        _news_uc(request).create_manual_draft(
            CreateNewsInput(
                site_id=_parse_optional_int(site_id),
                title=title.strip(),
                summary=summary.strip() or None,
                content=content,
                category_id=_parse_optional_int(category_id),
                source_url=source_url.strip() or None,
                image_url=image_url,
            ),
            author_id=principal.user_id,
        )
    except (NewsValidationError, DuplicateNewsDetected, DuplicateCheckUnavailable) as exc:
        return _render_index(
            request, principal, form_data=form_snapshot, error=str(exc), status_code=400
        )

    return RedirectResponse(url="/manual-news", status_code=303)


@router.get("/edit/{news_id}", response_model=None)
def manual_news_edit_form(
    news_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_staff_or_admin)],
) -> HTMLResponse | RedirectResponse:
    """Render the edit form only for the author's own draft."""
    news = _news_uc(request).get_news(news_id)
    if (
        news is None
        or news.created_by != principal.user_id
        or news.status != "draft"
        or news.created_type != "manual"
    ):
        return RedirectResponse(url="/manual-news", status_code=303)

    return render_page(
        request,
        "news/manual/edit.html",
        {
            "title": "Edit Manual News",
            "news": news,
            "sites": _sources_uc(request).list_sites(),
            "category_list": _categories_uc(request).list_categories(),
            "form_data": {
                "title": news.title,
                "summary": news.summary or "",
                "content": news.content,
                "site_id": news.site_id,
                "category_id": news.category_id,
                "source_url": news.source_url or "",
                "image_url": news.image_url or "",
            },
            "error": None,
        },
        principal=principal,
    )


@router.post("/edit/{news_id}", response_model=None)
async def manual_news_edit_submit(
    news_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_staff_or_admin)],
    csrf_token: str = Form(""),
    title: str = Form(""),
    content: str = Form(""),
    summary: str = Form(""),
    site_id: str = Form(""),
    category_id: str = Form(""),
    source_url: str = Form(""),
    image: UploadFile | None = File(None),
) -> HTMLResponse | RedirectResponse:
    """Persist owner-scoped manual draft updates (fixing legacy incomplete handler)."""
    verify_csrf_token(request, principal, csrf_token)
    existing = _news_uc(request).get_news(news_id)
    if (
        existing is None
        or existing.created_by != principal.user_id
        or existing.status != "draft"
        or existing.created_type != "manual"
    ):
        return RedirectResponse(url="/manual-news", status_code=303)

    form_snapshot: dict[str, object] = {
        "title": title,
        "content": content,
        "summary": summary,
        "site_id": site_id,
        "category_id": category_id,
        "source_url": source_url,
        "image_url": existing.image_url or "",
    }

    image_url: str | None = None
    if image is not None and image.filename:
        raw_bytes = await image.read()
        try:
            image_url = save_uploaded_image(
                raw_bytes,
                upload_dir=request.app.state.settings.upload_dir,
                subfolder="news",
            )
        except InvalidImageUpload as exc:
            return render_page(
                request,
                "news/manual/edit.html",
                {
                    "title": "Edit Manual News",
                    "news": existing,
                    "sites": _sources_uc(request).list_sites(),
                    "category_list": _categories_uc(request).list_categories(),
                    "form_data": form_snapshot,
                    "error": str(exc),
                },
                principal=principal,
                status_code=400,
            )

    try:
        _news_uc(request).update_manual_draft(
            news_id,
            principal.user_id,
            UpdateManualDraftInput(
                title=title.strip(),
                summary=summary.strip() or None,
                content=content,
                site_id=_parse_optional_int(site_id),
                category_id=_parse_optional_int(category_id),
                source_url=source_url.strip() or None,
                image_url=image_url,
            ),
        )
    except (NewsValidationError, DuplicateNewsDetected, DuplicateCheckUnavailable) as exc:
        return render_page(
            request,
            "news/manual/edit.html",
            {
                "title": "Edit Manual News",
                "news": existing,
                "sites": _sources_uc(request).list_sites(),
                "category_list": _categories_uc(request).list_categories(),
                "form_data": form_snapshot,
                "error": str(exc),
            },
            principal=principal,
            status_code=400,
        )

    return RedirectResponse(url="/manual-news", status_code=303)


@router.post("/get-classify")
def manual_news_get_classify(
    payload: _ManualClassifyRequest,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_staff_or_admin)],
) -> JSONResponse:
    """Auto-classify a manual draft payload using the configured AI service."""
    verify_csrf_token(request, principal)
    if not payload.title.strip():
        msg = "Title is required for classification."
        return JSONResponse({"error": msg, "detail": msg}, status_code=400)
    try:
        result = _classify_uc(request).classify_manual_draft(
            title=payload.title.strip(),
            summary=payload.summary.strip(),
            content=payload.content,
            exclude_news_id=payload.news_id,
        )
    except ClassificationConfigurationError as exc:
        clean_err, _ = redact_secrets(str(exc))
        return JSONResponse({"error": clean_err, "detail": clean_err}, status_code=503)
    except LLMTimeoutError as exc:
        clean_err, _ = redact_secrets(str(exc))
        return JSONResponse({"error": clean_err, "detail": clean_err}, status_code=504)
    except (LLMRequestError, InvalidLLMResponseError) as exc:
        clean_err, _ = redact_secrets(str(exc))
        return JSONResponse({"error": clean_err, "detail": clean_err}, status_code=502)

    return JSONResponse(
        {
            "status": "success",
            "category_id": result.category_id,
            "category": result.category,
            "confidence": result.confidence,
        }
    )


@router.post("/delete/{news_id}", response_class=RedirectResponse)
def manual_news_delete(
    news_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_staff_or_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Delete only the author's own manual draft."""
    verify_csrf_token(request, principal, csrf_token)
    _news_uc(request).delete_manual_draft(news_id, principal.user_id)
    return RedirectResponse(url="/manual-news", status_code=303)
