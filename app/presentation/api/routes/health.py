"""Health and readiness endpoint."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

router = APIRouter()


class HealthResponse(BaseModel):
    """Public health response without internal connection details."""

    status: Literal["ok", "error"]
    database: Literal["connected", "unavailable"]


@router.get("/health", response_model=HealthResponse)
def get_health(request: Request, response: Response) -> HealthResponse:
    """Return liveness and database readiness at the documented API path."""
    health = request.app.state.health_check.execute()
    if not health.ready:
        response.status_code = 503
    return HealthResponse(status=health.status, database=health.database)
