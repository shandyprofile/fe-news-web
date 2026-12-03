"""Server-rendered crawling dashboard and schedule-setting routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.sources.manage_sources import ManageSources
from app.presentation.web.dependencies import (
    render_page,
    require_web_admin,
    verify_csrf_token,
)

router = APIRouter(prefix="/crawling", include_in_schema=False)


def _sources_uc(request: Request) -> ManageSources:
    return request.app.state.manage_sources


@router.get("/", response_class=HTMLResponse)
def crawling_index(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
) -> HTMLResponse:
    """Render the crawling dashboard and schedule settings form."""
    setting = _sources_uc(request).get_settings()
    return render_page(
        request,
        "crawling/index.html",
        {"title": "Crawling", "setting": setting, "error": None, "success": None},
        principal=principal,
    )


@router.post("/save-setting", response_class=RedirectResponse)
def crawling_save_setting(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    timeSchedule: str = Form(""),
) -> RedirectResponse:
    """Persist crawl schedule settings and reload the in-process daily scheduler."""
    verify_csrf_token(request, principal, csrf_token)
    cleaned = timeSchedule.strip()
    _sources_uc(request).update_settings({"timeSchedule": cleaned})
    worker = getattr(request.app.state, "crawl_job_worker", None)
    if worker is not None:
        worker.update_schedule(cleaned)
    return RedirectResponse(url="/crawling", status_code=303)
