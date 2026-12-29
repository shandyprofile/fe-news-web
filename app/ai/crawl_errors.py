"""Standardized error codes, secret redaction, and log formatting for crawl jobs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

from .contracts import (
    ClassificationConfigurationError,
    CrawlPipelineError,
    InvalidLLMResponseError,
    LLMRequestError,
    LLMTimeoutError,
)

_VN_TZ = timezone(timedelta(hours=7))

_FORMATTED_UI_LOG_RE = re.compile(
    r"^\[\d{2}:\d{2}:\d{2}\] \[(?:INFO|WARN|ERROR)-(?:MANUAL|SCHEDULE)\] \[[A-Z0-9-]+\] "
)

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}\b"),
    re.compile(r"(?i)\b(api[_-]?key\s*[:=]\s*)([^\s,;'\"}]+)"),
)

_HTTP_CODE_RE = re.compile(r"\bHTTP\s+(\d{3})\b|\bstatus(?:\s+code)?\s*[:=]?\s*(\d{3})\b", re.IGNORECASE)


class OpenAICallError(CrawlPipelineError):
    """Structured OpenAI API or output error carrying standardized code and fatality."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        fatal: bool = False,
        http_status: int | None = None,
    ) -> None:
        clean_msg, _ = redact_secrets(message)
        super().__init__(clean_msg, code=code)
        self.fatal = fatal
        self.http_status = http_status


class CrawlCancelledError(CrawlPipelineError):
    """Raised when an administrator stops an active crawl job."""

    def __init__(self, message: str = "Crawl job stopped by administrator.") -> None:
        super().__init__(message, code="JOB-STOP")


def now_vn() -> datetime:
    """Return current naive datetime in Vietnam time (UTC+7)."""
    return datetime.now(_VN_TZ).replace(tzinfo=None)


def redact_secrets(text: str | None) -> tuple[str, bool]:
    """Scrub API keys and bearer tokens from log strings; return (clean_text, was_redacted)."""
    if not text:
        return "", False
    cleaned = str(text)
    redacted = False
    for idx, pattern in enumerate(_SECRET_PATTERNS):
        if pattern.search(cleaned):
            redacted = True
            if idx == 2:
                cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
            elif idx == 1:
                cleaned = pattern.sub("Bearer [REDACTED]", cleaned)
            else:
                cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned, redacted


def normalize_trigger(trigger: str | None, *, created_by: int | None = None) -> str:
    """Normalize trigger label to 'MANUAL' or 'SCHEDULE'."""
    if trigger:
        upper = trigger.strip().upper()
        if upper in {"MANUAL", "SCHEDULE"}:
            return upper
    return "MANUAL" if created_by is not None else "SCHEDULE"


def is_formatted_crawl_log(line: str) -> bool:
    """Return True if ``line`` already follows the UI crawl log template."""
    return bool(_FORMATTED_UI_LOG_RE.match((line or "").strip()))


def _format_context(context: dict[str, object]) -> tuple[str, bool]:
    parts: list[str] = []
    any_redacted = False
    for key, val in context.items():
        if val is None or val == "":
            continue
        raw_val = str(val).replace("\n", " ").strip()
        if not raw_val:
            continue
        clean_val, was_red = redact_secrets(raw_val)
        any_redacted = any_redacted or was_red
        if len(clean_val) > 140:
            clean_val = clean_val[:137] + "..."
        parts.append(f"{key}={clean_val}")
    return " ".join(parts), any_redacted


def format_crawl_log(
    *,
    level: str,
    trigger: str,
    code: str,
    message: str,
    timestamp: datetime | None = None,
    **context: object,
) -> str:
    """Format a single UI crawl log line: ``[HH:MM:SS] [LEVEL-TRIGGER] [CODE] Message | key=value``."""
    ts = (timestamp or now_vn()).strftime("%H:%M:%S")
    lvl = (level or "INFO").strip().upper()
    if lvl not in {"INFO", "WARN", "ERROR"}:
        lvl = "INFO"
    trig = normalize_trigger(trigger)
    clean_msg, _ = redact_secrets((message or "").replace("\n", " ").strip())
    ctx_str, _ = _format_context(context)
    base = f"[{ts}] [{lvl}-{trig}] [{code.strip().upper()}] {clean_msg}"
    return f"{base} | {ctx_str}" if ctx_str else base


def format_server_crawl_log(
    *,
    job_id: str,
    step: str | None,
    level: str,
    trigger: str,
    code: str,
    message: str,
    timestamp: datetime | None = None,
    **context: object,
) -> str:
    """Format a full server/file crawl log line with date, job ID, and step."""
    ts = (timestamp or now_vn()).strftime("%Y-%m-%d %H:%M:%S")
    lvl = (level or "INFO").strip().upper()
    if lvl not in {"INFO", "WARN", "ERROR"}:
        lvl = "INFO"
    trig = normalize_trigger(trigger)
    step_label = (step or "PIPELINE").strip().upper()
    clean_msg, _ = redact_secrets((message or "").replace("\n", " ").strip())
    ctx_str, _ = _format_context(context)
    base = f"[{ts}] [{lvl}-{trig}] [job={job_id}] [{step_label}] [{code.strip().upper()}] {clean_msg}"
    return f"{base} | {ctx_str}" if ctx_str else base


def classify_web_exception(exc: BaseException) -> tuple[str, str]:
    """Map a website/RSS exception to ``(WEB-00x, concise_reason)``."""
    raw, _ = redact_secrets(str(exc) or type(exc).__name__)
    lowered = raw.lower()
    if "timeout" in lowered or "timed out" in lowered:
        return "WEB-002", raw[:180]
    http_match = _HTTP_CODE_RE.search(raw)
    if http_match or any(tok in lowered for tok in ("403", "404", "500", "502", "503", "forbidden", "not found")):
        return "WEB-003", raw[:180]
    return "WEB-001", raw[:180]


def classify_llm_exception(exc: BaseException) -> str:
    """Map post-crawl ``ClassifyNews`` exceptions to standardized ``OAI/OUT/BIZ`` codes."""
    if isinstance(exc, OpenAICallError):
        return exc.code
    raw = str(exc).lower()
    if isinstance(exc, ClassificationConfigurationError):
        if "no categories" in raw:
            return "BIZ-006"
        return "OAI-001"
    if isinstance(exc, LLMTimeoutError):
        return "OAI-004"
    if isinstance(exc, InvalidLLMResponseError):
        if "invalid json" in raw or "must be an object" in raw:
            return "OUT-001"
        return "OUT-005"
    if isinstance(exc, LLMRequestError):
        if "401" in raw or "403" in raw or "authentication" in raw:
            return "OAI-001"
        if "insufficient_quota" in raw or "quota" in raw:
            return "OAI-002"
        if "429" in raw or "rate" in raw:
            return "OAI-003"
        if "400" in raw or "404" in raw or "422" in raw:
            return "OAI-006"
        return "OAI-005"
    return "OAI-005"


def normalize_pipeline_error_code(raw_code: str | None) -> str:
    """Translate legacy/internal pipeline error codes to standardized taxonomy codes."""
    code = (raw_code or "").strip().upper()
    mapping = {
        "OPENAI_KEY_MISSING": "OAI-001",
        "COST_BUDGET_EXCEEDED": "SEC-001",
        "PIPELINE_CONFIG_MISSING": "BIZ-006",
        "PIPELINE_UNAVAILABLE": "BIZ-006",
        "CANCELLED": "JOB-STOP",
    }
    return mapping.get(code, code or "BIZ-006")
