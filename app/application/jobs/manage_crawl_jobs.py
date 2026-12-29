"""Use cases for creating, listing, and inspecting background crawl jobs."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import threading
from typing import Any, Protocol
import uuid

from app.ai.crawl_errors import format_crawl_log, normalize_trigger
from app.application.unit_of_work import UnitOfWork
from app.business.jobs.entities import ClassificationStatus, CrawlJob, CrawlJobStatus


class SessionLogPort(Protocol):
    """Port for allocating and appending per-session `.txt` crawl logs."""

    def allocate_session_file(
        self,
        *,
        job_id: str,
        trigger: str,
        date_str: str | None = None,
    ) -> str: ...

    def ensure_session_file(
        self,
        *,
        job_id: str,
        trigger: str,
        existing_filename: str | None = None,
        date_str: str | None = None,
    ) -> str: ...

    def append_lines(self, filename: str | None, lines: Sequence[str]) -> None: ...


class CrawlJobAlreadyRunningError(Exception):
    """Raised when a crawl job is submitted while another job is active."""

    def __init__(self, active_job_id: str) -> None:
        super().__init__(f"Crawl job {active_job_id} is already active.")
        self.active_job_id = active_job_id


class NoCrawlSourcesError(Exception):
    """Raised when no crawl sources are supplied and no enabled sites exist."""


class CrawlJobNotFoundError(Exception):
    """Raised when a requested crawl job ID does not exist."""


class ManageCrawlJobs:
    """Coordinates durable crawl job creation and query use cases."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        enqueue_job: Callable[[str], None] | None = None,
        cancel_job: Callable[[str | None], CrawlJob | None] | None = None,
        session_logger: SessionLogPort | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._enqueue_job = enqueue_job
        self._cancel_job = cancel_job
        self._session_logger = session_logger
        self._submit_lock = threading.Lock()

    @staticmethod
    def _job_log_file(job: CrawlJob | None) -> str | None:
        if job is None or not isinstance(job.params, dict):
            return None
        val = str(job.params.get("log_file") or "").strip()
        return val or None

    def set_enqueue_callback(self, enqueue_job: Callable[[str], None]) -> None:
        """Attach the background worker enqueue callback after bootstrap wiring."""
        self._enqueue_job = enqueue_job

    def set_cancel_callback(
        self,
        cancel_job: Callable[[str | None], CrawlJob | None],
    ) -> None:
        """Attach the background worker cancel callback after bootstrap wiring."""
        self._cancel_job = cancel_job

    def submit_job(
        self,
        *,
        sources: list[dict[str, Any]] | None = None,
        hours: float = 24.0,
        max_tabs: int = 3,
        wait_sec: float = 4.0,
        created_by: int | None = None,
        trigger: str | None = None,
    ) -> CrawlJob:
        """Persist a queued crawl job and notify the background worker."""
        resolved_trigger = normalize_trigger(trigger, created_by=created_by)
        with self._submit_lock:
            with self._uow_factory() as uow:
                active = uow.crawl_jobs.get_active_job()
                if active is not None:
                    raise CrawlJobAlreadyRunningError(active.id)

                resolved_sources = sources
                if resolved_sources is None:
                    enabled_sites = uow.sites.list_enabled()
                    resolved_sources = [
                        {
                            "name": site.name,
                            "type": site.type,
                            "url": site.base_url,
                            "is_listing": site.is_listing,
                            "slug": site.slug,
                        }
                        for site in enabled_sites
                    ]

                if not resolved_sources:
                    raise NoCrawlSourcesError("No enabled crawl sources configured.")

                job_id = uuid.uuid4().hex[:16]
                log_file = (
                    self._session_logger.allocate_session_file(
                        job_id=job_id,
                        trigger=resolved_trigger,
                    )
                    if self._session_logger is not None
                    else None
                )
                params_payload: dict[str, Any] = {
                    "hours": float(hours),
                    "max_tabs": int(max_tabs),
                    "wait_sec": float(wait_sec),
                    "trigger": resolved_trigger,
                }
                if log_file:
                    params_payload["log_file"] = log_file

                queued_line = format_crawl_log(
                    level="INFO",
                    trigger=resolved_trigger,
                    code="JOB-START",
                    message=f"Queued crawl job {job_id}",
                    sources=len(resolved_sources),
                    file=log_file,
                )
                job = uow.crawl_jobs.create(
                    job_id=job_id,
                    status=CrawlJobStatus.QUEUED.value,
                    sources=resolved_sources,
                    params=params_payload,
                    created_by=created_by,
                    current_step="Queued",
                    progress_logs=[queued_line],
                )
                uow.commit()

        if self._session_logger is not None and log_file:
            self._session_logger.append_lines(log_file, [queued_line])

        if self._enqueue_job is not None:
            self._enqueue_job(job.id)
        return job

    def stop_job(
        self,
        *,
        job_id: str | None = None,
        stopped_by: int | None = None,
    ) -> CrawlJob:
        """Request immediate cancellation of the active (or specified) crawl job."""
        with self._uow_factory() as uow:
            target = (
                uow.crawl_jobs.get_by_id(job_id)
                if job_id
                else uow.crawl_jobs.get_active_job()
            )
        if target is None:
            raise CrawlJobNotFoundError(
                f"Crawl job {job_id} was not found."
                if job_id
                else "No active crawl job is currently running."
            )

        terminal = {
            CrawlJobStatus.COMPLETED.value,
            CrawlJobStatus.FAILED.value,
            CrawlJobStatus.CANCELLED.value,
        }
        if (
            target.status in terminal
            and target.classification_status != ClassificationStatus.RUNNING.value
        ):
            return target

        if self._cancel_job is not None:
            updated = self._cancel_job(target.id)
            if updated is not None:
                return updated

        trigger = normalize_trigger(
            str(target.params.get("trigger") or "") or None,
            created_by=target.created_by,
        )
        stop_line = format_crawl_log(
            level="WARN",
            trigger=trigger,
            code="JOB-STOP",
            message=f"Crawl job {target.id} stopped by administrator",
            admin_id=stopped_by,
        )
        with self._uow_factory() as uow:
            cancelled = uow.crawl_jobs.mark_cancelled(
                target.id,
                current_step="Cancelled",
                log_lines=[stop_line],
            )
            uow.commit()
        if cancelled is None:
            raise CrawlJobNotFoundError(f"Crawl job {target.id} was not found.")
        if self._session_logger is not None:
            self._session_logger.append_lines(self._job_log_file(cancelled), [stop_line])
        return cancelled

    def get_active_job(self) -> CrawlJob | None:
        """Return the currently active (QUEUED/PENDING/RUNNING) crawl job, if any."""
        with self._uow_factory() as uow:
            return uow.crawl_jobs.get_active_job()

    def get_latest_job(self) -> CrawlJob | None:
        """Return the active job if one exists, otherwise the most recent crawl job."""
        with self._uow_factory() as uow:
            active = uow.crawl_jobs.get_active_job()
            if active is not None:
                return active
            recent = uow.crawl_jobs.list_recent(limit=1)
            return recent[0] if recent else None

    def list_jobs(self, *, limit: int = 50) -> list[CrawlJob]:
        """Return recent crawl jobs ordered newest-first."""
        with self._uow_factory() as uow:
            return uow.crawl_jobs.list_recent(limit=limit)

    def get_job(self, job_id: str) -> CrawlJob:
        """Return one crawl job or raise ``CrawlJobNotFoundError``."""
        with self._uow_factory() as uow:
            job = uow.crawl_jobs.get_by_id(job_id)
        if job is None:
            raise CrawlJobNotFoundError(f"Crawl job {job_id} was not found.")
        return job

    def record_import_result(
        self,
        job_id: str,
        *,
        imported_news_ids: Sequence[int],
    ) -> CrawlJob | None:
        """Persist imported draft IDs onto the crawl job."""
        with self._uow_factory() as uow:
            job = uow.crawl_jobs.record_import_result(
                job_id,
                imported_news_ids=imported_news_ids,
            )
            uow.commit()
        if self._session_logger is not None and job is not None and job.progress_logs:
            self._session_logger.append_lines(
                self._job_log_file(job),
                [job.progress_logs[-1]],
            )
        return job

    def try_start_classification(self, job_id: str) -> bool:
        """Atomically claim post-import classification for ``job_id``."""
        job: CrawlJob | None = None
        with self._uow_factory() as uow:
            claimed = uow.crawl_jobs.try_start_classification(job_id)
            if claimed:
                job = uow.crawl_jobs.get_by_id(job_id)
            uow.commit()
        if claimed and self._session_logger is not None and job is not None and job.progress_logs:
            self._session_logger.append_lines(
                self._job_log_file(job),
                [job.progress_logs[-1]],
            )
        return claimed

    def mark_classification_completed(
        self,
        job_id: str,
        *,
        results: list[dict[str, Any]],
    ) -> CrawlJob | None:
        """Record successful post-import classification without altering crawl status."""
        with self._uow_factory() as uow:
            job = uow.crawl_jobs.mark_classification_completed(job_id, results=results)
            uow.commit()
        if self._session_logger is not None and job is not None and job.progress_logs:
            self._session_logger.append_lines(
                self._job_log_file(job),
                [job.progress_logs[-1]],
            )
        return job

    def mark_classification_failed(
        self,
        job_id: str,
        *,
        error_message: str,
        error_code: str = "OAI-005",
    ) -> CrawlJob | None:
        """Record classification failure without marking the crawl job itself failed."""
        with self._uow_factory() as uow:
            job = uow.crawl_jobs.mark_classification_failed(
                job_id,
                error_message=error_message,
                error_code=error_code,
            )
            uow.commit()
        if self._session_logger is not None and job is not None and job.progress_logs:
            self._session_logger.append_lines(
                self._job_log_file(job),
                [job.progress_logs[-1]],
            )
        return job
