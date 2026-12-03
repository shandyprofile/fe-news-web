"""Adapter executing the legacy Python AI crawl pipeline in an isolated job directory."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlparse

from app.ai.contracts import CrawlPipelineError, ProgressCallback
from app.business.news.url_normalization import normalize_source_url

logger = logging.getLogger(__name__)

_PROGRESS_MARKERS = [
    ("INITIALIZING SHARED COMPONENTS", 15),
    ("All shared components ready", 20),
    ("INITIAL NAVIGATION", 25),
    ("NEWS DISCOVERY STEP", 30),
    ("ARTICLE CAPTURE STEP", 40),
    ("ARTICLE 1/", 45),
    ("ARTICLE 2/", 50),
    ("ARTICLE 3/", 55),
    ("CAPTURE COMPLETE", 60),
    ("RSS FEED PIPELINE", 35),
    ("STEP 1: FETCHING RSS", 40),
    ("STEP 3: EXTRACTING", 50),
    ("STEP 4: SUMMARIZATION", 60),
    ("STEP 5: EXPORT", 75),
    ("RSS PIPELINE COMPLETE", 80),
    ("PIPELINE COMPLETE", 80),
]

_STEP_MARKERS = [
    ("INITIALIZING", "init"),
    ("INITIAL NAVIGATION", "navigation"),
    ("NEWS DISCOVERY", "discovery"),
    ("ARTICLE CAPTURE", "capture"),
    ("SUMMARIZATION", "summarization"),
    ("RSS FEED PIPELINE", "rss"),
    ("FETCHING RSS", "rss_fetch"),
    ("EXTRACTING CONTENT", "rss_extract"),
    ("EXPORT", "export"),
    ("PIPELINE COMPLETE", "done"),
]

_HEADER_PREFIXES = ("Title:", "URL:", "Published:", "Image:", "Summary:")


def _estimate_pct(line: str) -> int | None:
    upper = line.upper()
    for marker, pct in _PROGRESS_MARKERS:
        if marker.upper() in upper:
            return pct
    return None


def _detect_step(line: str) -> str | None:
    upper = line.upper()
    for marker, step in _STEP_MARKERS:
        if marker in upper:
            return step
    return None


def _resolve_image_reference(
    raw_ref: str,
    *,
    job_dir: Path | None,
    upload_dir: Path | None,
    job_id: str | None,
) -> str | None:
    cleaned = raw_ref.strip()
    if not cleaned or cleaned.lower() in {"(none)", "none"}:
        return None
    if cleaned.startswith(("http://", "https://", "data:image/", "/images/")):
        return cleaned

    if job_dir is not None and upload_dir is not None and job_id:
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = (job_dir / candidate).resolve()
        if candidate.is_file() and candidate.is_relative_to(job_dir.resolve()):
            target_dir = upload_dir / "images" / job_id
            target_dir.mkdir(parents=True, exist_ok=True)
            dest = target_dir / candidate.name
            shutil.copy2(candidate, dest)
            return f"/images/{job_id}/{candidate.name}"
    return cleaned


def _parse_summary_text(
    raw_text: str,
    *,
    job_dir: Path | None = None,
    upload_dir: Path | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Parse both legacy ``SummaryManager`` format and header-based summary outputs."""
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
                continue
            if normalized:
                seen_urls.add(normalized)
                parsed["url"] = normalized
            source = urlparse(parsed["url"]).netloc.lower() or folder.name
            grouped.setdefault(source, []).append(parsed)
    return grouped


class LegacyCrawlPipelineAdapter:
    """Runs the legacy AI pipeline in an isolated per-job working directory."""

    def __init__(
        self,
        *,
        legacy_ai_dir: Path,
        jobs_dir: Path,
        seen_cache_path: Path,
        upload_dir: Path,
        timeout_seconds: float = 600.0,
        python_executable: Path | None = None,
        openai_api_key: str | None = None,
    ) -> None:
        self._legacy_ai_dir = legacy_ai_dir
        self._jobs_dir = jobs_dir
        self._seen_cache_path = seen_cache_path
        self._upload_dir = upload_dir
        self._timeout_seconds = timeout_seconds
        self._python_executable = python_executable
        self._openai_api_key = (openai_api_key or "").strip()

    def resolve_python_executable(self) -> str:
        """Select explicit legacy Python, ``<legacy_ai_dir>/.venv/bin/python``, or ``sys.executable``."""
        if self._python_executable is not None:
            return str(self._python_executable.resolve())
        venv_python = (self._legacy_ai_dir / ".venv" / "bin" / "python").resolve()
        if venv_python.is_file():
            return str(venv_python)
        return sys.executable

    def _prepare_job_config(self, job_dir: Path) -> Path:
        """Expose read-only legacy ``config/`` inside ``job_dir`` so relative prompt paths resolve."""
        legacy_config_dir = (self._legacy_ai_dir / "config").resolve()
        pipeline_cfg = legacy_config_dir / "pipeline_config.json"
        if not pipeline_cfg.is_file():
            raise CrawlPipelineError(
                "Legacy pipeline configuration directory is unavailable.",
                code="PIPELINE_CONFIG_MISSING",
            )
        target_config_dir = job_dir / "config"
        if not target_config_dir.exists() and not target_config_dir.is_symlink():
            try:
                target_config_dir.symlink_to(legacy_config_dir, target_is_directory=True)
            except OSError:
                shutil.copytree(legacy_config_dir, target_config_dir)
        return target_config_dir / "pipeline_config.json"

    def run_pipeline(
        self,
        sources: list[dict[str, Any]],
        *,
        job_id: str,
        hours: float = 24.0,
        max_tabs: int = 3,
        wait_sec: float = 4.0,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        def _emit(msg: str, step: str | None = None, pct: int | None = None) -> None:
            if progress_callback is not None:
                progress_callback(msg, step, pct)

        entrypoint = (self._legacy_ai_dir / "main.py").resolve()
        if not entrypoint.is_file():
            raise CrawlPipelineError(
                "Legacy AI pipeline entrypoint is not available.",
                code="PIPELINE_UNAVAILABLE",
            )

        resolved_api_key = self._openai_api_key or os.environ.get("OPENAI_API_KEY", "").strip()
        if not resolved_api_key:
            raise CrawlPipelineError(
                "OPENAI_API_KEY is not configured for crawl pipeline execution.",
                code="OPENAI_KEY_MISSING",
            )

        job_dir = (self._jobs_dir / job_id).resolve()
        seen_cache_path = self._seen_cache_path.resolve()
        job_dir.mkdir(parents=True, exist_ok=True)
        seen_cache_path.parent.mkdir(parents=True, exist_ok=True)
        config_path = self._prepare_job_config(job_dir)

        sources_path = job_dir / "sources.json"
        sources_path.write_text(
            json.dumps({"sources": sources}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _emit("Prepared isolated crawl job configuration", "init", 10)

        python_bin = self.resolve_python_executable()
        cmd = [
            python_bin,
            str(entrypoint),
            "--config",
            str(config_path),
            "--sources",
            str(sources_path),
            "--hours",
            str(hours),
            "--max-tabs",
            str(max_tabs),
            "--wait-sec",
            str(wait_sec),
            "--no-cache",
        ]

        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        resolved_legacy_dir = str(self._legacy_ai_dir.resolve())
        pythonpath = (
            f"{resolved_legacy_dir}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else resolved_legacy_dir
        )
        env = {
            **os.environ,
            "PYTHONPATH": pythonpath,
            "OPENAI_API_KEY": resolved_api_key,
            "HEADLESS": os.getenv("HEADLESS", "true"),
            "USE_PATCHRIGHT": os.getenv("USE_PATCHRIGHT", "true"),
            "MAX_ARTICLES": os.getenv("MAX_ARTICLES", "30"),
            "MAX_COST_USD": os.getenv("MAX_COST_USD", "2.00"),
            "SEEN_LINKS_DB_PATH": str(seen_cache_path),
        }

        _emit("Starting AI crawl pipeline subprocess…", "pipeline", 15)
        log_path = job_dir / "run_console.log"
        deadline = time.monotonic() + self._timeout_seconds
        try:
            process = subprocess.Popen(
                cmd,
                cwd=str(job_dir),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except OSError as exc:
            raise CrawlPipelineError(
                "Failed to start AI crawl pipeline process.",
                code="PIPELINE_START_FAILED",
            ) from exc

        try:
            with log_path.open("w", encoding="utf-8") as log_file:
                assert process.stdout is not None
                for line in process.stdout:
                    log_file.write(line)
                    stripped = line.strip()
                    if stripped:
                        _emit(stripped, _detect_step(stripped), _estimate_pct(stripped))
                    if time.monotonic() > deadline:
                        process.kill()
                        process.wait()
                        raise CrawlPipelineError(
                            "Crawl pipeline timed out.",
                            code="PIPELINE_TIMEOUT",
                        )
            return_code = process.wait()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

        if return_code != 0:
            raise CrawlPipelineError(
                f"Crawl pipeline exited with code {return_code}.",
                code="PIPELINE_EXIT_ERROR",
            )

        _emit("Pipeline subprocess finished, reading output files…", "reading", 85)
        today_dir = job_dir / "tmp" / "outputs" / "summaries" / datetime.now().strftime("%Y-%m-%d")
        if not today_dir.exists():
            summaries_base = job_dir / "tmp" / "outputs" / "summaries"
            candidates = sorted(summaries_base.iterdir()) if summaries_base.exists() else []
            today_dir = candidates[-1] if candidates else today_dir

        final_data = _read_output_directory(
            today_dir,
            job_dir=job_dir,
            upload_dir=self._upload_dir,
            job_id=job_id,
        )
        total_files = sum(len(items) for items in final_data.values())
        _emit(f"Read {total_files} summary files", "done", 100)
        return {
            "status": "success",
            "num_files": total_files,
            "data": final_data,
        }
