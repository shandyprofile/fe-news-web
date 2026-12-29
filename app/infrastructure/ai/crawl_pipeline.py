"""Self-contained internal crawl pipeline adapter and output parser."""

from __future__ import annotations

from collections.abc import Callable
import inspect
import json
import logging
import os
from pathlib import Path
import shutil
import threading
from typing import Any
from urllib.parse import urlparse

from app.ai.contracts import CrawlPipelineError, ProgressCallback
from app.ai.crawl_errors import CrawlCancelledError, format_crawl_log
from app.business.news.url_normalization import normalize_source_url
from app.infrastructure.crawling.engine import run_crawl_engine

logger = logging.getLogger(__name__)

_UNSAFE_IMAGE_SCHEMES = ("file:", "javascript:", "vbscript:")


def _resolve_image_reference(
    raw_ref: str,
    *,
    job_dir: Path | None,
    upload_dir: Path | None,
    job_id: str | None,
    on_security_drop: Callable[[str], None] | None = None,
) -> str | None:
    cleaned = raw_ref.strip()
    if not cleaned or cleaned.lower() in {"(none)", "none"}:
        return None
    lowered = cleaned.lower()
    if lowered.startswith(_UNSAFE_IMAGE_SCHEMES):
        logger.warning("Blocked unsafe image URI scheme in job %s: %s", job_id or "unknown", cleaned[:120])
        if on_security_drop is not None:
            on_security_drop(cleaned)
        return None
    if cleaned.startswith(("http://", "https://", "data:image/", "/images/")):
        return cleaned

    if job_dir is not None and upload_dir is not None and job_id:
        resolved_job_dir = job_dir.resolve()
        resolved_upload_dir = upload_dir.resolve()
        raw_path = Path(cleaned)
        candidates = (
            [raw_path.resolve()]
            if raw_path.is_absolute()
            else [
                (resolved_job_dir / raw_path).resolve(),
                (resolved_job_dir.parent / raw_path).resolve(),
                (resolved_job_dir.parent.parent / raw_path).resolve(),
                raw_path.resolve(),
            ]
        )
        candidate = next(
            (
                item
                for item in candidates
                if item.is_file() and item.is_relative_to(resolved_job_dir)
            ),
            None,
        )
        if candidate is not None:
            target_dir = resolved_upload_dir / "images" / job_id
            target_dir.mkdir(parents=True, exist_ok=True)
            dest_name = candidate.name
            dest = target_dir / dest_name
            if dest.exists() and dest.resolve() != candidate:
                dest_name = f"{candidate.parent.name}_{candidate.name}"
                dest = target_dir / dest_name
            shutil.copy2(candidate, dest)
            return f"/images/{job_id}/{dest_name}"
        if ".." in raw_path.parts or raw_path.is_absolute():
            logger.warning(
                "Blocked out-of-sandbox image path in job %s: %s",
                job_id,
                cleaned[:120],
            )
            if on_security_drop is not None:
                on_security_drop(cleaned)
            return None
    return cleaned


def _parse_summary_text(
    raw_text: str,
    *,
    job_dir: Path | None = None,
    upload_dir: Path | None = None,
    job_id: str | None = None,
    on_security_drop: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Parse both ``SummaryManager`` output and header-based summary outputs."""
    stripped_text = raw_text.strip()
    if not stripped_text:
        return {
            "title": "",
            "url": "",
            "content": "",
            "summary": None,
            "published_at": None,
            "images": [],
            "thumbnail": None,
        }

    lines = stripped_text.splitlines()
    title = ""
    url = ""
    published_at: str | None = None
    explicit_image: str | None = None
    explicit_summary_lines: list[str] = []
    body_lines: list[str] = []
    raw_images: list[str] = []

    section: str = "headers"
    in_explicit_summary = False

    for line in lines:
        if section == "headers":
            if line.strip() == "":
                section = "body"
                in_explicit_summary = False
                continue
            if line.startswith("Title:"):
                title = line.split("Title:", 1)[1].strip()
                in_explicit_summary = False
                continue
            if line.startswith("URL:"):
                url = line.split("URL:", 1)[1].strip()
                in_explicit_summary = False
                continue
            if line.startswith("Published:"):
                published_at = line.split("Published:", 1)[1].strip() or None
                in_explicit_summary = False
                continue
            if line.startswith("Image:"):
                explicit_image = line.split("Image:", 1)[1].strip() or None
                in_explicit_summary = False
                continue
            if line.startswith("Summary:"):
                rest = line.split("Summary:", 1)[1].strip()
                if rest:
                    explicit_summary_lines.append(rest)
                in_explicit_summary = True
                continue
            if in_explicit_summary:
                explicit_summary_lines.append(line)
                continue
            section = "body"

        if section == "body":
            if line.strip() == "Images:":
                section = "images"
                continue
            body_lines.append(line)
        elif section == "images":
            item = line.strip()
            if item.startswith("- "):
                item = item[2:].strip()
            if item:
                raw_images.append(item)

    if explicit_image:
        raw_images.insert(0, explicit_image)

    resolved_images: list[str] = []
    for raw_img in raw_images:
        resolved = _resolve_image_reference(
            raw_img,
            job_dir=job_dir,
            upload_dir=upload_dir,
            job_id=job_id,
            on_security_drop=on_security_drop,
        )
        if resolved and resolved not in resolved_images:
            resolved_images.append(resolved)

    summary_text = "\n".join(explicit_summary_lines).strip() or None
    content_text = "\n".join(body_lines).strip()
    if not content_text and summary_text:
        content_text = summary_text

    return {
        "title": title,
        "url": url,
        "content": content_text,
        "summary": summary_text,
        "published_at": published_at,
        "images": resolved_images,
        "thumbnail": resolved_images[0] if resolved_images else None,
    }


def _read_output_directory(
    summaries_root: Path,
    *,
    job_dir: Path | None = None,
    upload_dir: Path | None = None,
    job_id: str | None = None,
    on_security_drop: Callable[[str], None] | None = None,
    on_duplicate_drop: Callable[[str], None] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    if not summaries_root.exists():
        return {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    seen_urls: set[str] = set()
    for folder in sorted(summaries_root.iterdir()):
        if not (folder.is_dir() and folder.name.endswith("_articles")):
            continue
        for txt_file in sorted(folder.glob("*.txt")):
            content = txt_file.read_text(encoding="utf-8")
            parsed = _parse_summary_text(
                content,
                job_dir=job_dir,
                upload_dir=upload_dir,
                job_id=job_id,
                on_security_drop=on_security_drop,
            )
            url = parsed.get("url") or ""
            if not url:
                continue
            normalized = normalize_source_url(url)
            if normalized and normalized in seen_urls:
                logger.info(
                    "Skipping duplicate crawled output URL in job %s: %s",
                    job_id or "unknown",
                    normalized,
                )
                if on_duplicate_drop is not None:
                    on_duplicate_drop(normalized)
                continue
            if normalized:
                seen_urls.add(normalized)
                parsed["url"] = normalized
            source = urlparse(parsed["url"]).netloc.lower() or folder.name
            grouped.setdefault(source, []).append(parsed)
    return grouped


class InternalCrawlPipeline:
    """Runs the internal crawling, screening, and summarization pipeline per job."""

    def __init__(
        self,
        *,
        config_dir: Path,
        jobs_dir: Path,
        seen_cache_path: Path,
        upload_dir: Path,
        openai_api_key: str | None = None,
        llm_model: str = "gpt-4o-mini",
        engine_fn: Callable[..., Path] = run_crawl_engine,
    ) -> None:
        self._config_dir = config_dir
        self._jobs_dir = jobs_dir
        self._seen_cache_path = seen_cache_path
        self._upload_dir = upload_dir
        self._openai_api_key = (openai_api_key or "").strip()
        self._llm_model = llm_model
        self._engine_fn = engine_fn

    def run_pipeline(
        self,
        sources: list[dict[str, Any]],
        *,
        job_id: str,
        hours: float = 24.0,
        max_tabs: int = 3,
        wait_sec: float = 4.0,
        progress_callback: ProgressCallback | None = None,
        trigger: str = "MANUAL",
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        def _emit(msg: str, step: str | None = None, pct: int | None = None) -> None:
            if progress_callback is not None:
                progress_callback(msg, step, pct)

        def _log(
            level: str,
            code: str,
            message: str,
            *,
            step: str | None = None,
            pct: int | None = None,
            **ctx: object,
        ) -> None:
            _emit(
                format_crawl_log(
                    level=level,
                    trigger=trigger,
                    code=code,
                    message=message,
                    **ctx,
                ),
                step,
                pct,
            )

        if cancel_event is not None and cancel_event.is_set():
            raise CrawlCancelledError()

        resolved_api_key = self._openai_api_key or os.environ.get("OPENAI_API_KEY", "").strip()
        if not resolved_api_key:
            raise CrawlPipelineError(
                "OPENAI_API_KEY is not configured for crawl pipeline execution.",
                code="OPENAI_KEY_MISSING",
            )

        job_dir = (self._jobs_dir / job_id).resolve()
        upload_dir = self._upload_dir.resolve()
        seen_cache_path = self._seen_cache_path.resolve()
        job_dir.mkdir(parents=True, exist_ok=True)
        seen_cache_path.parent.mkdir(parents=True, exist_ok=True)

        sources_path = job_dir / "sources.json"
        sources_path.write_text(
            json.dumps({"sources": sources}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _log(
            "INFO",
            "JOB-INFO",
            "Prepared isolated crawl job configuration",
            step="init",
            pct=10,
            sources=len(sources),
        )

        engine_kwargs: dict[str, Any] = {
            "sources": sources,
            "job_dir": job_dir,
            "config_dir": self._config_dir,
            "seen_cache_path": seen_cache_path,
            "api_key": resolved_api_key,
            "llm_model_override": self._llm_model,
            "hours": hours,
            "max_tabs": max_tabs,
            "wait_sec": wait_sec,
            "progress_callback": progress_callback,
        }
        try:
            sig_params = inspect.signature(self._engine_fn).parameters
            supports_kwargs = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            )
            if supports_kwargs or "trigger" in sig_params:
                engine_kwargs["trigger"] = trigger
            if supports_kwargs or "cancel_event" in sig_params:
                engine_kwargs["cancel_event"] = cancel_event
        except (TypeError, ValueError):
            pass

        summaries_dir = self._engine_fn(**engine_kwargs)

        if cancel_event is not None and cancel_event.is_set():
            raise CrawlCancelledError()

        _log(
            "INFO",
            "JOB-INFO",
            "Crawl engine finished, reading output files",
            step="reading",
            pct=85,
        )
        final_data = _read_output_directory(
            summaries_dir,
            job_dir=job_dir,
            upload_dir=upload_dir,
            job_id=job_id,
            on_security_drop=lambda bad_ref: _log(
                "WARN",
                "SEC-004",
                "Blocked unsafe or out-of-sandbox image path",
                step="reading",
                ref=bad_ref[:100],
            ),
            on_duplicate_drop=lambda dup_url: _log(
                "INFO",
                "BIZ-002",
                "Skipped duplicate crawled output URL within job",
                step="reading",
                url=dup_url,
            ),
        )
        total_files = sum(len(items) for items in final_data.values())
        _log(
            "INFO",
            "JOB-INFO",
            f"Read {total_files} summary file(s)",
            step="done",
            pct=100,
            articles=total_files,
        )
        return {
            "status": "success",
            "num_files": total_files,
            "data": final_data,
        }
