"""Server-rendered FE News curation and newsletter routes."""

from __future__ import annotations

from dataclasses import asdict
import json
from typing import Annotated

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from app.ai.contracts import (
    ClassificationConfigurationError,
    InvalidLLMResponseError,
    LLMRequestError,
    LLMTimeoutError,
)
from app.ai.crawl_errors import classify_llm_exception, redact_secrets
from app.application.ai.classify_news import ClassifyNews
from app.application.identity.principal import AuthenticatedPrincipal
from app.application.news.manage_news import ManageNews
from app.application.ports.repositories import (
    NewsCategoryAssignment,
    NewsletterNewsSelection,
    UpdateNewsInput,
)
from app.application.publication.manage_newsletters import ManageNewsletters
from app.application.sources.manage_sources import ManageSources
from app.application.taxonomy.manage_categories import ManageCategories
from app.infrastructure.storage.media_store import InvalidImageUpload, save_uploaded_image
from app.presentation.web.dependencies import (
    render_page,
    require_web_admin,
    verify_csrf_token,
)

router = APIRouter(prefix="/fe-news", include_in_schema=False)


class _NewsletterSelectionItem(BaseModel):
    id: int
    category_id: int | None = None
    category: str | None = None
    sort_order: int | None = None


class _CreateByNewsListRequest(BaseModel):
    newsList: list[_NewsletterSelectionItem]


class _DraftCurationItem(BaseModel):
    id: int
    category_id: int | None = None


class _SyncDraftBoardRequest(BaseModel):
    assignments: list[_DraftCurationItem] = []
    ordered_ids: list[int] = []


class _ClassifyNewsRequest(BaseModel):
    news_ids: list[int] | None = None
    crawl_job_id: str | None = None
    preserve_existing_featured: bool = False


def _classify_uc(request: Request) -> ClassifyNews:
    return request.app.state.classify_news


def _news_uc(request: Request) -> ManageNews:
    return request.app.state.manage_news


def _categories_uc(request: Request) -> ManageCategories:
    return request.app.state.manage_categories


def _newsletters_uc(request: Request) -> ManageNewsletters:
    return request.app.state.manage_newsletters


def _sources_uc(request: Request) -> ManageSources:
    return request.app.state.manage_sources


def _resolve_creator_username(request: Request, created_by: int | None) -> str:
    if created_by is None:
        return ""
    users_uc = getattr(request.app.state, "manage_users", None)
    if users_uc is None:
        return ""
    creator = users_uc.get_user(created_by)
    return creator.username if creator is not None else ""


def _parse_optional_int(raw: str) -> int | None:
    trimmed = raw.strip()
    if not trimmed:
        return None
    try:
        return int(trimmed)
    except ValueError:
        return None


def _serialize_news_item(item) -> dict[str, object]:
    payload = asdict(item.news)
    if payload.get("created_at") is not None:
        payload["created_at"] = payload["created_at"].isoformat()
    if payload.get("updated_at") is not None:
        payload["updated_at"] = payload["updated_at"].isoformat()
    if payload.get("approved_at") is not None:
        payload["approved_at"] = payload["approved_at"].isoformat()
    return payload


@router.get("/", response_class=HTMLResponse)
def fe_news_index(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """Render the FE News drag-and-drop curation board and newsletter list."""
    categories = _categories_uc(request).list_categories()
    drafts = _news_uc(request).list_drafts()
    newsletters = _newsletters_uc(request).list_newsletters()
    setting = _sources_uc(request).get_settings()
    time_schedule = str(setting.get("timeSchedule") or "15:00").strip() or "15:00"

    with request.app.state.auth_unit_of_work_factory() as uow:
        raw_draft_order = uow.settings.get("_draft_curation_order")
    draft_order_map: dict[int, int] = {}
    if raw_draft_order:
        try:
            parsed_order = json.loads(raw_draft_order)
            if isinstance(parsed_order, list):
                for pos, raw_nid in enumerate(parsed_order):
                    if isinstance(raw_nid, int) and raw_nid not in draft_order_map:
                        draft_order_map[raw_nid] = pos
        except (TypeError, ValueError):
            draft_order_map = {}

    serialized_drafts = [_serialize_news_item(item) for item in drafts]
    serialized_drafts_sorted = sorted(
        enumerate(serialized_drafts),
        key=lambda pair: (draft_order_map.get(int(pair[1]["id"]), 10**9), pair[0]),
    )
    ordered_drafts = [item for _idx, item in serialized_drafts_sorted]

    category_list_data = [
        {
            "id": cat.id,
            "category": cat.category,
            "description": cat.description or "",
            "sort_order": cat.sort_order,
            "news": [n for n in ordered_drafts if n.get("category_id") == cat.id],
        }
        for cat in categories
    ]
    uncategorized_news_data = [n for n in serialized_drafts if n.get("category_id") is None]

    return render_page(
        request,
        "news/curation/index.html",
        {
            "title": "FE News",
            "category_list_data": category_list_data,
            "uncategorized_news_data": uncategorized_news_data,
            "newsletters": newsletters,
            "time_schedule": time_schedule,
        },
        principal=principal,
    )


@router.post("/sync-draft-board")
def fe_news_sync_draft_board(
    payload: _SyncDraftBoardRequest,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> JSONResponse:
    """Persist drag-and-drop category assignments and draft card order on /fe-news."""
    verify_csrf_token(request, principal)
    if payload.assignments:
        _news_uc(request).update_draft_categories(
            [
                NewsCategoryAssignment(news_id=item.id, category_id=item.category_id)
                for item in payload.assignments
            ]
        )
    if payload.ordered_ids is not None:
        _sources_uc(request).update_settings(
            {"_draft_curation_order": json.dumps([int(nid) for nid in payload.ordered_ids])}
        )
    return JSONResponse({"success": True})


@router.post("/create-by-news-list")
def fe_news_create_newsletter(
    payload: _CreateByNewsListRequest,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> JSONResponse:
    """Create a draft newsletter from selected news items."""
    verify_csrf_token(request, principal)
    selections = [
        NewsletterNewsSelection(
            news_id=item.id,
            category=item.category,
            category_id=item.category_id,
            sort_order=item.sort_order if item.sort_order is not None else idx,
        )
        for idx, item in enumerate(payload.newsList, 1)
    ]
    newsletter = _newsletters_uc(request).create_newsletter(
        selections,
        created_by=principal.user_id,
    )
    return JSONResponse({"success": True, "newsletter_id": newsletter.id})


@router.post("/classify")
def fe_news_classify(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    payload: _ClassifyNewsRequest | None = Body(default=None),
) -> JSONResponse:
    """Auto-classify draft news items and persist category assignments."""
    verify_csrf_token(request, principal)
    crawl_job_id = payload.crawl_job_id if payload is not None else None
    requested_ids = payload.news_ids if payload is not None else None
    preserve_featured = (
        bool(payload.preserve_existing_featured)
        if payload is not None and not crawl_job_id
        else False
    )
    manage_jobs = getattr(request.app.state, "manage_crawl_jobs", None)

    if crawl_job_id and manage_jobs is not None:
        if not manage_jobs.try_start_classification(crawl_job_id):
            existing = manage_jobs.get_job(crawl_job_id)
            return JSONResponse(
                {
                    "status": "skipped",
                    "classification_status": existing.classification_status,
                    "results": existing.classification_result or [],
                }
            )
        if requested_ids is None:
            existing = manage_jobs.get_job(crawl_job_id)
            requested_ids = existing.imported_news_ids
        if not requested_ids:
            manage_jobs.mark_classification_completed(crawl_job_id, results=[])
            return JSONResponse(
                {
                    "status": "success",
                    "classification_status": "COMPLETED",
                    "results": [],
                }
            )
    elif requested_ids is not None and len(requested_ids) == 0:
        return JSONResponse(
            {
                "status": "success",
                "classification_status": None,
                "results": [],
            }
        )

    try:
        results = _classify_uc(request).classify_drafts(
            news_ids=requested_ids,
            persist=True,
            preserve_existing_featured=preserve_featured,
        )
    except ClassificationConfigurationError as exc:
        clean_err, _ = redact_secrets(str(exc))
        if crawl_job_id and manage_jobs is not None:
            manage_jobs.mark_classification_failed(
                crawl_job_id,
                error_message=clean_err,
                error_code=classify_llm_exception(exc),
            )
        return JSONResponse({"error": clean_err, "detail": clean_err}, status_code=503)
    except LLMTimeoutError as exc:
        clean_err, _ = redact_secrets(str(exc))
        if crawl_job_id and manage_jobs is not None:
            manage_jobs.mark_classification_failed(
                crawl_job_id,
                error_message=clean_err,
                error_code=classify_llm_exception(exc),
            )
        return JSONResponse({"error": clean_err, "detail": clean_err}, status_code=504)
    except (LLMRequestError, InvalidLLMResponseError) as exc:
        clean_err, _ = redact_secrets(str(exc))
        if crawl_job_id and manage_jobs is not None:
            manage_jobs.mark_classification_failed(
                crawl_job_id,
                error_message=clean_err,
                error_code=classify_llm_exception(exc),
            )
        return JSONResponse({"error": clean_err, "detail": clean_err}, status_code=502)

    serialized = [
        {
            "id": item.id,
            "category_id": item.category_id,
            "confidence": item.confidence,
        }
        for item in results
    ]
    if crawl_job_id and manage_jobs is not None:
        manage_jobs.mark_classification_completed(crawl_job_id, results=serialized)

    return JSONResponse(
        {
            "status": "success",
            "classification_status": "COMPLETED" if crawl_job_id else None,
            "results": serialized,
        }
    )


@router.get("/get-template/{newsletter_id}", response_class=HTMLResponse)
def fe_news_preview_template(
    newsletter_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """Read-only newsletter template preview (never mutates publication status on GET)."""
    detail = _newsletters_uc(request).get_newsletter_detail(newsletter_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Newsletter not found.")

    nl = detail.newsletter
    display_dt = nl.published_at or nl.created_at
    published_date_label = (
        f"ngày {display_dt.day:02d} tháng {display_dt.month:02d} năm {display_dt.year}"
        if display_dt is not None
        else ""
    )
    return render_page(
        request,
        "newsletters/template1.html",
        {
            "title": "Newsletter Template",
            "newsletter": nl,
            "groups": detail.groups,
            "uncategorized_news": detail.uncategorized_news,
            "published_date_label": published_date_label,
        },
        principal=principal,
    )


@router.post("/publish/{newsletter_id}", response_model=None)
def fe_news_publish_newsletter(
    newsletter_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> JSONResponse | RedirectResponse:
    """Explicitly publish a curated newsletter."""
    verify_csrf_token(request, principal, csrf_token)
    published = _newsletters_uc(request).publish_newsletter(
        newsletter_id,
        published_by=principal.user_id,
    )
    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in accept:
        if published is None:
            return JSONResponse({"error": "Newsletter not found."}, status_code=404)
        return JSONResponse({"success": True, "status": published.status})
    return RedirectResponse(url=f"/fe-news/get-template/{newsletter_id}", status_code=303)


@router.post("/upload-template-image")
async def fe_news_upload_template_image(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    image: UploadFile = File(...),
) -> JSONResponse:
    """Upload a temporary banner or footer image for newsletter preview/export."""
    verify_csrf_token(request, principal)
    raw_bytes = await image.read()
    try:
        image_url = save_uploaded_image(
            raw_bytes,
            upload_dir=request.app.state.settings.upload_dir,
            subfolder="newsletters",
            max_dimension=1600,
        )
    except InvalidImageUpload as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"image_url": image_url})


@router.post("/newsletter-delete/{newsletter_id}", response_class=RedirectResponse)
def fe_news_delete_newsletter(
    newsletter_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Delete a newsletter and release its articles back to draft."""
    verify_csrf_token(request, principal, csrf_token)
    _newsletters_uc(request).delete_newsletter(newsletter_id)
    return RedirectResponse(url="/fe-news", status_code=303)


@router.get("/edit-new/{news_id}", response_model=None)
def fe_news_edit_item_form(
    news_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse | RedirectResponse:
    """Render edit form for a curated news item."""
    news = _news_uc(request).get_news(news_id)
    if news is None:
        return RedirectResponse(url="/fe-news", status_code=303)
    return render_page(
        request,
        "news/admin/form.html",
        {
            "page_title": "Edit News",
            "heading": "Edit News",
            "form_action": f"/fe-news/edit-new/{news_id}",
            "submit_label": "Save Changes",
            "cancel_url": "/fe-news",
            "is_edit": True,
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
                "status": news.status or "draft",
                "created_type": (news.created_type or "manual").lower(),
                "created_by_username": _resolve_creator_username(request, news.created_by),
            },
            "error": None,
        },
        principal=principal,
    )


@router.post("/edit-new/{news_id}", response_model=None)
async def fe_news_edit_item_submit(
    news_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    title: str = Form(""),
    content: str = Form(""),
    summary: str = Form(""),
    site_id: str = Form(""),
    category_id: str = Form(""),
    source_url: str = Form(""),
    status: str = Form("draft"),
    image: UploadFile | None = File(None),
) -> HTMLResponse | RedirectResponse:
    """Save edits to a news item from the FE News board."""
    verify_csrf_token(request, principal, csrf_token)
    existing = _news_uc(request).get_news(news_id)
    if existing is None:
        return RedirectResponse(url="/fe-news", status_code=303)

    preserved_type = "crawler" if (existing.created_type or "").lower() == "crawler" else "manual"
    creator_username = _resolve_creator_username(request, existing.created_by)

    image_url = existing.image_url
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
                "news/admin/form.html",
                {
                    "page_title": "Edit News",
                    "heading": "Edit News",
                    "form_action": f"/fe-news/edit-new/{news_id}",
                    "submit_label": "Save Changes",
                    "cancel_url": "/fe-news",
                    "is_edit": True,
                    "sites": _sources_uc(request).list_sites(),
                    "category_list": _categories_uc(request).list_categories(),
                    "form_data": {
                        "title": title,
                        "summary": summary,
                        "content": content,
                        "site_id": site_id,
                        "category_id": category_id,
                        "source_url": source_url,
                        "image_url": existing.image_url or "",
                        "status": status,
                        "created_type": preserved_type,
                        "created_by_username": creator_username,
                    },
                    "error": str(exc),
                },
                principal=principal,
                status_code=400,
            )

    _news_uc(request).update_news(
        news_id,
        UpdateNewsInput(
            site_id=_parse_optional_int(site_id),
            title=title.strip(),
            summary=summary.strip() or None,
            content=content,
            category=existing.category,
            category_id=_parse_optional_int(category_id),
            tags=existing.tags,
            image_url=image_url,
            source_url=source_url.strip() or None,
            status=status or "draft",
            created_type=preserved_type,
        ),
        acting_user_id=principal.user_id,
    )
    return RedirectResponse(url="/fe-news", status_code=303)
