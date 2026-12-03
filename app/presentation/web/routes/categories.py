"""Server-rendered category taxonomy routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.ports.repositories import CategoryInput
from app.application.taxonomy.manage_categories import ManageCategories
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
    sort_order: int = Form(0),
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
            sort_order=max(0, sort_order),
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
    sort_order: int = Form(0),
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
            sort_order=max(0, sort_order),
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
    """Delete a category."""
    verify_csrf_token(request, principal, csrf_token)
    _categories_uc(request).delete_category(category_id)
    return RedirectResponse(url="/categories-filter", status_code=303)


@router.post("/reorder")
def categories_reorder(
    payload: _ReorderRequest,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> JSONResponse:
    """Persist category sort order from the drag-and-drop FE News board."""
    verify_csrf_token(request, principal)
    orders = [(item.id, item.sort_order) for item in payload.categories]
    _categories_uc(request).reorder_categories(orders)
    return JSONResponse({"success": True, "message": "Categories reordered successfully"})
