"""Server-rendered authentication, role, CSRF, and view-helper dependencies."""

from __future__ import annotations

import hmac
import re
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from app.application.identity.principal import (
    AuthenticatedPrincipal,
    AuthenticationMethod,
    UserRole,
)
from app.application.unit_of_work import UnitOfWork
from app.infrastructure.security.jwt_access_tokens import (
    InvalidAccessToken,
    JwtAccessTokenService,
)

_PASSWORD_LOWER = re.compile(r"[a-z]")
_PASSWORD_UPPER = re.compile(r"[A-Z]")
_PASSWORD_DIGIT = re.compile(r"\d")
_PASSWORD_SPECIAL = re.compile(r"[^a-zA-Z0-9]")


class WebRedirectException(Exception):
    """Triggers a 303 browser redirect from a web route dependency."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


def validate_password_policy(password: str) -> str | None:
    """Return an error message when password fails legacy complexity rules."""
    if not password:
        return "Password is required."
    errors: list[str] = []
    if len(password) < 8:
        errors.append("at least 8 characters")
    if not _PASSWORD_LOWER.search(password):
        errors.append("at least 1 lowercase letter")
    if not _PASSWORD_UPPER.search(password):
        errors.append("at least 1 uppercase letter")
    if not _PASSWORD_DIGIT.search(password):
        errors.append("at least 1 digit")
    if not _PASSWORD_SPECIAL.search(password):
        errors.append("at least 1 special character")
    if errors:
        return f"Password must contain {', '.join(errors)}."
    return None


def get_web_principal(request: Request) -> AuthenticatedPrincipal:
    """Resolve authenticated browser principal from HTTP-only cookie or redirect to login."""
    token_service = getattr(request.app.state, "access_token_service", None)
    unit_of_work_factory: Callable[[], UnitOfWork] | None = getattr(
        request.app.state, "auth_unit_of_work_factory", None
    )
    if not isinstance(token_service, JwtAccessTokenService) or not callable(
        unit_of_work_factory
    ):
        raise HTTPException(status_code=503, detail="Authentication is unavailable.")

    encoded_token = request.cookies.get(token_service.configuration.access_cookie_name, "")
    if not encoded_token:
        raise WebRedirectException("/login")

    try:
        claims = token_service.decode(encoded_token)
    except InvalidAccessToken as exc:
        raise WebRedirectException("/login") from exc

    with unit_of_work_factory() as uow:
        user = uow.users.get_by_id(claims.user_id)
        if (
            user is None
            or not user.enabled
            or user.role not in {UserRole.ADMIN.value, UserRole.STAFF.value}
        ):
            raise WebRedirectException("/login")
        return AuthenticatedPrincipal(
            user_id=user.id,
            username=user.username,
            role=UserRole(user.role),
            authentication_method=AuthenticationMethod.COOKIE,
            csrf_claim=claims.csrf_token,
        )


def require_web_staff_or_admin(
    principal: Annotated[AuthenticatedPrincipal, Depends(get_web_principal)],
) -> AuthenticatedPrincipal:
    """Allow authenticated staff or admin users."""
    return principal


def require_web_admin(
    principal: Annotated[AuthenticatedPrincipal, Depends(get_web_principal)],
) -> AuthenticatedPrincipal:
    """Restrict admin-only pages; redirect staff users to ``/manual-news``."""
    if principal.role is not UserRole.ADMIN:
        raise WebRedirectException("/manual-news")
    return principal


def verify_csrf_token(
    request: Request,
    principal: AuthenticatedPrincipal,
    submitted_token: str | None = None,
) -> None:
    """Verify CSRF token from header or form field against cookie and JWT claim."""
    token_service: JwtAccessTokenService = request.app.state.access_token_service
    cookie_value = request.cookies.get(token_service.configuration.csrf_cookie_name, "")
    candidate = request.headers.get("x-csrf-token") or submitted_token or ""
    if not cookie_value or not candidate:
        raise HTTPException(status_code=403, detail="CSRF validation failed.")
    if not (
        hmac.compare_digest(cookie_value, candidate)
        and hmac.compare_digest(cookie_value, principal.csrf_claim)
    ):
        raise HTTPException(status_code=403, detail="CSRF validation failed.")


def render_page(
    request: Request,
    template_name: str,
    context: dict[str, object],
    *,
    principal: AuthenticatedPrincipal | None = None,
    status_code: int = 200,
):
    """Render a Jinja2 template with common layout, user, and CSRF context."""
    csrf_cookie = ""
    token_service = getattr(request.app.state, "access_token_service", None)
    if isinstance(token_service, JwtAccessTokenService):
        csrf_cookie = request.cookies.get(token_service.configuration.csrf_cookie_name, "")
    merged = {
        "current_path": request.url.path,
        "user": principal,
        "csrf_token": csrf_cookie or (principal.csrf_claim if principal else ""),
        **context,
    }
    return request.app.state.templates.TemplateResponse(
        request=request,
        name=template_name,
        context=merged,
        status_code=status_code,
    )
