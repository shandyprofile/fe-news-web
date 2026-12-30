"""
Article classifier: given a per-article screenshot, decide whether the
article matches both (a) a user-supplied topic and (b) today's date.

The vision LLM extracts the topic verdict and the *printed* publish date.
Today-match is computed in Python against ``today_date`` so the LLM cannot
hallucinate a date by echoing the value we passed in.
"""

import concurrent.futures
from collections.abc import Callable
import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from app.ai.crawl_errors import CrawlCancelledError, OpenAICallError
from app.infrastructure.crawling.cost_tracker import BudgetExceeded
from app.infrastructure.crawling.oai import run_oai_interleaved


def _downscale_b64(data_uri: str, max_dim: int = 1024, quality: int = 70) -> str:
    """Re-encode the screenshot as a small JPEG so vision token cost drops
    from ~30k input tokens per call to <2k. Keeps aspect ratio."""
    if not data_uri.startswith("data:"):
        return data_uri
    import base64 as _b64
    _, b64 = data_uri.split(",", 1)
    img = Image.open(BytesIO(_b64.b64decode(b64))).convert("RGB")
    w, h = img.size
    scale = min(max_dim / max(w, h), 1.0)
    if scale < 1.0:
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + _b64.b64encode(buf.getvalue()).decode()



_DATE_PATTERNS = [
    # 29/06/2026, 29-06-2026, 29.06.2026
    (re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})\b"), "dmy"),
    # 2026/06/29, 2026-06-29
    (re.compile(r"\b(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})\b"), "ymd"),
    # Ngày 29 tháng 6 năm 2026  /  29 Tháng 6, 2026
    (re.compile(r"(?:ng[àa]y\s+)?(\d{1,2})\s+th[áa]ng\s+(\d{1,2})[,\s]+(?:n[ăa]m\s+)?(\d{4})", re.IGNORECASE), "dmy"),
]

_TIME_PATTERN = re.compile(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\b")


def parse_printed_date(text: str) -> "datetime.date | None":
    """Extract a Vietnamese-format date from arbitrary text. Returns None if
    nothing parseable (or if the LLM literally returned "null")."""
    if not text or text.strip().lower() in ("null", "none", ""):
        return None
    for pattern, order in _DATE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        try:
            if order == "dmy":
                d, m, y = int(match.group(1)), int(match.group(2)), int(match.group(3))
            else:
                y, m, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
            return datetime(y, m, d).date()
        except ValueError:
            continue
    return None


def parse_printed_time(text: str) -> "datetime.time | None":
    """Extract HH:MM[:SS] from arbitrary text. Returns None if nothing parseable."""
    if not text or text.strip().lower() in ("null", "none", ""):
        return None
    match = _TIME_PATTERN.search(text)
    if not match:
        return None
    try:
        h = int(match.group(1))
        m = int(match.group(2))
        s = int(match.group(3) or 0)
        if 0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60:
            from datetime import time as _time
            return _time(h, m, s)
    except ValueError:
        pass
    return None


def parse_llm_datetime(text: str) -> "datetime | None":
    """Parse combined LLM output ``"HH:MM DD/MM/YYYY"`` or ``"HH:MM:SS DD/MM/YYYY"``.

    Also accepts date-first variants and time-only reversal. Missing time
    defaults to 00:00. Returns naive datetime (VN local). None if unparseable.
    """
    if not text or text.strip().lower() in ("null", "none", ""):
        return None
    from datetime import time as _time
    d = parse_printed_date(text)   # tolerant date scan
    if d is None:
        return None
    t = parse_printed_time(text)   # tolerant time scan
    if t is None:
        t = _time(0, 0, 0)
    return datetime.combine(d, t)


def parse_dom_datetime_iso(iso_str: str) -> "datetime | None":
    """Parse ISO8601 datetime from DOM (e.g. '2026-07-04T09:30:00+07:00').

    Returns naive datetime in VN local time (UTC+7). If input has tz, convert;
    else assume already VN local.

    Rejects epoch-era values (year < 2000) — WordPress themes routinely emit
    '1970-01-01T00:00:00+07:00' as a placeholder when a real publish date is
    missing. Trusting that would misclassify every affected article as far
    outside the window and drop it silently.
    """
    if not iso_str:
        return None
    from datetime import timezone, timedelta
    _vn = timezone(timedelta(hours=7))
    try:
        # Python 3.11+ handles most ISO variants; strip trailing 'Z'
        s = iso_str.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            parsed = dt  # assume VN local
        else:
            parsed = dt.astimezone(_vn).replace(tzinfo=None)
        if parsed.year < 2000:
            return None
        return parsed
    except ValueError:
        return None



@dataclass
class ClassificationResult:
    url: str
    title: str                # may be replaced by the model's extracted title
    topic_match: bool
    date_match: bool          # True iff parsed publish_dt lies inside [window_start, window_end]
    publish_datetime: str     # raw LLM string, exactly as returned (e.g. "21:17 04/07/2026")
    publish_dt_iso: str       # resolved ISO datetime (VN local), or ""
    dt_source: str            # "dom" | "llm" | "llm_date_only_midnight" | "none"
    reason: str
    tokens: int
    raw_response: str
    error: str = ""
    is_article: bool = True   # vision verdict: individual article page vs listing/menu/static

    @property
    def keep(self) -> bool:
        return self.is_article and self.topic_match and self.date_match


def _load_prompt(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


_ALL_NEWS_PROMPT = (
    "You are a Vietnamese news date extractor. You will be shown ONE "
    "screenshot of a web page.\n\n"
    "Extract TWO facts from the screenshot. Do not infer anything not printed.\n\n"
    "1. is_article — Is this an INDIVIDUAL article/post page?\n"
    "  - true: ONE headline with its OWN body text below it (news article, "
    "announcement, recruitment post, blog post).\n"
    "  - false: a LISTING/category page (grid or list of MANY article cards/"
    "teasers), a homepage, a navigation/menu page, or a generic static info/"
    "landing page (about, admissions form, contact, program overview).\n\n"
    "2. publish_datetime — The publication date + time PRINTED on the article page.\n"
    "  - Look near the AUTHOR NAME, BYLINE, or labels: \"Ngày đăng\", "
    "\"Cập nhật\", \"Đăng lúc\", \"Đăng ngày\", \"Xuất bản\", \"Publish\", \"Post\".\n"
    "  - IGNORE dates inside the article TITLE.\n"
    "  - IGNORE dates inside body paragraphs unless labeled as a publish date.\n"
    "  - Output format EXACTLY: \"HH:MM DD/MM/YYYY\" (24-hour, zero-padded).\n"
    "  - If only DATE is visible: output \"00:00 DD/MM/YYYY\".\n"
    "  - If NO publish date visible: output \"null\".\n"
    "  - Do NOT guess. Do NOT compute from \"x hours ago\". Do NOT use the URL.\n\n"
    "Output ONLY a single JSON object (no markdown fences, no extra text):\n\n"
    "{\"is_article\": <true|false>, "
    "\"title\": \"<article title in Vietnamese as printed>\", "
    "\"publish_datetime\": \"<HH:MM DD/MM/YYYY or 00:00 DD/MM/YYYY or null>\", "
    "\"reason\": \"<one short Vietnamese sentence describing where you found the date>\"}"
)


def _extract_json(text: str) -> dict | None:
    if not text:
        return None
    # Strip ```json fences if present
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?", "", stripped, flags=re.IGNORECASE).strip()
        stripped = stripped.rstrip("`").strip()
    match = _JSON_RE.search(stripped)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def _resolve_publish_dt(
    *,
    dom_dt_iso: str,
    llm_datetime: str,
) -> tuple["datetime | None", str]:
    """Return (parsed_dt, source_tag). VN local naive datetime.

    Priority:
      1. DOM datetime (deterministic, best) — source="dom"
      2. LLM combined string parsed w/ time      — source="llm"
      3. LLM string parsed date-only (no time)   — source="llm_date_only_midnight"
      4. None                                    — source="none"
    """
    dom_dt = parse_dom_datetime_iso(dom_dt_iso)
    if dom_dt is not None:
        return dom_dt, "dom"

    llm_dt = parse_llm_datetime(llm_datetime)
    if llm_dt is None:
        return None, "none"

    # Detect date-only case (time == 00:00 AND LLM string didn't contain a colon-time).
    has_explicit_time = bool(_TIME_PATTERN.search(llm_datetime or ""))
    if not has_explicit_time and llm_dt.time().hour == 0 and llm_dt.time().minute == 0:
        return llm_dt, "llm_date_only_midnight"
    return llm_dt, "llm"


def classify_article(
    *,
    shot,                       # ArticleShot
    topic: str | None,
    window_start,               # datetime (VN local, naive) — inclusive
    window_end,                 # datetime (VN local, naive) — inclusive
    prompt_template: str,
    llm: str,
    api_key: str,
    max_tokens: int = 300,
    verbose: bool = False,
    cost_tracker: Any = None,
    cost_source: str = "screening",
    event_logger: Callable[..., None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ClassificationResult:
    """Classify a single ``ArticleShot``. Propagates fatal OpenAI/budget/cancel errors;
    folds per-article failures into ``ClassificationResult(error=...)``."""
    if cancel_event is not None and cancel_event.is_set():
        raise CrawlCancelledError()

    topic_disabled = topic is None or not str(topic).strip()

    if topic_disabled:
        prompt_text = _ALL_NEWS_PROMPT
    else:
        prompt_text = prompt_template.format(topic=topic)

    if not shot.ok or not shot.screenshot_b64:
        if event_logger is not None:
            event_logger(
                "WARN",
                "WEB-004",
                "Article screenshot capture unavailable, skipping vision screening",
                site=cost_source,
                url=shot.url,
                reason=shot.error or "empty_screenshot",
            )
        return ClassificationResult(
            url=shot.url, title=shot.title,
            topic_match=False, date_match=False,
            publish_datetime="", publish_dt_iso="", dt_source="none",
            reason="screenshot unavailable",
            tokens=0, raw_response="",
            error=shot.error or "WEB-004: no screenshot",
        )

    try:
        small_b64 = _downscale_b64(shot.screenshot_b64, max_dim=1024, quality=70)
        response_text, tokens = run_oai_interleaved(
            messages=[prompt_text, small_b64],
            system="You are a precise Vietnamese news classifier. Reply with a single JSON object only.",
            llm=llm,
            api_key=api_key,
            max_tokens=max_tokens,
            temperature=0,
            verbose=verbose,
            cost_tracker=cost_tracker,
            cost_source=cost_source,
            cost_action=f"screen:{shot.url[:60]}",
            event_logger=event_logger,
            cancel_event=cancel_event,
        )
    except (CrawlCancelledError, BudgetExceeded):
        raise
    except OpenAICallError as exc:
        if exc.fatal:
            raise
        if event_logger is not None:
            event_logger(
                "WARN",
                exc.code,
                f"Vision screening skipped due to OpenAI error: {exc}",
                site=cost_source,
                url=shot.url,
            )
        return ClassificationResult(
            url=shot.url, title=shot.title,
            topic_match=False, date_match=False,
            publish_datetime="", publish_dt_iso="", dt_source="none",
            reason="api error",
            tokens=0, raw_response="",
            error=f"{exc.code}: {exc}",
        )
    except Exception as exc:
        if event_logger is not None:
            event_logger(
                "WARN",
                "OAI-005",
                f"Vision screening failed unexpectedly: {exc}",
                site=cost_source,
                url=shot.url,
            )
        return ClassificationResult(
            url=shot.url, title=shot.title,
            topic_match=False, date_match=False,
            publish_datetime="", publish_dt_iso="", dt_source="none",
            reason="api error",
            tokens=0, raw_response="",
            error=str(exc),
        )

    parsed_json = _extract_json(response_text)
    if parsed_json is None:
        if event_logger is not None:
            event_logger(
                "WARN",
                "OUT-001",
                "Vision screening returned invalid JSON, dropping article",
                site=cost_source,
                url=shot.url,
            )
        return ClassificationResult(
            url=shot.url, title=shot.title,
            topic_match=False, date_match=False,
            publish_datetime="", publish_dt_iso="", dt_source="none",
            reason="invalid json",
            tokens=int(tokens or 0), raw_response=response_text,
            error="OUT-001: invalid JSON",
        )

    if not isinstance(parsed_json, dict) or (
        "is_article" not in parsed_json and "publish_datetime" not in parsed_json
    ):
        if event_logger is not None:
            event_logger(
                "WARN",
                "OUT-002",
                "Vision screening JSON missing required schema fields",
                site=cost_source,
                url=shot.url,
            )
        return ClassificationResult(
            url=shot.url, title=shot.title,
            topic_match=False, date_match=False,
            publish_datetime="", publish_dt_iso="", dt_source="none",
            reason="schema mismatch",
            tokens=int(tokens or 0), raw_response=response_text,
            error="OUT-002: schema mismatch",
        )

    data = parsed_json
    llm_datetime_text = str(data.get("publish_datetime") or "")
    dom_iso = getattr(shot, "dom_publish_dt_iso", "") or ""

    parsed_dt, dt_source = _resolve_publish_dt(
        dom_dt_iso=dom_iso,
        llm_datetime=llm_datetime_text,
    )

    date_match_value = False
    if parsed_dt is not None:
        date_match_value = window_start <= parsed_dt <= window_end

    if topic_disabled:
        topic_match_value = True
    else:
        topic_match_value = bool(data.get("topic_match", False))

    # Fail-open: a missing/absent is_article key must not drop real news —
    # the date/topic gates still apply. Only an explicit false rejects.
    is_article_value = bool(data.get("is_article", True))

    return ClassificationResult(
        url=shot.url,
        title=str(data.get("title") or shot.title),
        topic_match=topic_match_value,
        date_match=date_match_value,
        is_article=is_article_value,
        publish_datetime=llm_datetime_text,
        publish_dt_iso=parsed_dt.isoformat(timespec="seconds") if parsed_dt else "",
        dt_source=dt_source,
        reason=str(data.get("reason") or ""),
        tokens=int(tokens or 0),
        raw_response=response_text,
    )


def classify_articles_parallel(
    *,
    shots: list,                # list[ArticleShot]
    topic: str | None,
    window_start,               # datetime (VN local, naive) — inclusive
    window_end,                 # datetime (VN local, naive) — inclusive
    prompt_path: str | Path,
    llm: str,
    api_key: str,
    max_workers: int = 5,
    max_tokens: int = 300,
    verbose: bool = False,
    cost_tracker: Any = None,
    cost_source: str = "screening",
    event_logger: Callable[..., None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[ClassificationResult]:
    """Classify all ``shots`` concurrently. Propagates fatal/cancel errors immediately."""
    prompt_template = _load_prompt(prompt_path)
    results: list[ClassificationResult | None] = [None] * len(shots)

    def _job(idx: int, shot):
        return idx, classify_article(
            shot=shot, topic=topic,
            window_start=window_start, window_end=window_end,
            prompt_template=prompt_template,
            llm=llm, api_key=api_key,
            max_tokens=max_tokens, verbose=verbose,
            cost_tracker=cost_tracker,
            cost_source=cost_source,
            event_logger=event_logger,
            cancel_event=cancel_event,
        )

    if not shots:
        return []

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    futures = [pool.submit(_job, i, s) for i, s in enumerate(shots)]
    pending: set[concurrent.futures.Future] = set(futures)
    try:
        while pending:
            if cancel_event is not None and cancel_event.is_set():
                raise CrawlCancelledError()
            done, pending = concurrent.futures.wait(
                pending,
                timeout=0.25,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                idx, result = fut.result()
                results[idx] = result
    except (CrawlCancelledError, BudgetExceeded, OpenAICallError):
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)

    return [r for r in results if r is not None]
