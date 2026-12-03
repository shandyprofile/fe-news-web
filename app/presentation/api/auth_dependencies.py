"""FastAPI authentication, role, and cookie-CSRF dependencies."""

from __future__ import annotations

import hmac
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request

from app.application.identity.authenticate_account import AuthenticateAccount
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


def get_access_token_service(request: Request) -> JwtAccessTokenService:
    """Resolve the configured token adapter or fail closed when unwired."""
    service = getattr(request.app.state, "access_token_service", None)
    if not isinstance(service, JwtAccessTokenService):
        raise HTTPException(status_code=503, detail="Authentication is unavailable.")
    return service


def get_unit_of_work_factory(request: Request) -> Callable[[], UnitOfWork]:
    """Resolve the application UoW factory needed to check current account state."""
    factory = getattr(request.app.state, "auth_unit_of_work_factory", None)
    if not callable(factory):
        raise HTTPException(status_code=503, detail="Authentication is unavailable.")
    return factory


def get_authenticate_account(request: Request) -> AuthenticateAccount:
    """Resolve the framework-independent account authentication use case."""
    use_case = getattr(request.app.state, "authenticate_account", None)
    if not callable(getattr(use_case, "execute", None)):
        raise HTTPException(status_code=503, detail="Authentication is unavailable.")
    return use_case


def get_current_principal(
    request: Request,
    token_service: JwtAccessTokenService = Depends(get_access_token_service),
    unit_of_work_factory: Callable[[], UnitOfWork] = Depends(get_unit_of_work_factory),
) -> AuthenticatedPrincipal:
    """Validate bearer/cookie credentials and reload current role/enabled state."""
    authorization = request.headers.get("authorization")
    if authorization is not None:
        scheme, separator, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not separator or not token.strip():
            raise _unauthorized()
        encoded_token = token.strip()
        method = AuthenticationMethod.BEARER
    else:
        encoded_token = request.cookies.get(
            token_service.configuration.access_cookie_name, ""
        )
        method = AuthenticationMethod.COOKIE

    if not encoded_token:
        raise _unauthorized()
    try:
        claims = token_service.decode(encoded_token)
    except InvalidAccessToken as error:
        raise _unauthorized() from error

    with unit_of_work_factory() as uow:
        user = uow.users.get_by_id(claims.user_id)
        if (
            user is None
            or not user.enabled
            or user.role not in {UserRole.ADMIN.value, UserRole.STAFF.value}
        ):
            raise _unauthorized()
        return AuthenticatedPrincipal(
            user_id=user.id,
            username=user.username,
            role=UserRole(user.role),
            authentication_method=method,
            csrf_claim=claims.csrf_token,
        )


def require_admin(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    """Require the observed legacy administrator role."""
    if principal.role is not UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Forbidden.")
    return principal


def require_staff_or_admin(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    """Require one of the two roles observed in the legacy users table."""
    if principal.role not in {UserRole.STAFF, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="Forbidden.")
    return principal


def require_cookie_csrf(
    request: Request,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    token_service: JwtAccessTokenService = Depends(get_access_token_service),
) -> AuthenticatedPrincipal:
    """Require double-submit CSRF proof only for cookie-authenticated writes."""
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return principal
    if principal.authentication_method is AuthenticationMethod.BEARER:
        return principal

    cookie_value = request.cookies.get(
        token_service.configuration.csrf_cookie_name, ""
    )
    header_value = request.headers.get("x-csrf-token", "")
    if not cookie_value or not header_value:
        raise HTTPException(status_code=403, detail="CSRF validation failed.")
    if not (
        hmac.compare_digest(cookie_value, header_value)
        and hmac.compare_digest(cookie_value, principal.csrf_claim)
    ):
        raise HTTPException(status_code=403, detail="CSRF validation failed.")
    return principal


def require_admin_cookie_csrf(
    principal: AuthenticatedPrincipal = Depends(require_cookie_csrf),
) -> AuthenticatedPrincipal:
    """Require administrator access and CSRF proof for cookie-authenticated writes."""
    if principal.role is not UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Forbidden.")
    return principal


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Authentication is required.",
        headers={"WWW-Authenticate": "Bearer"},
    )
