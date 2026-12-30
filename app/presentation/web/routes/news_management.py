"""Server-rendered global news administration routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.news.manage_news import ManageNews
from app.application.ports.repositories import CreateNewsInput, UpdateNewsInput
from app.application.sources.manage_sources import ManageSources
from app.application.taxonomy.manage_categories import ManageCategories
from app.infrastructure.storage.media_store import InvalidImageUpload, save_uploaded_image
from app.presentation.web.dependencies import (
    render_page,
    require_web_admin,
    verify_csrf_token,
)

router = APIRouter(prefix="/news-management", include_in_schema=False)


def _news_uc(request: Request) -> ManageNews:
    return request.app.state.manage_news


def _sources_uc(request: Request) -> ManageSources:
    return request.app.state.manage_sources


def _categories_uc(request: Request) -> ManageCategories:
    return request.app.state.manage_categories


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


@router.get("/", response_class=HTMLResponse)
def news_management_index(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    page: int = 1,
    limit: int = 10,
    search: str = "",
) -> HTMLResponse:
    """Render paged global news list for administrators."""
    paged = _news_uc(request).list_news(page=max(1, page), limit=max(1, limit), search=search)
    return render_page(
        request,
        "news/admin/index.html",
        {"title": "News Management", "paged": paged},
        principal=principal,
    )


@router.get("/create", response_class=HTMLResponse)
def news_management_create_form(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """Render admin create-news form."""
    return render_page(
        request,
        "news/admin/form.html",
        {
            "page_title": "Add News",
            "heading": "News Information",
            "subtitle": "Create a manual news article.",
            "form_action": "/news-management/create",
            "submit_label": "Create News",
            "cancel_url": "/news-management",
            "is_edit": False,
            "sites": _sources_uc(request).list_sites(),
            "category_list": _categories_uc(request).list_categories(),
            "form_data": {},
            "error": None,
        },
        principal=principal,
    )


@router.post("/create", response_model=None)
async def news_management_create_submit(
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
    """Create a news record as administrator."""
    verify_csrf_token(request, principal, csrf_token)
    form_snapshot: dict[str, object] = {
        "title": title,
        "content": content,
        "summary": summary,
        "site_id": site_id,
        "category_id": category_id,
        "source_url": source_url,
        "status": status,
    }
    if not title.strip() or not content.strip():
        return render_page(
            request,
            "news/admin/form.html",
            {
                "page_title": "Add News",
                "heading": "News Information",
                "form_action": "/news-management/create",
                "submit_label": "Create News",
                "cancel_url": "/news-management",
                "is_edit": False,
                "sites": _sources_uc(request).list_sites(),
                "category_list": _categories_uc(request).list_categories(),
                "form_data": form_snapshot,
                "error": "Title and content are required.",
            },
            principal=principal,
            status_code=422,
        )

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
                "news/admin/form.html",
                {
                    "page_title": "Add News",
                    "heading": "News Information",
                    "form_action": "/news-management/create",
                    "submit_label": "Create News",
                    "cancel_url": "/news-management",
                    "is_edit": False,
                    "sites": _sources_uc(request).list_sites(),
                    "category_list": _categories_uc(request).list_categories(),
                    "form_data": form_snapshot,
                    "error": str(exc),
                },
                principal=principal,
                status_code=400,
            )

    _news_uc(request).create_news(
        CreateNewsInput(
            site_id=_parse_optional_int(site_id),
            title=title.strip(),
            summary=summary.strip() or None,
            content=content,
            category_id=_parse_optional_int(category_id),
            source_url=source_url.strip() or None,
            image_url=image_url,
            status=status or "draft",
            created_type="manual",
        ),
        acting_user_id=principal.user_id,
    )
    return RedirectResponse(url="/news-management", status_code=303)


@router.get("/edit/{news_id}", response_model=None)
def news_management_edit_form(
    news_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse | RedirectResponse:
    """Render admin edit-news form."""
    news = _news_uc(request).get_news(news_id)
    if news is None:
        return RedirectResponse(url="/news-management", status_code=303)
    return render_page(
        request,
        "news/admin/form.html",
        {
            "page_title": "Edit News",
            "heading": "Edit News",
            "form_action": f"/news-management/edit/{news_id}",
            "submit_label": "Save Changes",
            "cancel_url": "/news-management",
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


@router.post("/edit/{news_id}", response_model=None)
async def news_management_edit_submit(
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
    """Persist administrator edits to a news article."""
    verify_csrf_token(request, principal, csrf_token)
    existing = _news_uc(request).get_news(news_id)
    if existing is None:
        return RedirectResponse(url="/news-management", status_code=303)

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
                    "form_action": f"/news-management/edit/{news_id}",
                    "submit_label": "Save Changes",
                    "cancel_url": "/news-management",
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
    return RedirectResponse(url="/news-management", status_code=303)


@router.post("/delete/{news_id}", response_class=RedirectResponse)
def news_management_delete(
    news_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Delete a news article."""
    verify_csrf_token(request, principal, csrf_token)
    _news_uc(request).delete_news(news_id)
    return RedirectResponse(url="/news-management", status_code=303)
