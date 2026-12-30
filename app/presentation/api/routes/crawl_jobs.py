"""REST endpoints for durable background crawl jobs and live progress streams."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.application.identity.principal import AuthenticatedPrincipal
from app.application.jobs.manage_crawl_jobs import (
    CrawlJobAlreadyRunningError,
    CrawlJobNotFoundError,
    ManageCrawlJobs,
    NoCrawlSourcesError,
)
from app.business.jobs.entities import ClassificationStatus, CrawlJob, CrawlJobStatus
from app.presentation.api.auth_dependencies import (
    require_admin,
    require_admin_cookie_csrf,
)

router = APIRouter(prefix="/crawl-jobs", tags=["crawl-jobs"])

_TERMINAL_STATUSES = {
    CrawlJobStatus.COMPLETED.value,
    CrawlJobStatus.FAILED.value,
    CrawlJobStatus.CANCELLED.value,
}


class CrawlJobCreateRequest(BaseModel):
    """Optional crawl job parameters; empty body uses enabled database sites."""

    model_config = ConfigDict(extra="forbid")

    sources: list[dict[str, Any]] | None = None
    sources_json: dict[str, Any] | list[dict[str, Any]] | None = None
    hours: float = Field(default=24.0, gt=0, le=168)
    max_tabs: int = Field(default=3, ge=1, le=10)
    wait_sec: float = Field(default=4.0, ge=0, le=60)


class CrawlJobAcceptedResponse(BaseModel):
    """Accepted crawl job reference returned to dashboard pollers."""

    id: str
    job_id: str
    status: str
    status_url: str
    events_url: str


class CrawlJobDetailResponse(BaseModel):
    """Full persistent crawl job status, bounded logs, and parsed result."""

    id: str
    status: str
    current_step: str | None = None
    progress_pct: int
    progress_logs: list[str]
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_by: int | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    imported_news_ids: list[int] = Field(default_factory=list)
    classification_status: str | None = None
    classification_started_at: datetime | None = None
    classification_finished_at: datetime | None = None
    classification_result: list[dict[str, Any]] | None = None
    classification_error: str | None = None


class CrawlJobListResponse(BaseModel):
    """Collection of recent crawl jobs."""

    jobs: list[CrawlJobDetailResponse]


class CrawlJobStopRequest(BaseModel):
    """Optional job ID to stop; defaults to the currently active crawl job."""

    model_config = ConfigDict(extra="forbid")

    job_id: str | None = None


class CrawlJobSyncResponse(BaseModel):
    """Active crawl job (or latest finished job) for Admin UI synchronization."""

    active: bool
    job: CrawlJobDetailResponse | None = None
    status_url: str | None = None
    events_url: str | None = None


def _jobs_uc(request: Request) -> ManageCrawlJobs:
    return request.app.state.manage_crawl_jobs


def _resolve_sources(payload: CrawlJobCreateRequest) -> list[dict[str, Any]] | None:
    if payload.sources is not None:
        return payload.sources
    if payload.sources_json is None:
        return None
    if isinstance(payload.sources_json, list):
        return payload.sources_json
    nested = payload.sources_json.get("sources")
    if isinstance(nested, list):
        return [item for item in nested if isinstance(item, dict)]
    return None


def _to_detail_response(job: CrawlJob) -> CrawlJobDetailResponse:
    return CrawlJobDetailResponse(
        id=job.id,
        status=job.status,
        current_step=job.current_step,
        progress_pct=job.progress_pct,
        progress_logs=job.progress_logs[-50:],
        result=job.result,
        error_code=job.error_code,
        error_message=job.error_message,
        created_by=job.created_by,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        imported_news_ids=job.imported_news_ids,
        classification_status=job.classification_status,
        classification_started_at=job.classification_started_at,
        classification_finished_at=job.classification_finished_at,
        classification_result=job.classification_result,
        classification_error=job.classification_error,
    )


@router.post("", response_model=CrawlJobAcceptedResponse, status_code=202)
def create_crawl_job(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_admin_cookie_csrf)],
    payload: CrawlJobCreateRequest | None = Body(default=None),
) -> CrawlJobAcceptedResponse:
    """Create and queue a new crawl job."""
    body = payload or CrawlJobCreateRequest()
    try:
        job = _jobs_uc(request).submit_job(
            sources=_resolve_sources(body),
            hours=body.hours,
            max_tabs=body.max_tabs,
            wait_sec=body.wait_sec,
            created_by=principal.user_id,
        )
    except CrawlJobAlreadyRunningError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "Another crawl job is already active.",
                "active_job_id": exc.active_job_id,
                "status_url": f"/api/v1/crawl-jobs/{exc.active_job_id}",
                "events_url": f"/api/v1/crawl-jobs/{exc.active_job_id}/events",
            },
        ) from exc
    except NoCrawlSourcesError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return CrawlJobAcceptedResponse(
        id=job.id,
        job_id=job.id,
        status=job.status,
        status_url=f"/api/v1/crawl-jobs/{job.id}",
        events_url=f"/api/v1/crawl-jobs/{job.id}/events",
    )


@router.get("", response_model=CrawlJobListResponse)
def list_crawl_jobs(
    request: Request,
    _: Annotated[AuthenticatedPrincipal, Depends(require_admin)],
    limit: int = Query(default=50, ge=1, le=200),
) -> CrawlJobListResponse:
    """List recent crawl jobs ordered newest-first."""
    jobs = _jobs_uc(request).list_jobs(limit=limit)
    return CrawlJobListResponse(jobs=[_to_detail_response(job) for job in jobs])


def _build_sync_snapshot(use_case: ManageCrawlJobs) -> CrawlJobSyncResponse:
    active_job = use_case.get_active_job()
    if active_job is not None:
        return CrawlJobSyncResponse(
            active=True,
            job=_to_detail_response(active_job),
            status_url=f"/api/v1/crawl-jobs/{active_job.id}",
            events_url=f"/api/v1/crawl-jobs/{active_job.id}/events",
        )
    latest_job = use_case.get_latest_job()
    if latest_job is not None:
        return CrawlJobSyncResponse(
            active=False,
            job=_to_detail_response(latest_job),
            status_url=f"/api/v1/crawl-jobs/{latest_job.id}",
            events_url=None,
        )
    return CrawlJobSyncResponse(active=False, job=None)


@router.get("/active", response_model=CrawlJobSyncResponse)
def get_active_or_latest_crawl_job(
    request: Request,
    _: Annotated[AuthenticatedPrincipal, Depends(require_admin)],
) -> CrawlJobSyncResponse:
    """Return the currently active crawl job, or the most recent job when idle."""
    return _build_sync_snapshot(_jobs_uc(request))


@router.get("/events")
async def stream_global_crawl_events(
    request: Request,
    _: Annotated[AuthenticatedPrincipal, Depends(require_admin)],
    once: bool = Query(default=False),
) -> StreamingResponse:
    """Single long-lived Admin SSE stream for both manual and scheduled crawl jobs."""
    use_case = _jobs_uc(request)
    worker = getattr(request.app.state, "crawl_job_worker", None)

    async def _global_stream():
        yield "retry: 3000\n\n"
        last_signature: tuple[Any, ...] | None = None
        ticks_since_emit = 0
        while True:
            if worker is not None and getattr(worker, "is_stopping", False):
                break
            if await request.is_disconnected():
                break

            snapshot = await asyncio.to_thread(_build_sync_snapshot, use_case)
            job = snapshot.job
            signature = (
                snapshot.active,
                job.id if job else None,
                job.status if job else None,
                job.current_step if job else None,
                job.progress_pct if job else 0,
                len(job.progress_logs) if job else 0,
                job.classification_status if job else None,
            )
            if signature != last_signature:
                payload_json = json.dumps(
                    snapshot.model_dump(mode="json"),
                    ensure_ascii=False,
                )
                yield f"data: {payload_json}\n\n"
                last_signature = signature
                ticks_since_emit = 0
                if once:
                    break
            elif ticks_since_emit >= 30:
                yield ": keep-alive\n\n"
                ticks_since_emit = 0

            sleep_steps = 1 if snapshot.active else 2
            disconnected = False
            for _ in range(sleep_steps):
                await asyncio.sleep(0.5)
                ticks_since_emit += 1
                if (
                    (worker is not None and getattr(worker, "is_stopping", False))
                    or await request.is_disconnected()
                ):
                    disconnected = True
                    break
            if disconnected:
                break

    return StreamingResponse(
        _global_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/stop", response_model=CrawlJobDetailResponse)
def stop_active_crawl_job(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_admin_cookie_csrf)],
    payload: CrawlJobStopRequest | None = Body(default=None),
) -> CrawlJobDetailResponse:
    """Stop the currently active (or specified) crawl job immediately (Admin only)."""
    target_job_id = payload.job_id if payload is not None else None
    try:
        stopped_job = _jobs_uc(request).stop_job(
            job_id=target_job_id,
            stopped_by=principal.user_id,
        )
    except CrawlJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _to_detail_response(stopped_job)


@router.get("/{job_id}", response_model=CrawlJobDetailResponse)
def get_crawl_job(
    job_id: str,
    request: Request,
    _: Annotated[AuthenticatedPrincipal, Depends(require_admin)],
) -> CrawlJobDetailResponse:
    """Return status, logs, and results for a single crawl job."""
    try:
        job = _jobs_uc(request).get_job(job_id)
    except CrawlJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _to_detail_response(job)


@router.get("/{job_id}/events")
async def stream_crawl_job_events(
    job_id: str,
    request: Request,
    _: Annotated[AuthenticatedPrincipal, Depends(require_admin)],
) -> StreamingResponse:
    """Stream crawl job status updates via Server-Sent Events."""
    use_case = _jobs_uc(request)
    try:
        initial = await asyncio.to_thread(use_case.get_job, job_id)
    except CrawlJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def _event_stream():
        last_signature: tuple[str, str | None, int, int, str | None] | None = None
        current = initial
        ticks_since_emit = 0
        for _ in range(2400):
            signature = (
                current.status,
                current.current_step,
                current.progress_pct,
                len(current.progress_logs),
                current.classification_status,
            )
            if signature != last_signature:
                payload = _to_detail_response(current).model_dump(mode="json")
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                last_signature = signature
                ticks_since_emit = 0
            elif ticks_since_emit >= 30:
                yield ": keep-alive\n\n"
                ticks_since_emit = 0
            if (
                current.status in _TERMINAL_STATUSES
                and current.classification_status != ClassificationStatus.RUNNING.value
            ):
                break
            if await request.is_disconnected():
                break
            await asyncio.sleep(0.5)
            ticks_since_emit += 1
            try:
                current = await asyncio.to_thread(use_case.get_job, job_id)
            except CrawlJobNotFoundError:
                break

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
