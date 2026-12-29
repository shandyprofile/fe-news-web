"""SQLAlchemy implementation of ``CrawlJobRepository``."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import json
from typing import Any

from sqlalchemy import desc, or_, select
from sqlalchemy.orm import Session

from app.ai.crawl_errors import format_crawl_log, normalize_trigger
from app.business.jobs.entities import (
    ACTIVE_CRAWL_JOB_STATUSES,
    ClassificationStatus,
    CrawlJob,
    CrawlJobStatus,
)
from app.infrastructure.persistence.models import CrawlJobModel

_MAX_STORED_LOG_LINES = 200


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _decode_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _decode_json_dict(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _merge_logs(existing_raw: str | None, new_lines: Sequence[str]) -> str:
    existing = [str(item) for item in _decode_json_list(existing_raw)]
    cleaned = [line.strip() for line in new_lines if line and line.strip()]
    merged = (existing + cleaned)[-_MAX_STORED_LOG_LINES:]
    return json.dumps(merged, ensure_ascii=False)


class SqlAlchemyCrawlJobRepository:
    """Persists and updates ``crawl_jobs`` rows using SQLAlchemy."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create(
        self,
        *,
        job_id: str,
        status: str,
        sources: list[dict[str, Any]],
        params: dict[str, Any],
        created_by: int | None = None,
        current_step: str | None = None,
        progress_logs: Sequence[str] = (),
    ) -> CrawlJob:
        row = CrawlJobModel(
            id=job_id,
            status=status,
            sources_json=json.dumps(sources, ensure_ascii=False),
            params_json=json.dumps(params, ensure_ascii=False),
            current_step=current_step,
            progress_pct=0,
            progress_logs_json=_merge_logs(None, progress_logs),
            created_by=created_by,
            created_at=_utcnow_naive(),
        )
        self._session.add(row)
        self._session.flush()
        self._session.refresh(row)
        return self._to_entity(row)

    def get_by_id(self, job_id: str) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        return self._to_entity(row) if row is not None else None

    def list_recent(self, *, limit: int = 50) -> list[CrawlJob]:
        stmt = (
            select(CrawlJobModel)
            .order_by(desc(CrawlJobModel.created_at), desc(CrawlJobModel.id))
            .limit(max(1, min(limit, 200)))
        )
        return [self._to_entity(row) for row in self._session.scalars(stmt)]

    def get_active_job(self) -> CrawlJob | None:
        stmt = (
            select(CrawlJobModel)
            .where(
                or_(
                    CrawlJobModel.status.in_(sorted(ACTIVE_CRAWL_JOB_STATUSES)),
                    CrawlJobModel.classification_status == ClassificationStatus.RUNNING.value,
                )
            )
            .order_by(desc(CrawlJobModel.created_at))
            .limit(1)
        )
        row = self._session.scalars(stmt).first()
        return self._to_entity(row) if row is not None else None

    def list_by_statuses(self, statuses: Sequence[str]) -> list[CrawlJob]:
        if not statuses:
            return []
        stmt = (
            select(CrawlJobModel)
            .where(CrawlJobModel.status.in_(list(statuses)))
            .order_by(CrawlJobModel.created_at.asc(), CrawlJobModel.id.asc())
        )
        return [self._to_entity(row) for row in self._session.scalars(stmt)]

    @staticmethod
    def _row_trigger(row: CrawlJobModel) -> str:
        params = _decode_json_dict(row.params_json) or {}
        raw_trigger = params.get("trigger")
        return normalize_trigger(
            str(raw_trigger) if raw_trigger else None,
            created_by=row.created_by,
        )

    def mark_running(
        self,
        job_id: str,
        *,
        current_step: str | None = None,
        progress_pct: int = 0,
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None or row.status == CrawlJobStatus.CANCELLED.value:
            return None
        row.status = CrawlJobStatus.RUNNING.value
        row.started_at = row.started_at or _utcnow_naive()
        if current_step is not None:
            row.current_step = current_step
        row.progress_pct = max(0, min(100, progress_pct))
        if log_lines:
            row.progress_logs_json = _merge_logs(row.progress_logs_json, log_lines)
        self._session.flush()
        return self._to_entity(row)

    def append_progress(
        self,
        job_id: str,
        *,
        current_step: str | None = None,
        progress_pct: int | None = None,
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        if current_step is not None:
            row.current_step = current_step
        if progress_pct is not None:
            row.progress_pct = max(0, min(100, progress_pct))
        if log_lines:
            row.progress_logs_json = _merge_logs(row.progress_logs_json, log_lines)
        self._session.flush()
        return self._to_entity(row)

    def mark_completed(
        self,
        job_id: str,
        *,
        result: dict[str, Any],
        current_step: str = "Completed",
        progress_pct: int = 100,
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        row.status = CrawlJobStatus.COMPLETED.value
        row.current_step = current_step
        row.progress_pct = max(0, min(100, progress_pct))
        row.result_json = json.dumps(result, ensure_ascii=False)
        row.error_code = None
        row.error_message = None
        row.finished_at = _utcnow_naive()
        if log_lines:
            row.progress_logs_json = _merge_logs(row.progress_logs_json, log_lines)
        self._session.flush()
        return self._to_entity(row)

    def mark_failed(
        self,
        job_id: str,
        *,
        error_code: str,
        error_message: str,
        current_step: str = "Failed",
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        row.status = CrawlJobStatus.FAILED.value
        row.current_step = current_step
        row.error_code = error_code
        row.error_message = error_message[:500]
        row.finished_at = _utcnow_naive()
        if log_lines:
            row.progress_logs_json = _merge_logs(row.progress_logs_json, log_lines)
        self._session.flush()
        return self._to_entity(row)

    def mark_cancelled(
        self,
        job_id: str,
        *,
        current_step: str = "Cancelled",
        error_code: str = "JOB-STOP",
        error_message: str = "Crawling stopped by administrator.",
        log_lines: Sequence[str] = (),
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        row.status = CrawlJobStatus.CANCELLED.value
        row.current_step = current_step
        row.error_code = error_code
        row.error_message = error_message[:500]
        row.finished_at = _utcnow_naive()
        if row.classification_status == ClassificationStatus.RUNNING.value:
            row.classification_status = ClassificationStatus.SKIPPED.value
            row.classification_finished_at = _utcnow_naive()
        if log_lines:
            row.progress_logs_json = _merge_logs(row.progress_logs_json, log_lines)
        self._session.flush()
        return self._to_entity(row)

    def requeue(self, job_id: str, *, log_line: str | None = None) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        row.status = CrawlJobStatus.QUEUED.value
        row.current_step = "Queued"
        if log_line:
            row.progress_logs_json = _merge_logs(row.progress_logs_json, [log_line])
        self._session.flush()
        return self._to_entity(row)

    def record_import_result(
        self,
        job_id: str,
        *,
        imported_news_ids: Sequence[int],
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        ids = [int(nid) for nid in imported_news_ids]
        row.imported_news_ids_json = json.dumps(ids)
        if not ids and row.classification_status is None:
            row.classification_status = ClassificationStatus.SKIPPED.value
        elif ids and row.classification_status is None:
            row.classification_status = ClassificationStatus.PENDING.value
        trigger = self._row_trigger(row)
        row.progress_logs_json = _merge_logs(
            row.progress_logs_json,
            [
                format_crawl_log(
                    level="INFO",
                    trigger=trigger,
                    code="JOB-INFO",
                    message=f"Imported {len(ids)} news draft(s) from crawl job {job_id}",
                    imported=len(ids),
                )
            ],
        )
        self._session.flush()
        return self._to_entity(row)

    def try_start_classification(self, job_id: str) -> bool:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return False
        if row.classification_status in {
            ClassificationStatus.RUNNING.value,
            ClassificationStatus.COMPLETED.value,
        }:
            return False
        row.classification_status = ClassificationStatus.RUNNING.value
        row.classification_started_at = _utcnow_naive()
        row.classification_finished_at = None
        row.classification_error = None
        trigger = self._row_trigger(row)
        row.progress_logs_json = _merge_logs(
            row.progress_logs_json,
            [
                format_crawl_log(
                    level="INFO",
                    trigger=trigger,
                    code="CLASSIFY",
                    message=f"Started AI classification for crawl job {job_id}",
                )
            ],
        )
        self._session.flush()
        return True

    def mark_classification_completed(
        self,
        job_id: str,
        *,
        results: list[dict[str, Any]],
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        row.classification_status = ClassificationStatus.COMPLETED.value
        row.classification_finished_at = _utcnow_naive()
        row.classification_result_json = json.dumps(results, ensure_ascii=False)
        row.classification_error = None
        trigger = self._row_trigger(row)
        row.progress_logs_json = _merge_logs(
            row.progress_logs_json,
            [
                format_crawl_log(
                    level="INFO",
                    trigger=trigger,
                    code="CLASSIFY",
                    message=f"AI classification completed for {len(results)} article(s)",
                    classified=len(results),
                )
            ],
        )
        self._session.flush()
        return self._to_entity(row)

    def mark_classification_failed(
        self,
        job_id: str,
        *,
        error_message: str,
        error_code: str = "OAI-005",
    ) -> CrawlJob | None:
        row = self._session.get(CrawlJobModel, job_id)
        if row is None:
            return None
        row.classification_status = ClassificationStatus.FAILED.value
        row.classification_finished_at = _utcnow_naive()
        row.classification_error = error_message[:500]
        trigger = self._row_trigger(row)
        row.progress_logs_json = _merge_logs(
            row.progress_logs_json,
            [
                format_crawl_log(
                    level="ERROR",
                    trigger=trigger,
                    code=error_code,
                    message=f"AI classification failed: {error_message[:180]}",
                )
            ],
        )
        self._session.flush()
        return self._to_entity(row)

    def list_by_classification_status(self, status: str) -> list[CrawlJob]:
        stmt = select(CrawlJobModel).where(CrawlJobModel.classification_status == status)
        return [self._to_entity(row) for row in self._session.scalars(stmt)]

    @staticmethod
    def _to_entity(row: CrawlJobModel) -> CrawlJob:
        sources = [
            item for item in _decode_json_list(row.sources_json) if isinstance(item, dict)
        ]
        params = _decode_json_dict(row.params_json) or {}
        logs = [str(item) for item in _decode_json_list(row.progress_logs_json)]
        result = _decode_json_dict(row.result_json)
        imported_ids = [
            int(item)
            for item in _decode_json_list(row.imported_news_ids_json)
            if isinstance(item, int)
        ]
        raw_cls_result = _decode_json_list(row.classification_result_json)
        cls_result = (
            [item for item in raw_cls_result if isinstance(item, dict)]
            if row.classification_result_json is not None
            else None
        )
        return CrawlJob(
            id=row.id,
            status=row.status,
            sources=sources,
            params=params,
            current_step=row.current_step,
            progress_pct=row.progress_pct,
            progress_logs=logs,
            result=result,
            error_code=row.error_code,
            error_message=row.error_message,
            created_by=row.created_by,
            created_at=row.created_at,
            started_at=row.started_at,
            finished_at=row.finished_at,
            imported_news_ids=imported_ids,
            classification_status=row.classification_status,
            classification_started_at=row.classification_started_at,
            classification_finished_at=row.classification_finished_at,
            classification_result=cls_result,
            classification_error=row.classification_error,
        )
