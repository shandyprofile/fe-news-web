"""Authentication endpoints. Register only after token configuration is wired."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from app.application.identity.authenticate_account import AuthenticateAccount
from app.application.identity.password_authentication import AuthenticationStatus
from app.application.identity.principal import AuthenticatedPrincipal
from app.infrastructure.security.jwt_access_tokens import JwtAccessTokenService
from app.presentation.api.auth_dependencies import (
    get_access_token_service,
    get_authenticate_account,
    get_current_principal,
    require_cookie_csrf,
)

router = APIRouter(prefix="/auth", tags=["authentication"])


class LoginRequest(BaseModel):
    """Credentials accepted only at the authentication boundary."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=4096, repr=False)


class AuthenticatedUserResponse(BaseModel):
    """Public user attributes returned after authentication."""

    id: int
    username: str
    role: str


class LoginResponse(BaseModel):
    """Token response for API clients plus a CSRF value for cookie clients."""

    access_token: str = Field(repr=False)
    token_type: str = "bearer"
    expires_in: int
    csrf_token: str = Field(repr=False)
    user: AuthenticatedUserResponse


class CurrentUserResponse(BaseModel):
    """Safe current-user projection."""

    user: AuthenticatedUserResponse


@router.post("/login", response_model=LoginResponse)
def login(
    payload: LoginRequest,
    response: Response,
    authenticate_account: Annotated[
        AuthenticateAccount,
        Depends(get_authenticate_account),
    ],
    token_service: Annotated[
        JwtAccessTokenService,
        Depends(get_access_token_service),
    ],
) -> LoginResponse | JSONResponse:
    """Authenticate, upgrade legacy plaintext, and issue cookie/bearer access."""
    result = authenticate_account.execute(payload.username, payload.password)
    if result.status is not AuthenticationStatus.AUTHENTICATED:
        # Keep invalid passwords, missing users, disabled users, and unverifiable
        # credential formats indistinguishable to avoid account enumeration.
        return JSONResponse(
            status_code=401,
            content={
                "error": {
                    "code": "invalid_credentials",
                    "message": (
                        "Invalid username or password. Contact an administrator "
                        "to reset the account if you cannot sign in."
                    ),
                    "details": [],
                }
            },
            headers={"WWW-Authenticate": "Bearer"},
        )
    if result.user_id is None or result.username is None or result.role is None:
        raise HTTPException(status_code=401, detail="Authentication is required.")

    issued = token_service.issue(user_id=result.user_id, role=result.role)
    configuration = token_service.configuration
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.set_cookie(
        key=configuration.access_cookie_name,
        value=issued.access_token,
        max_age=issued.expires_in,
        httponly=True,
        secure=configuration.secure_cookies,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=configuration.csrf_cookie_name,
        value=issued.csrf_token,
        max_age=issued.expires_in,
        httponly=False,
        secure=configuration.secure_cookies,
        samesite="lax",
        path="/",
    )
    return LoginResponse(
        access_token=issued.access_token,
        expires_in=issued.expires_in,
        csrf_token=issued.csrf_token,
        user=AuthenticatedUserResponse(
            id=result.user_id,
            username=result.username,
            role=result.role,
        ),
    )


@router.post("/logout", status_code=204)
def logout(
    response: Response,
    _principal: Annotated[
        AuthenticatedPrincipal,
        Depends(require_cookie_csrf),
    ],
    token_service: Annotated[
        JwtAccessTokenService,
        Depends(get_access_token_service),
    ],
) -> Response:
    """Clear both browser credentials; cookie-authenticated requests need CSRF."""
    configuration = token_service.configuration
    response.delete_cookie(
        key=configuration.access_cookie_name,
        path="/",
        secure=configuration.secure_cookies,
        httponly=True,
        samesite="lax",
    )
    response.delete_cookie(
        key=configuration.csrf_cookie_name,
        path="/",
        secure=configuration.secure_cookies,
        httponly=False,
        samesite="lax",
    )
    response.status_code = 204
    return response


@router.get("/me", response_model=CurrentUserResponse)
def get_current_user(
    principal: Annotated[
        AuthenticatedPrincipal,
        Depends(get_current_principal),
    ],
) -> CurrentUserResponse:
    """Return the authenticated account's current role from persistence."""
    return CurrentUserResponse(
        user=AuthenticatedUserResponse(
            id=principal.user_id,
            username=principal.username,
            role=principal.role.value,
        )
    )
