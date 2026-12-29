"""OpenAI API wrapper for vision-language models with standardized error codes & cost tracking."""

from __future__ import annotations

from collections.abc import Callable
import os
import re
import threading
import time
from typing import Any

import requests

from app.ai.crawl_errors import CrawlCancelledError, OpenAICallError, redact_secrets
from app.infrastructure.crawling.cost_tracker import BudgetExceeded
from app.infrastructure.crawling.llm_utils import encode_image, is_image_path

_TRANSIENT_SERVER_STATUSES = frozenset({500, 502, 503, 504})


def _interruptible_sleep(seconds: float, cancel_event: threading.Event | None) -> None:
    if cancel_event is not None:
        if cancel_event.wait(timeout=max(0.0, seconds)):
            raise CrawlCancelledError()
    else:
        time.sleep(max(0.0, seconds))


def _extract_openai_error(response: requests.Response) -> tuple[str, str, bool]:
    """Return ``(safe_message, error_code_or_type, was_redacted)`` without leaking secrets."""
    raw_msg = ""
    err_code = ""
    try:
        payload = response.json()
        err_obj = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err_obj, dict):
            raw_msg = str(err_obj.get("message") or "")
            err_code = f"{err_obj.get('code') or ''} {err_obj.get('type') or ''}".strip().lower()
    except Exception:
        raw_msg = (response.text or "")[:240]

    if not raw_msg:
        raw_msg = f"HTTP {response.status_code}"
    clean_msg, was_redacted = redact_secrets(raw_msg)
    return clean_msg[:220], err_code, was_redacted


def run_oai_interleaved(
    messages: list | str,
    system: str,
    llm: str,
    api_key: str,
    max_tokens: int = 256,
    temperature: float = 0,
    enable_caching: bool = True,
    verbose: bool = False,
    image_detail: str = "high",
    *,
    timeout: float = 45.0,
    cost_tracker: Any = None,
    cost_source: str = "crawl",
    cost_action: str = "",
    event_logger: Callable[..., None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, int]:
    """Execute an OpenAI Chat Completions call with structured error taxonomy and budget guard."""
    if cancel_event is not None and cancel_event.is_set():
        raise CrawlCancelledError()

    resolved_key = (api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
    if not resolved_key:
        raise OpenAICallError(
            "OPENAI_API_KEY is not configured.",
            code="OAI-001",
            fatal=True,
        )

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {resolved_key}",
    }

    final_messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    if isinstance(messages, list):
        for item in messages:
            contents: list[dict[str, Any]] = []
            if isinstance(item, dict):
                raw_content = item.get("content", [])
                role = item.get("role", "user")
                if isinstance(raw_content, str):
                    raw_content = [raw_content]
                for cnt in raw_content:
                    if isinstance(cnt, str):
                        if cnt.startswith("data:image"):
                            content = {"type": "image_url", "image_url": {"url": cnt, "detail": image_detail}}
                        elif is_image_path(cnt):
                            b64 = encode_image(cnt)
                            content = {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": image_detail},
                            }
                        else:
                            content = {"type": "text", "text": cnt}
                    else:
                        content = {"type": "text", "text": str(cnt)}
                    contents.append(content)
                final_messages.append({"role": role, "content": contents})
            elif isinstance(item, str):
                if item.startswith("data:image"):
                    contents.append({"type": "image_url", "image_url": {"url": item, "detail": image_detail}})
                elif is_image_path(item):
                    b64 = encode_image(item)
                    contents.append(
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": image_detail}}
                    )
                else:
                    contents.append({"type": "text", "text": item})
                final_messages.append({"role": "user", "content": contents})
            else:
                contents.append({"type": "text", "text": str(item)})
                final_messages.append({"role": "user", "content": contents})
    elif isinstance(messages, str):
        final_messages.append({"role": "user", "content": messages})

    payload = {
        "model": llm,
        "messages": final_messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    _ = enable_caching  # Automatic prefix caching on OpenAI GPT-4o family.

    max_attempts = 5
    response: requests.Response | None = None
    for attempt in range(max_attempts):
        if cancel_event is not None and cancel_event.is_set():
            raise CrawlCancelledError()

        try:
            response = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=timeout,
            )
        except requests.Timeout as exc:
            if attempt + 1 < 3:
                wait_s = 1.5 * (2**attempt)
                if event_logger is not None:
                    event_logger(
                        "WARN",
                        "OAI-004",
                        f"OpenAI request timed out, retrying in {wait_s:.1f}s",
                        model=llm,
                        attempt=f"{attempt + 1}/3",
                    )
                _interruptible_sleep(wait_s, cancel_event)
                continue
            raise OpenAICallError(
                f"OpenAI request timed out after {timeout:.0f}s.",
                code="OAI-004",
                fatal=False,
            ) from exc
        except requests.RequestException as exc:
            clean_err, was_red = redact_secrets(str(exc))
            if was_red and event_logger is not None:
                event_logger("WARN", "SEC-003", "Redacted sensitive token from network error log")
            if attempt + 1 < 3:
                wait_s = 1.5 * (2**attempt)
                if event_logger is not None:
                    event_logger(
                        "WARN",
                        "OAI-005",
                        f"OpenAI connection error, retrying in {wait_s:.1f}s",
                        model=llm,
                        attempt=f"{attempt + 1}/3",
                    )
                _interruptible_sleep(wait_s, cancel_event)
                continue
            raise OpenAICallError(
                f"OpenAI network connection failed: {clean_err[:160]}",
                code="OAI-005",
                fatal=False,
            ) from exc

        status = response.status_code
        if 200 <= status < 300:
            break

        err_msg, err_code, was_redacted = _extract_openai_error(response)
        if was_redacted and event_logger is not None:
            event_logger("WARN", "SEC-003", "Redacted sensitive credential in OpenAI error payload")

        if status in {401, 403}:
            raise OpenAICallError(
                f"OpenAI authentication rejected (HTTP {status}): {err_msg}",
                code="OAI-001",
                fatal=True,
                http_status=status,
            )

        if status == 429:
            lowered_combined = f"{err_code} {err_msg.lower()}"
            if "insufficient_quota" in lowered_combined or "billing_hard_limit" in lowered_combined:
                raise OpenAICallError(
                    f"OpenAI billing quota exceeded (insufficient_quota): {err_msg}",
                    code="OAI-002",
                    fatal=True,
                    http_status=429,
                )
            if attempt + 1 >= max_attempts:
                raise OpenAICallError(
                    f"OpenAI rate limit persisted after {max_attempts} attempts (HTTP 429): {err_msg}",
                    code="OAI-003",
                    fatal=False,
                    http_status=429,
                )
            retry_after = response.headers.get("Retry-After")
            wait_s: float | None = None
            if retry_after:
                try:
                    wait_s = float(retry_after)
                except ValueError:
                    wait_s = None
            if wait_s is None:
                match = re.search(r"try again in ([\d.]+)(ms|s)", err_msg, re.IGNORECASE)
                if match:
                    amount = float(match.group(1))
                    wait_s = amount / 1000.0 if match.group(2).lower() == "ms" else amount
            wait_s = min(max(wait_s or 0.0, 1.5 * (2**attempt)), 30.0)
            if event_logger is not None:
                event_logger(
                    "WARN",
                    "OAI-003",
                    f"OpenAI rate limited (HTTP 429), retrying in {wait_s:.1f}s",
                    model=llm,
                    attempt=f"{attempt + 1}/{max_attempts}",
                )
            _interruptible_sleep(wait_s, cancel_event)
            continue

        if status in _TRANSIENT_SERVER_STATUSES:
            if attempt + 1 < 3:
                wait_s = 1.5 * (2**attempt)
                if event_logger is not None:
                    event_logger(
                        "WARN",
                        "OAI-005",
                        f"OpenAI upstream HTTP {status}, retrying in {wait_s:.1f}s",
                        model=llm,
                        attempt=f"{attempt + 1}/3",
                    )
                _interruptible_sleep(wait_s, cancel_event)
                continue
            raise OpenAICallError(
                f"OpenAI upstream server error (HTTP {status}): {err_msg}",
                code="OAI-005",
                fatal=False,
                http_status=status,
            )

        is_fatal_model = "model_not_found" in err_code or "invalid_api_key" in err_code
        raise OpenAICallError(
            f"OpenAI rejected request (HTTP {status}): {err_msg}",
            code="OAI-006",
            fatal=is_fatal_model,
            http_status=status,
        )

    if response is None:
        raise OpenAICallError("OpenAI request produced no response.", code="OAI-005", fatal=False)

    try:
        response_json = response.json()
    except ValueError as exc:
        raise OpenAICallError(
            "OpenAI returned a non-JSON HTTP payload.",
            code="OUT-001",
            fatal=False,
        ) from exc

    choices = response_json.get("choices") if isinstance(response_json, dict) else None
    if not isinstance(choices, list) or not choices:
        raise OpenAICallError(
            "OpenAI response missing 'choices' list.",
            code="OUT-002",
            fatal=False,
        )

    first_choice = choices[0] if isinstance(choices[0], dict) else {}
    finish_reason = str(first_choice.get("finish_reason") or "")
    msg_obj = first_choice.get("message") if isinstance(first_choice.get("message"), dict) else {}

    if finish_reason == "content_filter" or msg_obj.get("refusal"):
        refusal_note, _ = redact_secrets(str(msg_obj.get("refusal") or "content_filter"))
        raise OpenAICallError(
            f"AI output blocked by safety filter or refusal ({refusal_note[:120]}).",
            code="OUT-004",
            fatal=False,
        )

    if finish_reason == "length" and event_logger is not None:
        event_logger(
            "WARN",
            "OUT-001",
            "OpenAI output truncated at max_tokens limit",
            model=llm,
            max_tokens=max_tokens,
        )

    text = msg_obj.get("content")
    if not isinstance(text, str):
        raise OpenAICallError(
            "OpenAI response message content is missing or non-text.",
            code="OUT-002",
            fatal=False,
        )

    usage = response_json.get("usage") if isinstance(response_json.get("usage"), dict) else {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    details = usage.get("prompt_tokens_details")
    cached_tokens = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0

    if cost_tracker is not None and (prompt_tokens or completion_tokens):
        try:
            entry = cost_tracker.record(
                prompt_tokens,
                cached_tokens,
                completion_tokens,
                source=cost_source,
                action=cost_action,
            )
            if isinstance(entry, dict) and entry.get("near_limit") and event_logger is not None:
                event_logger(
                    "WARN",
                    "SEC-002",
                    "OpenAI cumulative cost reached >= 80% of MAX_COST_USD budget",
                    spent=f"${entry.get('running_total_usd', 0):.4f}",
                    cap=f"${getattr(cost_tracker, 'max_cost_usd', 0):.2f}",
                )
        except BudgetExceeded as exc:
            raise OpenAICallError(
                str(exc),
                code="SEC-001",
                fatal=True,
            ) from exc

    return text, total_tokens
