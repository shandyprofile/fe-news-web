"""Server-rendered category taxonomy routes."""

from __future__ import annotations

from typing import Annotated
import unicodedata

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.ports.repositories import CategoryInput
from app.application.taxonomy.manage_categories import ManageCategories
from app.business.taxonomy.entities import Category
from app.infrastructure.storage.media_store import InvalidImageUpload, save_uploaded_image
from app.presentation.web.dependencies import (
    render_page,
    require_web_admin,
    verify_csrf_token,
)

router = APIRouter(prefix="/categories-filter", include_in_schema=False)


class _CategoryOrderItem(BaseModel):
    id: int
    sort_order: int


class _ReorderRequest(BaseModel):
    categories: list[_CategoryOrderItem]


_PINNED_CATEGORY_NAMES = {"tiêu điểm", "tieu diem"}


def _is_pinned_name(raw_name: str | None) -> bool:
    normalized = unicodedata.normalize("NFC", raw_name or "").strip().casefold()
    return normalized in _PINNED_CATEGORY_NAMES


def _is_pinned_category(category: Category) -> bool:
    return category.id == 1 or _is_pinned_name(category.category)


def _categories_uc(request: Request) -> ManageCategories:
    return request.app.state.manage_categories


@router.get("/", response_class=HTMLResponse)
def categories_index(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """Render the ordered category list."""
    category_list = _categories_uc(request).list_categories()
    return render_page(
        request,
        "categories/index.html",
        {"title": "Categories Filter", "category_list": category_list},
        principal=principal,
    )


@router.get("/create", response_class=HTMLResponse)
def categories_create_form(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """Render the add-category form."""
    return render_page(
        request,
        "categories/form.html",
        {"title": "Add Category", "category": None, "error": None},
        principal=principal,
    )


@router.post("/create", response_model=None)
async def categories_create_submit(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    category: str = Form(""),
    description: str = Form(""),
    sort_order: int = Form(2),
    image: UploadFile | None = File(None),
) -> HTMLResponse | RedirectResponse:
    """Create a category with optional validated image upload."""
    verify_csrf_token(request, principal, csrf_token)
    if not category.strip():
        return render_page(
            request,
            "categories/form.html",
            {"title": "Add Category", "category": None, "error": "Category is required."},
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
                subfolder="categories",
                max_dimension=300,
            )
        except InvalidImageUpload as exc:
            return render_page(
                request,
                "categories/form.html",
                {"title": "Add Category", "category": None, "error": str(exc)},
                principal=principal,
                status_code=400,
            )

    _categories_uc(request).create_category(
        CategoryInput(
            category=category.strip(),
            image_url=image_url,
            description=description.strip() or None,
            sort_order=max(2, sort_order),
        )
    )
    return RedirectResponse(url="/categories-filter", status_code=303)


@router.get("/edit/{category_id}", response_model=None)
def categories_edit_form(
    category_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse | RedirectResponse:
    """Render the edit-category form."""
    item = _categories_uc(request).get_category(category_id)
    if item is None:
        return RedirectResponse(url="/categories-filter", status_code=303)
    return render_page(
        request,
        "categories/form.html",
        {"title": "Edit Category", "category": item, "error": None},
        principal=principal,
    )


@router.post("/edit/{category_id}", response_model=None)
async def categories_edit_submit(
    category_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    category: str = Form(""),
    description: str = Form(""),
    sort_order: int = Form(1),
    image: UploadFile | None = File(None),
) -> HTMLResponse | RedirectResponse:
    """Update a category, keeping the existing image when no new file is uploaded."""
    verify_csrf_token(request, principal, csrf_token)
    existing = _categories_uc(request).get_category(category_id)
    if existing is None:
        return RedirectResponse(url="/categories-filter", status_code=303)
    if not category.strip():
        return render_page(
            request,
            "categories/form.html",
            {"title": "Edit Category", "category": existing, "error": "Category is required."},
            principal=principal,
            status_code=422,
        )

    is_pinned = _is_pinned_category(existing)
    if not is_pinned and sort_order < 2:
        return render_page(
            request,
            "categories/form.html",
            {
                "title": "Edit Category",
                "category": existing,
                "error": "Sort Order must be 2 or greater.",
            },
            principal=principal,
            status_code=422,
        )
    resolved_sort_order = 1 if is_pinned else sort_order

    image_url = existing.image_url
    if image is not None and image.filename:
        raw_bytes = await image.read()
        try:
            image_url = save_uploaded_image(
                raw_bytes,
                upload_dir=request.app.state.settings.upload_dir,
                subfolder="categories",
                max_dimension=300,
            )
        except InvalidImageUpload as exc:
            return render_page(
                request,
                "categories/form.html",
                {"title": "Edit Category", "category": existing, "error": str(exc)},
                principal=principal,
                status_code=400,
            )

    _categories_uc(request).update_category(
        category_id,
        CategoryInput(
            category=category.strip(),
            image_url=image_url,
            description=description.strip() or None,
            sort_order=resolved_sort_order,
        ),
    )
    return RedirectResponse(url="/categories-filter", status_code=303)


@router.post("/delete/{category_id}", response_class=RedirectResponse)
def categories_delete(
    category_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Delete a category (refusing deletion of Category 1 / Tiêu điểm)."""
    verify_csrf_token(request, principal, csrf_token)
    existing = _categories_uc(request).get_category(category_id)
    if existing is not None and not _is_pinned_category(existing):
        _categories_uc(request).delete_category(category_id)
    return RedirectResponse(url="/categories-filter", status_code=303)


@router.post("/reorder")
def categories_reorder(
    payload: _ReorderRequest,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> JSONResponse:
    """Persist category sort order while keeping Category 1 (Tiêu điểm) pinned at 1."""
    verify_csrf_token(request, principal)
    uc = _categories_uc(request)
    existing_map = {cat.id: cat for cat in uc.list_categories()}
    pinned_ids = {
        cid for cid, cat in existing_map.items() if _is_pinned_name(cat.category) or (cid == 1 and len(existing_map) > 1)
    }

    orders: list[tuple[int, int]] = []
    next_non_pinned = 2
    for item in sorted(payload.categories, key=lambda entry: entry.sort_order):
        if item.id in pinned_ids:
            orders.append((item.id, 1))
        elif pinned_ids:
            orders.append((item.id, max(2, next_non_pinned)))
            next_non_pinned += 1
        else:
            orders.append((item.id, max(2, item.sort_order)))
    uc.reorder_categories(orders)
    return JSONResponse({"success": True, "message": "Categories reordered successfully"})
