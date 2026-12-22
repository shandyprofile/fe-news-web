"""Use cases for creating, listing, and inspecting background crawl jobs."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import threading
from typing import Any
import uuid

from app.application.unit_of_work import UnitOfWork
from app.business.jobs.entities import CrawlJob, CrawlJobStatus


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
    ) -> None:
        self._uow_factory = uow_factory
        self._enqueue_job = enqueue_job
        self._submit_lock = threading.Lock()

    def set_enqueue_callback(self, enqueue_job: Callable[[str], None]) -> None:
        """Attach the background worker enqueue callback after bootstrap wiring."""
        self._enqueue_job = enqueue_job

    def submit_job(
        self,
        *,
        sources: list[dict[str, Any]] | None = None,
        hours: float = 24.0,
        max_tabs: int = 3,
        wait_sec: float = 4.0,
        created_by: int | None = None,
    ) -> CrawlJob:
        """Persist a queued crawl job and notify the background worker."""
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
                job = uow.crawl_jobs.create(
                    job_id=job_id,
                    status=CrawlJobStatus.QUEUED.value,
                    sources=resolved_sources,
                    params={
                        "hours": float(hours),
                        "max_tabs": int(max_tabs),
                        "wait_sec": float(wait_sec),
                    },
                    created_by=created_by,
                    current_step="Queued",
                    progress_logs=[
                        f"Queued crawl job {job_id} with {len(resolved_sources)} source(s)."
                    ],
                )
                uow.commit()

        if self._enqueue_job is not None:
            self._enqueue_job(job.id)
        return job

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
            return job

    def try_start_classification(self, job_id: str) -> bool:
        """Atomically claim post-import classification for ``job_id``."""
        with self._uow_factory() as uow:
            claimed = uow.crawl_jobs.try_start_classification(job_id)
            uow.commit()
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
            return job

    def mark_classification_failed(
        self,
        job_id: str,
        *,
        error_message: str,
    ) -> CrawlJob | None:
        """Record classification failure without marking the crawl job itself failed."""
        with self._uow_factory() as uow:
            job = uow.crawl_jobs.mark_classification_failed(
                job_id,
                error_message=error_message,
            )
            uow.commit()
            return job
