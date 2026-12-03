"""Server-rendered login and logout routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.application.identity.authenticate_account import AuthenticateAccount
from app.application.identity.password_authentication import AuthenticationStatus
from app.application.identity.principal import AuthenticatedPrincipal, UserRole
from app.infrastructure.security.jwt_access_tokens import JwtAccessTokenService
from app.presentation.web.dependencies import (
    get_web_principal,
    render_page,
    verify_csrf_token,
)

router = APIRouter()


@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request) -> HTMLResponse:
    """Render the server-side login form."""
    return render_page(request, "auth/login.html", {"title": "Login", "error": None})


@router.post("/login", response_model=None, include_in_schema=False)
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
) -> HTMLResponse | RedirectResponse:
    """Authenticate form credentials, set HTTP-only cookies, and redirect by role."""
    authenticator = getattr(request.app.state, "authenticate_account", None)
    token_service = getattr(request.app.state, "access_token_service", None)
    if not isinstance(authenticator, AuthenticateAccount) or not isinstance(
        token_service, JwtAccessTokenService
    ):
        return render_page(
            request,
            "auth/login.html",
            {"title": "Login", "error": "Authentication is unavailable."},
            status_code=503,
        )

    result = authenticator.execute(username.strip(), password)
    if (
        result.status is not AuthenticationStatus.AUTHENTICATED
        or result.user_id is None
        or result.role is None
    ):
        return render_page(
            request,
            "auth/login.html",
            {"title": "Login", "error": "Invalid username or password."},
            status_code=401,
        )

    issued = token_service.issue(user_id=result.user_id, role=result.role)
    configuration = token_service.configuration
    target_url = "/crawling" if result.role == UserRole.ADMIN.value else "/manual-news"
    redirect = RedirectResponse(url=target_url, status_code=303)
    redirect.headers["Cache-Control"] = "no-store"
    redirect.set_cookie(
        key=configuration.access_cookie_name,
        value=issued.access_token,
        max_age=issued.expires_in,
        httponly=True,
        secure=configuration.secure_cookies,
        samesite="lax",
        path="/",
    )
    redirect.set_cookie(
        key=configuration.csrf_cookie_name,
        value=issued.csrf_token,
        max_age=issued.expires_in,
        httponly=False,
        secure=configuration.secure_cookies,
        samesite="lax",
        path="/",
    )
    return redirect


@router.post("/logout", response_model=None, include_in_schema=False)
def logout_submit(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_web_principal)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Clear browser session cookies after verifying the form CSRF token."""
    verify_csrf_token(request, principal, csrf_token)
    token_service: JwtAccessTokenService = request.app.state.access_token_service
    configuration = token_service.configuration
    redirect = RedirectResponse(url="/login", status_code=303)
    redirect.delete_cookie(
        key=configuration.access_cookie_name,
        path="/",
        secure=configuration.secure_cookies,
        httponly=True,
        samesite="lax",
    )
    redirect.delete_cookie(
        key=configuration.csrf_cookie_name,
        path="/",
        secure=configuration.secure_cookies,
        httponly=False,
        samesite="lax",
    )
    return redirect
