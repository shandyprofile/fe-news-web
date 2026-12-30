"""OpenAI Chat Completions JSON adapter with configurable transient retry handling."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
import re
import socket
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from app.ai.contracts import (
    ClassificationConfigurationError,
    InvalidLLMResponseError,
    LLMRequestError,
    LLMTimeoutError,
)
from app.ai.crawl_errors import redact_secrets

logger = logging.getLogger(__name__)
_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
_RETRY_TEXT_PATTERN = re.compile(r"try again in ([\d.]+)(ms|s)", re.IGNORECASE)
_MAX_RETRY_SLEEP_SECONDS = 30.0


def _extract_safe_error_detail(error_body: str) -> str:
    """Extract and sanitize a concise error message from an OpenAI HTTP error body."""
    if not error_body:
        return ""
    raw_msg = error_body
    try:
        parsed = json.loads(error_body)
        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                raw_msg = str(err_obj["message"])
    except (ValueError, TypeError):
        raw_msg = error_body
    cleaned, _ = redact_secrets(raw_msg.replace("\n", " ").strip())
    return cleaned[:180]


def _parse_retry_delay(
    *,
    retry_after_header: str | None,
    error_body: str,
    attempt: int,
    base_seconds: float,
) -> float:
    """Compute bounded retry delay from Retry-After, OpenAI hint, or exponential backoff."""
    delay: float | None = None
    if retry_after_header:
        try:
            delay = float(retry_after_header.strip())
        except ValueError:
            delay = None

    if delay is None and error_body:
        try:
            parsed = json.loads(error_body)
            msg = str(parsed.get("error", {}).get("message", ""))
        except (ValueError, AttributeError):
            msg = error_body
        match = _RETRY_TEXT_PATTERN.search(msg)
        if match:
            amount = float(match.group(1))
            delay = amount / 1000.0 if match.group(2).lower() == "ms" else amount

    backoff = base_seconds * (2**attempt)
    chosen = max(delay or 0.0, backoff)
    return min(chosen, _MAX_RETRY_SLEEP_SECONDS)


class OpenAIChatClient:
    """Calls OpenAI Chat Completions with JSON-object response format and 429 retries."""

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str = "gpt-4o-mini",
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        retry_base_seconds: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        endpoint: str = "https://api.openai.com/v1/chat/completions",
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._model = model.strip() or "gpt-4o-mini"
        self._timeout_seconds = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._retry_base_seconds = max(0.01, retry_base_seconds)
        self._sleep_fn = sleep_fn
        self._endpoint = endpoint

    def classify_json(self, *, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        if not self._api_key:
            raise ClassificationConfigurationError("OPENAI_API_KEY is not configured.")

        body = json.dumps(
            {
                "model": self._model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")

        raw: str | None = None
        total_attempts = self._max_retries + 1
        for attempt in range(total_attempts):
            req = urllib_request.Request(
                self._endpoint,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._api_key}",
                },
                method="POST",
            )
            try:
                with urllib_request.urlopen(req, timeout=self._timeout_seconds) as resp:
                    raw = resp.read().decode("utf-8")
                break
            except (TimeoutError, socket.timeout) as exc:
                if attempt + 1 >= total_attempts:
                    raise LLMTimeoutError("LLM request timed out.") from exc
                delay = min(self._retry_base_seconds * (2**attempt), _MAX_RETRY_SLEEP_SECONDS)
                logger.warning("OpenAI request timed out (attempt %d/%d); retrying.", attempt + 1, total_attempts)
                self._sleep_fn(delay)
            except urllib_error.HTTPError as exc:
                err_text = ""
                try:
                    err_text = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    err_text = ""
                if exc.code == 429 and (
                    "insufficient_quota" in err_text.lower()
                    or "billing_hard_limit" in err_text.lower()
                ):
                    raise LLMRequestError(
                        "OpenAI billing quota exceeded (insufficient_quota, HTTP 429)."
                    ) from exc
                if exc.code in _TRANSIENT_HTTP_CODES and attempt + 1 < total_attempts:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    delay = _parse_retry_delay(
                        retry_after_header=retry_after,
                        error_body=err_text,
                        attempt=attempt,
                        base_seconds=self._retry_base_seconds,
                    )
                    logger.warning(
                        "OpenAI transient HTTP %d (attempt %d/%d); retrying in %.2fs.",
                        exc.code,
                        attempt + 1,
                        total_attempts,
                        delay,
                    )
                    self._sleep_fn(delay)
                    continue
                safe_detail = _extract_safe_error_detail(err_text)
                if exc.code in {401, 403}:
                    logger.warning("OpenAI authentication failed (HTTP %d): %s", exc.code, safe_detail)
                    raise LLMRequestError(f"LLM authentication failed with HTTP {exc.code}.") from exc
                logger.warning("OpenAI request failed (HTTP %d): %s", exc.code, safe_detail)
                suffix = f": {safe_detail}" if safe_detail else "."
                raise LLMRequestError(f"LLM service returned HTTP {exc.code}{suffix}") from exc
            except urllib_error.URLError as exc:
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    if attempt + 1 >= total_attempts:
                        raise LLMTimeoutError("LLM request timed out.") from exc
                    delay = min(self._retry_base_seconds * (2**attempt), _MAX_RETRY_SLEEP_SECONDS)
                    logger.warning("OpenAI socket timeout (attempt %d/%d); retrying.", attempt + 1, total_attempts)
                    self._sleep_fn(delay)
                    continue
                if attempt + 1 >= total_attempts:
                    raise LLMRequestError("LLM request failed.") from exc
                delay = min(self._retry_base_seconds * (2**attempt), _MAX_RETRY_SLEEP_SECONDS)
                logger.warning("OpenAI network error (attempt %d/%d); retrying.", attempt + 1, total_attempts)
                self._sleep_fn(delay)

        if raw is None:
            raise LLMRequestError("LLM request failed.")

        try:
            outer = json.loads(raw)
            content = outer["choices"][0]["message"]["content"]
            payload = json.loads(content)
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise InvalidLLMResponseError("LLM returned invalid JSON.") from exc

        if not isinstance(payload, dict):
            raise InvalidLLMResponseError("LLM response JSON must be an object.")
        return payload
