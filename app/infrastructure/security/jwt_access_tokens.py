"""JWT access-token adapter using PyJWT and explicit application configuration."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import jwt
from jwt import PyJWTError

from app.application.identity.principal import UserRole


@dataclass(frozen=True)
class AccessTokenConfiguration:
    """Required signing and cookie settings; signing material is never repr'd."""

    signing_secret: str = field(repr=False)
    issuer: str
    audience: str
    lifetime_seconds: int = 28_800
    access_cookie_name: str = "news_access"
    csrf_cookie_name: str = "news_csrf"
    secure_cookies: bool = True

    def __post_init__(self) -> None:
        if len(self.signing_secret.encode("utf-8")) < 32:
            raise ValueError("JWT signing secret must contain at least 32 bytes.")
        if not self.issuer or not self.audience:
            raise ValueError("JWT issuer and audience must be configured.")
        if self.lifetime_seconds < 60 or self.lifetime_seconds > 86_400:
            raise ValueError("JWT lifetime must be between 60 and 86400 seconds.")
        if not self.access_cookie_name or not self.csrf_cookie_name:
            raise ValueError("Authentication cookie names must not be empty.")


@dataclass(frozen=True)
class IssuedAccessToken:
    """Issued token material; repr hides the bearer token and CSRF value."""

    access_token: str = field(repr=False)
    csrf_token: str = field(repr=False)
    expires_in: int


@dataclass(frozen=True)
class DecodedAccessToken:
    """Validated token claims used by the presentation authentication adapter."""

    user_id: int
    role: UserRole
    csrf_token: str = field(repr=False)


class InvalidAccessToken(Exception):
    """Raised when a JWT is invalid, expired, or has unsupported claims."""


class JwtAccessTokenService:
    """Sign and validate short-lived HS256 access tokens."""

    def __init__(self, configuration: AccessTokenConfiguration) -> None:
        self.configuration = configuration

    def issue(self, *, user_id: int, role: str) -> IssuedAccessToken:
        """Issue one signed access token and its cookie-CSRF companion value."""
        if user_id < 1:
            raise ValueError("User ID must be positive.")
        try:
            normalized_role = UserRole(role)
        except ValueError as error:
            raise ValueError("Unsupported user role.") from error

        now = datetime.now(UTC)
        csrf_token = secrets.token_urlsafe(32)
        expires_at = now + timedelta(seconds=self.configuration.lifetime_seconds)
        payload = {
            "sub": str(user_id),
            "role": normalized_role.value,
            "csrf": csrf_token,
            "iss": self.configuration.issuer,
            "aud": self.configuration.audience,
            "iat": now,
            "exp": expires_at,
            "jti": secrets.token_urlsafe(16),
        }
        encoded = jwt.encode(
            payload,
            self.configuration.signing_secret,
            algorithm="HS256",
        )
        return IssuedAccessToken(
            access_token=encoded,
            csrf_token=csrf_token,
            expires_in=self.configuration.lifetime_seconds,
        )

    def decode(self, encoded_token: str) -> DecodedAccessToken:
        """Validate fixed-algorithm signature and required identity claims."""
        try:
            claims = jwt.decode(
                encoded_token,
                self.configuration.signing_secret,
                algorithms=["HS256"],
                audience=self.configuration.audience,
                issuer=self.configuration.issuer,
                options={
                    "require": ["aud", "csrf", "exp", "iat", "iss", "role", "sub"],
                },
            )
            subject = claims.get("sub")
            csrf_token = claims.get("csrf")
            if not isinstance(subject, str) or not subject.isdecimal():
                raise InvalidAccessToken("Invalid subject claim.")
            if not isinstance(csrf_token, str) or len(csrf_token) < 32:
                raise InvalidAccessToken("Invalid CSRF claim.")
            user_id = int(subject)
            if user_id < 1:
                raise InvalidAccessToken("Invalid subject claim.")
            role = UserRole(claims.get("role"))
            return DecodedAccessToken(
                user_id=user_id,
                role=role,
                csrf_token=csrf_token,
            )
        except (PyJWTError, TypeError, ValueError) as error:
            raise InvalidAccessToken("Invalid access token.") from error
