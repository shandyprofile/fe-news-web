"""In-process background worker with startup recovery and daily schedule loop."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import inspect
import logging
import queue
import re
import threading
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import OperationalError

from app.ai.contracts import CrawlPipelineError
from app.ai.crawl_errors import (
    CrawlCancelledError,
    classify_llm_exception,
    format_crawl_log,
    format_server_crawl_log,
    is_formatted_crawl_log,
    normalize_pipeline_error_code,
    normalize_trigger,
    now_vn,
    redact_secrets,
)
from app.ai.pipeline import ProcessingPipeline
from app.application.jobs.manage_crawl_jobs import (
    CrawlJobAlreadyRunningError,
    ManageCrawlJobs,
    NoCrawlSourcesError,
    SessionLogPort,
)
from app.application.ports.repositories import CreateNewsInput
from app.application.unit_of_work import UnitOfWork
from app.business.jobs.entities import ClassificationStatus, CrawlJob, CrawlJobStatus

if TYPE_CHECKING:
    from app.application.ai.classify_news import ClassifyNews
    from app.application.news.manage_news import ManageNews

logger = logging.getLogger(__name__)
_TIME_PATTERN = re.compile(r"^(\d{1,2}):([0-5]\d)$")


class CrawlJobWorker:
    """Executes queued crawl jobs sequentially and manages daily scheduled triggers."""

    def __init__(
        self,
        *,
        uow_factory: Callable[[], UnitOfWork],
        pipeline: ProcessingPipeline,
        manage_jobs: ManageCrawlJobs,
        manage_news: ManageNews | None = None,
        classify_news: ClassifyNews | None = None,
        session_logger: SessionLogPort | None = None,
        enable_scheduler: bool = True,
        default_time_schedule: str = "15:00",
    ) -> None:
        self._uow_factory = uow_factory
        self._pipeline = pipeline
        self._manage_jobs = manage_jobs
        self._manage_news = manage_news
        self._classify_news = classify_news
        self._session_logger = session_logger
        self._enable_scheduler = enable_scheduler
        self._time_schedule = self._normalize_time(default_time_schedule)
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._schedule_wakeup = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._last_scheduled_date: str | None = None
        self._lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._done_events: dict[str, threading.Event] = {}
        self._active_log_files: dict[str, str] = {}
        self._forced_cancel_timeout_sec: float = 2.5

    @staticmethod
    def _job_trigger(job: CrawlJob) -> str:
        raw_trigger = job.params.get("trigger") if isinstance(job.params, dict) else None
        return normalize_trigger(
            str(raw_trigger) if raw_trigger else None,
            created_by=job.created_by,
        )

    def _resolve_session_log_file(
        self,
        job: CrawlJob,
        *,
        trigger: str,
        allocate_if_missing: bool = False,
    ) -> str | None:
        with self._cancel_lock:
            cached = self._active_log_files.get(job.id)
        if cached:
            return cached
        existing_name = (
            str(job.params.get("log_file") or "").strip()
            if isinstance(job.params, dict)
            else ""
        ) or None
        if existing_name or not allocate_if_missing or self._session_logger is None:
            return existing_name
        return self._session_logger.ensure_session_file(
            job_id=job.id,
            trigger=trigger,
            existing_filename=existing_name,
        )

    def _write_session_log(self, log_file: str | None, lines: list[str]) -> None:
        if self._session_logger is not None and log_file and lines:
            self._session_logger.append_lines(log_file, lines)

    def recover_interrupted_jobs(self) -> list[str]:
        """Mark interrupted RUNNING/PENDING jobs failed and re-queue QUEUED jobs."""
        requeued_ids: list[str] = []
        interrupted_logs: list[tuple[str | None, str]] = []
        try:
            with self._uow_factory() as uow:
                interrupted = uow.crawl_jobs.list_by_statuses(
                    [CrawlJobStatus.RUNNING.value, CrawlJobStatus.PENDING.value]
                )
                for job in interrupted:
                    trigger = self._job_trigger(job)
                    interrupted_line = format_crawl_log(
                        level="ERROR",
                        trigger=trigger,
                        code="WORKER_INTERRUPTED",
                        message="Marked failed on startup after unexpected worker interruption",
                    )
                    uow.crawl_jobs.mark_failed(
                        job.id,
                        error_code="WORKER_INTERRUPTED",
                        error_message="Crawl job was interrupted by an application restart.",
                        log_lines=[interrupted_line],
                    )
                    interrupted_logs.append(
                        (
                            self._resolve_session_log_file(job, trigger=trigger),
                            interrupted_line,
                        )
                    )

                queued = uow.crawl_jobs.list_by_statuses([CrawlJobStatus.QUEUED.value])
                for job in queued:
                    requeued_ids.append(job.id)

                stale_cls = uow.crawl_jobs.list_by_classification_status(
                    ClassificationStatus.RUNNING.value
                )
                for job in stale_cls:
                    updated_cls = uow.crawl_jobs.mark_classification_failed(
                        job.id,
                        error_message="AI classification was interrupted by an application restart.",
                        error_code="BIZ-006",
                    )
                    if updated_cls is not None and updated_cls.progress_logs:
                        interrupted_logs.append(
                            (
                                self._resolve_session_log_file(
                                    updated_cls,
                                    trigger=self._job_trigger(updated_cls),
                                ),
                                updated_cls.progress_logs[-1],
                            )
                        )
                uow.commit()
        except OperationalError:
            logger.warning("crawl_jobs table is not available yet; skipping startup job recovery.")
            return []

        for log_file, line in interrupted_logs:
            self._write_session_log(log_file, [line])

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
        with self._cancel_lock:
            for ev in self._cancel_events.values():
                ev.set()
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

    def _spawn_replacement_worker_thread(self) -> None:
        """Detach a hung worker thread after forced cancel and start a fresh consumer."""
        with self._lock:
            if self._stop_event.is_set():
                return
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="crawl-job-worker",
                daemon=True,
            )
            self._worker_thread.start()

    def request_cancel(self, job_id: str | None = None) -> CrawlJob | None:
        """Signal an active or queued crawl job to stop and guarantee transition to CANCELLED."""
        with self._uow_factory() as uow:
            job = (
                uow.crawl_jobs.get_by_id(job_id)
                if job_id
                else uow.crawl_jobs.get_active_job()
            )
            if job is None:
                return None

            trigger = self._job_trigger(job)
            log_file = self._resolve_session_log_file(job, trigger=trigger)
            with self._cancel_lock:
                cancel_ev = self._cancel_events.get(job.id)
                done_ev = self._done_events.get(job.id)

            if cancel_ev is not None:
                cancel_ev.set()
                if (job.current_step or "").lower() != "stopping":
                    stop_line = format_crawl_log(
                        level="WARN",
                        trigger=trigger,
                        code="JOB-STOP",
                        message=f"Stop requested by administrator for crawl job {job.id}",
                    )
                    logger.warning(
                        "%s",
                        format_server_crawl_log(
                            job_id=job.id,
                            step="STOPPING",
                            level="WARN",
                            trigger=trigger,
                            code="JOB-STOP",
                            message="Stop requested by administrator",
                        ),
                    )
                    uow.crawl_jobs.append_progress(
                        job.id,
                        current_step="Stopping",
                        log_lines=[stop_line],
                    )
                    uow.commit()
                    self._write_session_log(log_file, [stop_line])
            else:
                stop_line = format_crawl_log(
                    level="WARN",
                    trigger=trigger,
                    code="JOB-STOP",
                    message=f"Crawl job {job.id} stopped by administrator",
                )
                cancelled = uow.crawl_jobs.mark_cancelled(
                    job.id,
                    current_step="Cancelled",
                    log_lines=[stop_line],
                )
                uow.commit()
                self._write_session_log(log_file, [stop_line])
                return cancelled

        finished_in_time = (
            done_ev.wait(timeout=self._forced_cancel_timeout_sec)
            if done_ev is not None
            else True
        )

        if not finished_in_time:
            # Fail-safe: worker thread is blocked in an uninterruptible I/O call.
            # Force-finalize the job as CANCELLED and spawn a fresh worker consumer
            # so the dashboard and subsequent crawl jobs are never deadlocked.
            forced_line = format_crawl_log(
                level="WARN",
                trigger=trigger,
                code="JOB-STOP",
                message=f"Crawl job {job.id} stopped by administrator",
            )
            logger.warning(
                "%s",
                format_server_crawl_log(
                    job_id=job.id,
                    step="CANCELLED",
                    level="WARN",
                    trigger=trigger,
                    code="JOB-STOP",
                    message=f"Force-cancelled unresponsive crawl job {job.id}",
                ),
            )
            with self._cancel_lock:
                self._cancel_events.pop(job.id, None)
                self._done_events.pop(job.id, None)
                self._active_log_files.pop(job.id, None)
            with self._uow_factory() as uow:
                current = uow.crawl_jobs.get_by_id(job.id)
                if current is not None and current.status != CrawlJobStatus.CANCELLED.value:
                    uow.crawl_jobs.mark_cancelled(
                        job.id,
                        current_step="Cancelled",
                        log_lines=[forced_line],
                    )
                    uow.commit()
                    self._write_session_log(log_file, [forced_line])
            self._spawn_replacement_worker_thread()

        with self._uow_factory() as uow:
            return uow.crawl_jobs.get_by_id(job.id)

    def update_schedule(self, time_schedule: str) -> None:
        """Reload the daily HH:MM crawl schedule and wake the scheduler loop."""
        self._time_schedule = self._normalize_time(time_schedule)
        self._last_scheduled_date = None
        logger.info("Updated daily crawl schedule to %s (UTC+7).", self._time_schedule)
        self._schedule_wakeup.set()

    @property
    def current_schedule(self) -> str:
        """Return the currently active HH:MM schedule."""
        return self._time_schedule

    @property
    def is_stopping(self) -> bool:
        """Return True once worker shutdown has been signaled."""
        return self._stop_event.is_set()

    def _load_schedule_setting(self) -> None:
        try:
            with self._uow_factory() as uow:
                stored = uow.settings.get("timeSchedule")
            if stored:
                self._time_schedule = self._normalize_time(stored)
            logger.info("Loaded daily crawl schedule: %s (UTC+7).", self._time_schedule)
        except Exception:
            logger.warning("Failed to load timeSchedule setting; using default %s", self._time_schedule)

    def _worker_loop(self) -> None:
        this_thread = threading.current_thread()
        while not self._stop_event.is_set() and self._worker_thread is this_thread:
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
        cancel_event = threading.Event()
        done_event = threading.Event()
        with self._cancel_lock:
            self._cancel_events[job_id] = cancel_event
            self._done_events[job_id] = done_event

        log_file: str | None = None
        try:
            with self._uow_factory() as uow:
                existing = uow.crawl_jobs.get_by_id(job_id)
                if existing is None or existing.status == CrawlJobStatus.CANCELLED.value:
                    return
                trigger = self._job_trigger(existing)
                log_file = self._resolve_session_log_file(
                    existing,
                    trigger=trigger,
                    allocate_if_missing=True,
                )
                if log_file:
                    with self._cancel_lock:
                        self._active_log_files[job_id] = log_file
                start_line = format_crawl_log(
                    level="INFO",
                    trigger=trigger,
                    code="JOB-START",
                    message=f"Worker started crawl job {job_id}",
                    sources=len(existing.sources),
                    file=log_file,
                )
                job = uow.crawl_jobs.mark_running(
                    job_id,
                    current_step="Starting",
                    progress_pct=5,
                    log_lines=[start_line],
                )
                uow.commit()
            if job is None:
                return

            self._write_session_log(log_file, [start_line])
            logger.info(
                "%s",
                format_server_crawl_log(
                    job_id=job_id,
                    step="STARTING",
                    level="INFO",
                    trigger=trigger,
                    code="JOB-START",
                    message=f"Worker started crawl job {job_id}",
                    sources=len(job.sources),
                    file=log_file,
                ),
            )

            def _on_progress(message: str, step: str | None, pct: int | None) -> None:
                if cancel_event.is_set():
                    raise CrawlCancelledError()
                formatted_line = ""
                if message:
                    formatted_line = (
                        message
                        if is_formatted_crawl_log(message)
                        else format_crawl_log(
                            level="INFO",
                            trigger=trigger,
                            code="JOB-INFO",
                            message=message,
                        )
                    )
                    if "[ERROR-" in formatted_line:
                        logger.error("[job=%s] %s", job_id, formatted_line)
                    elif "[WARN-" in formatted_line:
                        logger.warning("[job=%s] %s", job_id, formatted_line)
                    else:
                        logger.info("[job=%s] %s", job_id, formatted_line)
                    self._write_session_log(log_file, [formatted_line])
                with self._uow_factory() as progress_uow:
                    progress_uow.crawl_jobs.append_progress(
                        job_id,
                        current_step=step,
                        progress_pct=pct,
                        log_lines=[formatted_line] if formatted_line else (),
                    )
                    progress_uow.commit()

            created_ids: list[int] = []
            try:
                if cancel_event.is_set():
                    raise CrawlCancelledError()

                pipeline_kwargs: dict[str, Any] = {
                    "job_id": job.id,
                    "hours": float(job.params.get("hours", 24.0)),
                    "max_tabs": int(job.params.get("max_tabs", 3)),
                    "wait_sec": float(job.params.get("wait_sec", 4.0)),
                    "progress_callback": _on_progress,
                }
                try:
                    sig_params = inspect.signature(self._pipeline.run_pipeline).parameters
                    supports_kwargs = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                    )
                    if supports_kwargs or "trigger" in sig_params:
                        pipeline_kwargs["trigger"] = trigger
                    if supports_kwargs or "cancel_event" in sig_params:
                        pipeline_kwargs["cancel_event"] = cancel_event
                except (TypeError, ValueError):
                    pass

                result = self._pipeline.run_pipeline(job.sources, **pipeline_kwargs)
                if cancel_event.is_set():
                    raise CrawlCancelledError()

                created_ids = self._import_crawled_articles(
                    job_id=job.id,
                    result=result,
                    created_by=job.created_by,
                    trigger=trigger,
                    on_progress=_on_progress,
                )
                if cancel_event.is_set():
                    raise CrawlCancelledError()
            except CrawlCancelledError:
                cancel_line = format_crawl_log(
                    level="WARN",
                    trigger=trigger,
                    code="JOB-STOP",
                    message=f"Crawl job {job_id} stopped by administrator",
                )
                wrote_cancel = False
                with self._uow_factory() as uow:
                    current = uow.crawl_jobs.get_by_id(job_id)
                    if current is not None and current.status != CrawlJobStatus.CANCELLED.value:
                        uow.crawl_jobs.mark_cancelled(
                            job_id,
                            current_step="Cancelled",
                            log_lines=[cancel_line],
                        )
                        uow.commit()
                        wrote_cancel = True
                if wrote_cancel:
                    logger.info(
                        "%s",
                        format_server_crawl_log(
                            job_id=job_id,
                            step="CANCELLED",
                            level="WARN",
                            trigger=trigger,
                            code="JOB-STOP",
                            message=f"Crawl job {job_id} stopped by administrator",
                        ),
                    )
                    self._write_session_log(log_file, [cancel_line])
                return
            except CrawlPipelineError as exc:
                if cancel_event.is_set():
                    return
                std_code = normalize_pipeline_error_code(exc.code)
                clean_msg, was_red = redact_secrets(str(exc))
                err_lines: list[str] = []
                if was_red:
                    err_lines.append(
                        format_crawl_log(
                            level="WARN",
                            trigger=trigger,
                            code="SEC-003",
                            message="Redacted sensitive credential from pipeline error message",
                        )
                    )
                err_lines.append(
                    format_crawl_log(
                        level="ERROR",
                        trigger=trigger,
                        code=std_code,
                        message=clean_msg,
                    )
                )
                wrote_fail = False
                with self._uow_factory() as uow:
                    current = uow.crawl_jobs.get_by_id(job_id)
                    if current is not None and current.status != CrawlJobStatus.CANCELLED.value:
                        uow.crawl_jobs.mark_failed(
                            job_id,
                            error_code=std_code,
                            error_message=clean_msg,
                            log_lines=err_lines,
                        )
                        uow.commit()
                        wrote_fail = True
                if wrote_fail:
                    logger.warning(
                        "%s",
                        format_server_crawl_log(
                            job_id=job_id,
                            step="FAILED",
                            level="ERROR",
                            trigger=trigger,
                            code=std_code,
                            message=clean_msg,
                        ),
                    )
                    self._write_session_log(log_file, err_lines)
                return
            except Exception as exc:
                if cancel_event.is_set():
                    return
                clean_msg, _ = redact_secrets(f"Unexpected pipeline error ({type(exc).__name__}): {exc}")
                err_line = format_crawl_log(
                    level="ERROR",
                    trigger=trigger,
                    code="BIZ-006",
                    message=clean_msg[:220],
                )
                wrote_err = False
                with self._uow_factory() as uow:
                    current = uow.crawl_jobs.get_by_id(job_id)
                    if current is not None and current.status != CrawlJobStatus.CANCELLED.value:
                        uow.crawl_jobs.mark_failed(
                            job_id,
                            error_code="BIZ-006",
                            error_message="Crawl pipeline failed unexpectedly.",
                            log_lines=[err_line],
                        )
                        uow.commit()
                        wrote_err = True
                if wrote_err:
                    logger.exception("Unexpected error while executing crawl job %s", job_id)
                    self._write_session_log(log_file, [err_line])
                return

            if cancel_event.is_set():
                return

            should_classify = bool(created_ids and self._classify_news is not None and not cancel_event.is_set())
            claimed_classification = False
            cls_started_line: str | None = None
            done_line = format_crawl_log(
                level="INFO",
                trigger=trigger,
                code="JOB-DONE",
                message=f"Crawl job {job_id} completed successfully",
                imported=len(created_ids),
            )
            wrote_done = False
            with self._uow_factory() as uow:
                current = uow.crawl_jobs.get_by_id(job_id)
                if current is not None and current.status != CrawlJobStatus.CANCELLED.value:
                    uow.crawl_jobs.mark_completed(
                        job_id,
                        result=result,
                        current_step="Completed",
                        progress_pct=100,
                        log_lines=[done_line],
                    )
                    if should_classify:
                        claimed_classification = uow.crawl_jobs.try_start_classification(job_id)
                        if claimed_classification:
                            refreshed = uow.crawl_jobs.get_by_id(job_id)
                            if refreshed is not None and refreshed.progress_logs:
                                cls_started_line = refreshed.progress_logs[-1]
                    uow.commit()
                    wrote_done = True

            if not wrote_done:
                return

            completion_lines = [done_line]
            if cls_started_line:
                completion_lines.append(cls_started_line)
            self._write_session_log(log_file, completion_lines)

            # Run AI classification ONLY AFTER all crawling & importing has COMPLETED.
            if should_classify and claimed_classification:
                if cancel_event.is_set():
                    self._manage_jobs.mark_classification_failed(
                        job.id,
                        error_message="Stopped by administrator before AI classification.",
                        error_code="JOB-STOP",
                    )
                    return
                self._classify_imported_articles(
                    job_id=job.id,
                    created_ids=created_ids,
                )
        finally:
            with self._cancel_lock:
                self._cancel_events.pop(job_id, None)
                self._done_events.pop(job_id, None)
                self._active_log_files.pop(job_id, None)
            done_event.set()

    def _import_crawled_articles(
        self,
        *,
        job_id: str,
        result: dict[str, Any] | None,
        created_by: int | None,
        trigger: str,
        on_progress: Callable[[str, str | None, int | None], None],
    ) -> list[int]:
        """Persist all crawled articles as drafts before marking the crawl job completed."""
        if self._manage_news is None or not isinstance(result, dict):
            return []
        raw_data = result.get("data")
        if not isinstance(raw_data, dict):
            return []

        inputs: list[CreateNewsInput] = []
        skipped_invalid = 0
        for group in raw_data.values():
            if not isinstance(group, list):
                continue
            for item in group:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                content = str(item.get("content") or "").strip()
                if not title or not content or content.lower() == "summary unavailable":
                    skipped_invalid += 1
                    continue
                summary_val = item.get("summary")
                summary = str(summary_val).strip() or None if summary_val is not None else None
                tags_val = item.get("tags")
                tags = str(tags_val).strip() or None if tags_val is not None else None
                image_val = item.get("thumbnail") or item.get("image_url")
                image_url = str(image_val).strip() or None if image_val else None
                src_val = item.get("url") or item.get("source_url")
                source_url = str(src_val).strip() or None if src_val else None
                inputs.append(
                    CreateNewsInput(
                        title=title,
                        content=content,
                        summary=summary,
                        category=None,
                        tags=tags,
                        image_url=image_url,
                        source_url=source_url,
                        status="draft",
                        created_type="crawler",
                        created_by=created_by,
                    )
                )

        if skipped_invalid > 0:
            on_progress(
                format_crawl_log(
                    level="WARN",
                    trigger=trigger,
                    code="OUT-003",
                    message="Skipped invalid or empty article summary record(s) before DB import",
                    skipped=skipped_invalid,
                ),
                "importing",
                94,
            )

        if not inputs:
            self._manage_jobs.record_import_result(job_id, imported_news_ids=[])
            return []

        on_progress(
            format_crawl_log(
                level="INFO",
                trigger=trigger,
                code="JOB-INFO",
                message=f"Importing {len(inputs)} crawled article(s)",
                candidates=len(inputs),
            ),
            "importing",
            95,
        )
        try:
            import_result = self._manage_news.import_crawler_drafts(
                inputs,
                created_by=created_by,
            )
        except Exception as exc:
            clean_err, _ = redact_secrets(str(exc))
            raise CrawlPipelineError(
                f"Failed to save crawled drafts into SQLite: {clean_err[:200]}",
                code="BIZ-006",
            ) from exc

        created_ids = [news.id for news in import_result.created_news]
        dup_count = len(import_result.skipped_duplicates)
        self._manage_jobs.record_import_result(
            job_id,
            imported_news_ids=created_ids,
        )
        if dup_count > 0:
            on_progress(
                format_crawl_log(
                    level="INFO",
                    trigger=trigger,
                    code="BIZ-002",
                    message="Skipped duplicate crawled article(s) already stored in database",
                    imported=len(created_ids),
                    duplicates=dup_count,
                ),
                "importing",
                98,
            )
        else:
            on_progress(
                format_crawl_log(
                    level="INFO",
                    trigger=trigger,
                    code="JOB-INFO",
                    message=f"Imported {len(created_ids)} new draft(s)",
                    imported=len(created_ids),
                ),
                "importing",
                98,
            )
        return created_ids

    def _classify_imported_articles(
        self,
        *,
        job_id: str,
        created_ids: list[int],
    ) -> None:
        """Run AI category classification strictly after crawl job completion."""
        if not created_ids or self._classify_news is None:
            return
        try:
            cls_items = self._classify_news.classify_drafts(
                news_ids=created_ids,
                persist=True,
            )
        except Exception as exc:
            err_code = classify_llm_exception(exc)
            clean_err, _ = redact_secrets(str(exc))
            logger.warning(
                "Post-crawl AI classification failed for job %s [%s]: %s",
                job_id,
                err_code,
                clean_err,
            )
            self._manage_jobs.mark_classification_failed(
                job_id,
                error_message=clean_err,
                error_code=err_code,
            )
            return

        serialized_cls = [
            {
                "id": item.id,
                "category_id": item.category_id,
                "confidence": item.confidence,
            }
            for item in cls_items
        ]
        self._manage_jobs.mark_classification_completed(
            job_id,
            results=serialized_cls,
        )

    def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            now = now_vn()
            hhmm = now.strftime("%H:%M")
            today = now.strftime("%Y-%m-%d")
            if hhmm == self._time_schedule and self._last_scheduled_date != today:
                self._last_scheduled_date = today
                try:
                    self._manage_jobs.submit_job(trigger="SCHEDULE")
                except CrawlJobAlreadyRunningError as exc:
                    skip_line = format_crawl_log(
                        level="WARN",
                        trigger="SCHEDULE",
                        code="BIZ-005",
                        message=f"Skipped scheduled crawl at {hhmm} because crawl job is already active",
                        active_job=exc.active_job_id,
                    )
                    logger.info(
                        "%s",
                        format_server_crawl_log(
                            job_id=exc.active_job_id,
                            step="SCHEDULER",
                            level="WARN",
                            trigger="SCHEDULE",
                            code="BIZ-005",
                            message=f"Skipped scheduled crawl at {hhmm} because crawl job is already active",
                            active_job=exc.active_job_id,
                        ),
                    )
                    active_job = self._manage_jobs.get_active_job()
                    if active_job is not None:
                        self._write_session_log(
                            self._resolve_session_log_file(
                                active_job,
                                trigger=self._job_trigger(active_job),
                            ),
                            [skip_line],
                        )
                except NoCrawlSourcesError:
                    logger.warning(
                        "%s",
                        format_server_crawl_log(
                            job_id="none",
                            step="SCHEDULER",
                            level="WARN",
                            trigger="SCHEDULE",
                            code="BIZ-006",
                            message=f"Skipped scheduled crawl at {hhmm} because no enabled crawl sources exist",
                        ),
                    )
                except Exception:
                    logger.exception("Scheduled crawl trigger failed.")
            self._schedule_wakeup.wait(timeout=20.0)
            self._schedule_wakeup.clear()

    @staticmethod
    def parse_schedule_time(value: str) -> str | None:
        """Parse 24-hour `H:MM` or `HH:MM` into canonical `HH:MM`, or return `None`."""
        cleaned = (value or "").strip()
        match = _TIME_PATTERN.match(cleaned)
        if not match:
            return None
        hour = int(match.group(1))
        minute = int(match.group(2))
        if not (0 <= hour <= 23):
            return None
        return f"{hour:02d}:{minute:02d}"

    @classmethod
    def _normalize_time(cls, value: str) -> str:
        parsed = cls.parse_schedule_time(value)
        return parsed if parsed is not None else "15:00"
