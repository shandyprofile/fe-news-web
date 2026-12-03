"""Home and role-directed dashboard route."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.application.identity.principal import UserRole
from app.presentation.web.dependencies import get_web_principal

router = APIRouter()


@router.get("/", response_model=None, include_in_schema=False)
def dashboard(request: Request) -> HTMLResponse | RedirectResponse:
    """Render the foundation page when auth is unwired, or redirect by role."""
    if getattr(request.app.state, "access_token_service", None) is None:
        return request.app.state.templates.TemplateResponse(
            request=request,
            name="home/index.html",
            context={"title": "News application foundation"},
        )

    principal = get_web_principal(request)
    target = "/crawling" if principal.role is UserRole.ADMIN else "/manual-news"
    return RedirectResponse(url=target, status_code=303)
