"""Framework-independent crawl processing pipeline protocol."""

from __future__ import annotations

import threading
from typing import Any, Protocol

from .contracts import ProgressCallback


class ProcessingPipeline(Protocol):
    """Port for running the crawl/summarization pipeline for a batch of sources."""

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
    ) -> dict[str, Any]: ...
