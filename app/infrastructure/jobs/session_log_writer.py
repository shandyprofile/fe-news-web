"""Thread-safe per-day, per-session plain-text crawl log writer (`YYYY-MM-DD-ses-<N>.txt`)."""

from __future__ import annotations

from collections.abc import Sequence
import logging
import os
from pathlib import Path
import re
import threading

from app.ai.crawl_errors import now_vn, redact_secrets

logger = logging.getLogger(__name__)

_SAFE_BASENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.txt$")


class CrawlSessionLogWriter:
    """Allocates `YYYY-MM-DD-ses-1.txt`, `ses-2.txt`, ... and appends UTF-8 log lines."""

    def __init__(self, logs_dir: Path) -> None:
        self._logs_dir = Path(logs_dir).expanduser()
        self._lock = threading.Lock()

    @property
    def logs_dir(self) -> Path:
        """Return configured root directory for session `.txt` logs."""
        return self._logs_dir

    def allocate_session_file(
        self,
        *,
        job_id: str,
        trigger: str,
        date_str: str | None = None,
    ) -> str:
        """Atomically create the next `YYYY-MM-DD-ses-<N>.txt` file for the given day."""
        resolved_date = (date_str or now_vn().strftime("%Y-%m-%d")).strip()
        session_pattern = re.compile(rf"^{re.escape(resolved_date)}-ses-(\d+)\.txt$")

        with self._lock:
            self._logs_dir.mkdir(parents=True, exist_ok=True)
            max_idx = 0
            for entry in self._logs_dir.iterdir():
                if not entry.is_file():
                    continue
                match = session_pattern.match(entry.name)
                if match:
                    max_idx = max(max_idx, int(match.group(1)))

            next_idx = max_idx + 1
            while True:
                filename = f"{resolved_date}-ses-{next_idx}.txt"
                file_path = self._logs_dir / filename
                try:
                    fd = os.open(
                        str(file_path),
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                        0o644,
                    )
                except FileExistsError:
                    next_idx += 1
                    continue

                header = (
                    f"# FE News Crawl Log | file={filename} | job={job_id} "
                    f"| trigger={trigger.strip().upper()} | started_date={resolved_date}\n"
                )
                try:
                    os.write(fd, header.encode("utf-8"))
                finally:
                    os.close(fd)
                return filename

    def ensure_session_file(
        self,
        *,
        job_id: str,
        trigger: str,
        existing_filename: str | None = None,
        date_str: str | None = None,
    ) -> str:
        """Reuse a valid session filename if already assigned, otherwise allocate a new one."""
        cleaned = (existing_filename or "").strip()
        if cleaned and _SAFE_BASENAME_RE.match(cleaned) and ".." not in cleaned:
            with self._lock:
                self._logs_dir.mkdir(parents=True, exist_ok=True)
                target = self._logs_dir / cleaned
                if not target.exists():
                    header = (
                        f"# FE News Crawl Log | file={cleaned} | job={job_id} "
                        f"| trigger={trigger.strip().upper()}\n"
                    )
                    target.write_text(header, encoding="utf-8")
            return cleaned
        return self.allocate_session_file(
            job_id=job_id,
            trigger=trigger,
            date_str=date_str,
        )

    def append_lines(self, filename: str | None, lines: Sequence[str]) -> None:
        """Append one or more sanitized log lines to `logs/<filename>`."""
        cleaned_name = (filename or "").strip()
        if not cleaned_name or not _SAFE_BASENAME_RE.match(cleaned_name) or ".." in cleaned_name:
            return

        sanitized_lines: list[str] = []
        for raw in lines:
            if not raw or not str(raw).strip():
                continue
            clean_text, _ = redact_secrets(str(raw).replace("\r", "").strip())
            if clean_text:
                sanitized_lines.append(clean_text)
        if not sanitized_lines:
            return

        try:
            with self._lock:
                self._logs_dir.mkdir(parents=True, exist_ok=True)
                resolved_root = self._logs_dir.resolve()
                target = (resolved_root / cleaned_name).resolve()
                if not target.is_relative_to(resolved_root):
                    return
                with target.open("a", encoding="utf-8") as fh:
                    for item in sanitized_lines:
                        fh.write(item + "\n")
                    fh.flush()
        except OSError as exc:
            logger.warning("Could not write crawl session log %s: %s", cleaned_name, exc)
