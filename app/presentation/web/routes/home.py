"""Home and role-directed dashboard route."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app.application.identity.principal import UserRole
from app.presentation.web.dependencies import get_web_principal

router = APIRouter()


@router.get("/", response_model=None, include_in_schema=False)
def dashboard(request: Request) -> RedirectResponse:
    """Redirect unauthenticated visitors to login, or authenticated users by role."""
    if getattr(request.app.state, "access_token_service", None) is None:
        return RedirectResponse(url="/login", status_code=303)

    principal = get_web_principal(request)
    target = "/crawling" if principal.role is UserRole.ADMIN else "/manual-news"
    return RedirectResponse(url=target, status_code=303)
