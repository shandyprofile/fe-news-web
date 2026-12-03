"""Safe global exception-to-response mapping."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.presentation.web.dependencies import WebRedirectException

logger = logging.getLogger(__name__)

_HTTP_ERRORS: Mapping[int, tuple[str, str]] = {
    400: ("bad_request", "The request could not be processed."),
    401: ("unauthorized", "Authentication is required."),
    403: ("forbidden", "The requested action is not allowed."),
    404: ("not_found", "The requested resource was not found."),
    405: ("method_not_allowed", "The request method is not allowed."),
    409: ("conflict", "The request conflicts with the current resource state."),
    422: ("validation_error", "Request validation failed."),
    503: ("service_unavailable", "The requested service is unavailable."),
}


def register_exception_handlers(app: FastAPI) -> None:
    """Register safe API envelopes and generic HTML error pages."""
    app.add_exception_handler(WebRedirectException, web_redirect_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(Exception, unexpected_error_handler)


async def web_redirect_handler(
    _request: Request,
    exception: WebRedirectException,
) -> RedirectResponse:
    """Redirect unauthenticated or unauthorized SSR requests safely."""
    return RedirectResponse(url=exception.location, status_code=303)


async def validation_error_handler(
    request: Request,
    exception: RequestValidationError,
) -> JSONResponse | HTMLResponse:
    """Return concise validation details without echoing submitted values."""
    if not _is_api_request(request):
        return _html_error(request, 422)

    details = [
        {
            "location": ".".join(str(part) for part in error.get("loc", ())),
            "message": str(error.get("msg", "Invalid value")),
            "type": str(error.get("type", "validation_error")),
        }
        for error in exception.errors()
    ]
    return _api_error(422, "validation_error", "Request validation failed.", details)


async def http_error_handler(
    request: Request,
    exception: StarletteHTTPException,
) -> JSONResponse | HTMLResponse:
    """Map HTTP errors to stable API codes or a generic HTML error page."""
    if not _is_api_request(request):
        return _html_error(request, exception.status_code)

    code, message = _HTTP_ERRORS.get(
        exception.status_code,
        ("http_error", "The request could not be completed."),
    )
    return _api_error(exception.status_code, code, message, [])


async def unexpected_error_handler(
    request: Request,
    exception: Exception,
) -> JSONResponse | HTMLResponse:
    """Return a redacted server error and log only its correlation identifier."""
    request_id = getattr(request.state, "request_id", "unavailable")
    logger.error("Unhandled application exception request_id=%s", request_id)
    if not _is_api_request(request):
        return _html_error(request, 500)
    return _api_error(
        500,
        "internal_server_error",
        "An unexpected error occurred.",
        [],
    )


def _api_error(
    status_code: int,
    code: str,
    message: str,
    details: list[dict[str, Any]],
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details,
            }
        },
    )


def _html_error(request: Request, status_code: int) -> HTMLResponse:
    safe_status = status_code if 400 <= status_code <= 599 else 500
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="shared/error.html",
        context={"status_code": safe_status},
        status_code=safe_status,
    )


def _is_api_request(request: Request) -> bool:
    return request.url.path == "/api" or request.url.path.startswith("/api/")
