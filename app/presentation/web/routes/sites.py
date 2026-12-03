"""Server-rendered site configuration routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.ports.repositories import SiteInput
from app.application.sources.manage_sources import ManageSources
from app.presentation.web.dependencies import (
    render_page,
    require_web_admin,
    verify_csrf_token,
)

router = APIRouter(prefix="/setting-sites", include_in_schema=False)


def _sources_uc(request: Request) -> ManageSources:
    return request.app.state.manage_sources


@router.get("/", response_class=HTMLResponse)
def sites_index(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """List configured web and RSS sites."""
    sites = _sources_uc(request).list_sites()
    return render_page(
        request,
        "sites/index.html",
        {"title": "Sites", "sites": sites},
        principal=principal,
    )


@router.get("/create", response_class=HTMLResponse)
def sites_create_form(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """Render the add-site form."""
    return render_page(
        request,
        "sites/form.html",
        {"title": "Add Site", "site": None, "error": None},
        principal=principal,
    )


@router.post("/create", response_model=None)
def sites_create_submit(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    name: str = Form(""),
    type: str = Form("web"),
    baseUrl: str = Form(""),
    slug: str = Form(""),
    is_listing: str | None = Form(None),
    enabled: str | None = Form(None),
) -> HTMLResponse | RedirectResponse:
    """Create a new crawl source site."""
    verify_csrf_token(request, principal, csrf_token)
    site_type = type.strip().lower()
    if not name.strip() or not baseUrl.strip() or site_type not in {"web", "rss"}:
        return render_page(
            request,
            "sites/form.html",
            {
                "title": "Add Site",
                "site": None,
                "error": "Site name, valid type, and base URL are required.",
            },
            principal=principal,
            status_code=422,
        )

    _sources_uc(request).create_site(
        SiteInput(
            name=name.strip(),
            type=site_type,
            base_url=baseUrl.strip(),
            slug=slug.strip() or None,
            is_listing=is_listing is not None,
            enabled=enabled is not None,
        )
    )
    return RedirectResponse(url="/setting-sites", status_code=303)


@router.get("/edit/{site_id}", response_model=None)
def sites_edit_form(
    site_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse | RedirectResponse:
    """Render the edit-site form."""
    site = _sources_uc(request).get_site(site_id)
    if site is None:
        return RedirectResponse(url="/setting-sites", status_code=303)
    return render_page(
        request,
        "sites/form.html",
        {"title": "Edit Site", "site": site, "error": None},
        principal=principal,
    )


@router.post("/edit/{site_id}", response_model=None)
def sites_edit_submit(
    site_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    name: str = Form(""),
    type: str = Form("web"),
    baseUrl: str = Form(""),
    slug: str = Form(""),
    is_listing: str | None = Form(None),
    enabled: str | None = Form(None),
) -> HTMLResponse | RedirectResponse:
    """Update an existing crawl source site."""
    verify_csrf_token(request, principal, csrf_token)
    site_type = type.strip().lower()
    existing = _sources_uc(request).get_site(site_id)
    if existing is None:
        return RedirectResponse(url="/setting-sites", status_code=303)
    if not name.strip() or not baseUrl.strip() or site_type not in {"web", "rss"}:
        return render_page(
            request,
            "sites/form.html",
            {
                "title": "Edit Site",
                "site": existing,
                "error": "Site name, valid type, and base URL are required.",
            },
            principal=principal,
            status_code=422,
        )

    _sources_uc(request).update_site(
        site_id,
        SiteInput(
            name=name.strip(),
            type=site_type,
            base_url=baseUrl.strip(),
            slug=slug.strip() or None,
            is_listing=is_listing is not None,
            enabled=enabled is not None,
        ),
    )
    return RedirectResponse(url="/setting-sites", status_code=303)


@router.post("/toggle/{site_id}", response_class=RedirectResponse)
def sites_toggle(
    site_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Toggle a site's enabled state."""
    verify_csrf_token(request, principal, csrf_token)
    _sources_uc(request).toggle_site(site_id)
    return RedirectResponse(url="/setting-sites", status_code=303)


@router.post("/delete/{site_id}", response_class=RedirectResponse)
def sites_delete(
    site_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Delete a site configuration."""
    verify_csrf_token(request, principal, csrf_token)
    _sources_uc(request).delete_site(site_id)
    return RedirectResponse(url="/setting-sites", status_code=303)
