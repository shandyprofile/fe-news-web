"""In-process background worker with startup recovery and daily schedule loop."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
import queue
import re
import threading

from sqlalchemy.exc import OperationalError

from app.ai.contracts import CrawlPipelineError
from app.ai.pipeline import ProcessingPipeline
from app.application.jobs.manage_crawl_jobs import (
    CrawlJobAlreadyRunningError,
    ManageCrawlJobs,
    NoCrawlSourcesError,
)
from app.application.unit_of_work import UnitOfWork
from app.business.jobs.entities import ClassificationStatus, CrawlJobStatus

logger = logging.getLogger(__name__)
_TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class CrawlJobWorker:
    """Executes queued crawl jobs sequentially and manages daily scheduled triggers."""

    def __init__(
        self,
        *,
        uow_factory: Callable[[], UnitOfWork],
        pipeline: ProcessingPipeline,
        manage_jobs: ManageCrawlJobs,
        enable_scheduler: bool = True,
        default_time_schedule: str = "15:00",
    ) -> None:
        self._uow_factory = uow_factory
        self._pipeline = pipeline
        self._manage_jobs = manage_jobs
        self._enable_scheduler = enable_scheduler
        self._time_schedule = self._normalize_time(default_time_schedule)
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._schedule_wakeup = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._last_scheduled_date: str | None = None
        self._lock = threading.Lock()

    def recover_interrupted_jobs(self) -> list[str]:
        """Mark interrupted RUNNING/PENDING jobs failed and re-queue QUEUED jobs."""
        requeued_ids: list[str] = []
        try:
            with self._uow_factory() as uow:
                interrupted = uow.crawl_jobs.list_by_statuses(
                    [CrawlJobStatus.RUNNING.value, CrawlJobStatus.PENDING.value]
                )
                for job in interrupted:
                    uow.crawl_jobs.mark_failed(
                        job.id,
                        error_code="WORKER_INTERRUPTED",
                        error_message="Crawl job was interrupted by an application restart.",
                        log_lines=["Marked failed on startup after unexpected worker interruption."],
                    )

                queued = uow.crawl_jobs.list_by_statuses([CrawlJobStatus.QUEUED.value])
                for job in queued:
                    requeued_ids.append(job.id)

                stale_cls = uow.crawl_jobs.list_by_classification_status(
                    ClassificationStatus.RUNNING.value
                )
                for job in stale_cls:
                    uow.crawl_jobs.mark_classification_failed(
                        job.id,
                        error_message="AI classification was interrupted by an application restart.",
                    )
                uow.commit()
        except OperationalError:
            logger.warning("crawl_jobs table is not available yet; skipping startup job recovery.")
            return []

        for job_id in requeued_ids:
            self._queue.put(job_id)
        return requeued_ids

    def start(self) -> None:
        """Recover interrupted jobs and start worker and optional scheduler threads."""
        with self._lock:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return
            self._stop_event.clear()
            self._schedule_wakeup.clear()
            self.recover_interrupted_jobs()
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="crawl-job-worker",
                daemon=True,
            )
            self._worker_thread.start()

            if self._enable_scheduler:
                self._load_schedule_setting()
                self._scheduler_thread = threading.Thread(
                    target=self._scheduler_loop,
                    name="crawl-job-scheduler",
                    daemon=True,
                )
                self._scheduler_thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signal background threads to stop and wait briefly for clean exit."""
        self._stop_event.set()
        self._schedule_wakeup.set()
        self._queue.put(None)
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=timeout)
            self._worker_thread = None
        if self._scheduler_thread is not None:
            self._scheduler_thread.join(timeout=timeout)
            self._scheduler_thread = None

    def enqueue(self, job_id: str) -> None:
        """Push a persisted job ID onto the worker queue."""
        self._queue.put(job_id)

    def update_schedule(self, time_schedule: str) -> None:
        """Reload the daily HH:MM crawl schedule and wake the scheduler loop."""
        self._time_schedule = self._normalize_time(time_schedule)
        self._last_scheduled_date = None
        self._schedule_wakeup.set()

    @property
    def current_schedule(self) -> str:
        """Return the currently active HH:MM schedule."""
        return self._time_schedule

    def _load_schedule_setting(self) -> None:
        try:
            with self._uow_factory() as uow:
                stored = uow.settings.get("timeSchedule")
            if stored:
                self._time_schedule = self._normalize_time(stored)
        except Exception:
            logger.warning("Failed to load timeSchedule setting; using default %s", self._time_schedule)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job_id is None:
                self._queue.task_done()
                break
            try:
                self.run_job(job_id)
            finally:
                self._queue.task_done()

    def run_job(self, job_id: str) -> None:
        """Execute a single queued job and persist lifecycle updates in SQLite."""
        with self._uow_factory() as uow:
            job = uow.crawl_jobs.mark_running(
                job_id,
                current_step="Starting",
                progress_pct=5,
                log_lines=[f"Worker started crawl job {job_id}."],
            )
            uow.commit()
        if job is None:
            return

        def _on_progress(message: str, step: str | None, pct: int | None) -> None:
            with self._uow_factory() as progress_uow:
                progress_uow.crawl_jobs.append_progress(
                    job_id,
                    current_step=step,
                    progress_pct=pct,
                    log_lines=[message] if message else (),
                )
                progress_uow.commit()

        try:
            result = self._pipeline.run_pipeline(
                job.sources,
                job_id=job.id,
                hours=float(job.params.get("hours", 24.0)),
                max_tabs=int(job.params.get("max_tabs", 3)),
                wait_sec=float(job.params.get("wait_sec", 4.0)),
                progress_callback=_on_progress,
            )
        except CrawlPipelineError as exc:
            logger.warning("Crawl job %s failed with %s: %s", job_id, exc.code, exc)
            with self._uow_factory() as uow:
                uow.crawl_jobs.mark_failed(
                    job_id,
                    error_code=exc.code,
                    error_message=str(exc),
                    log_lines=[str(exc)],
                )
                uow.commit()
        except Exception as exc:
            logger.exception("Unexpected error while executing crawl job %s", job_id)
            with self._uow_factory() as uow:
                uow.crawl_jobs.mark_failed(
                    job_id,
                    error_code="UNEXPECTED_ERROR",
                    error_message="Crawl pipeline failed unexpectedly.",
                    log_lines=[f"Unexpected pipeline error ({type(exc).__name__})."],
                )
                uow.commit()
        else:
            with self._uow_factory() as uow:
                uow.crawl_jobs.mark_completed(
                    job_id,
                    result=result,
                    current_step="Completed",
                    progress_pct=100,
                    log_lines=[f"Crawl job {job_id} completed successfully."],
                )
                uow.commit()

    def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            now = datetime.now()
            hhmm = now.strftime("%H:%M")
            today = now.strftime("%Y-%m-%d")
            if hhmm == self._time_schedule and self._last_scheduled_date != today:
                self._last_scheduled_date = today
                try:
                    self._manage_jobs.submit_job()
                except (CrawlJobAlreadyRunningError, NoCrawlSourcesError):
                    pass
                except Exception:
                    logger.exception("Scheduled crawl trigger failed.")
            self._schedule_wakeup.wait(timeout=20.0)
            self._schedule_wakeup.clear()

    @staticmethod
    def _normalize_time(value: str) -> str:
        cleaned = (value or "").strip()
        if _TIME_PATTERN.match(cleaned):
            return cleaned
        return "15:00"
