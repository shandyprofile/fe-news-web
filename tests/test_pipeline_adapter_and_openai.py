from __future__ import annotations

import io
import json
from pathlib import Path
import sys
from unittest.mock import patch
from urllib import error as urllib_error

import pytest

from app.ai.contracts import (
    ClassificationConfigurationError,
    CrawlPipelineError,
    LLMRequestError,
    LLMTimeoutError,
)
from app.config import Settings
from app.infrastructure.ai.legacy_pipeline_adapter import (
    LegacyCrawlPipelineAdapter,
    _parse_summary_text,
    _read_output_directory,
)
from app.infrastructure.ai.openai_client import OpenAIChatClient


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_http_error(code: int, *, headers: dict[str, str] | None = None, body: str = "") -> urllib_error.HTTPError:
    return urllib_error.HTTPError(
        url="https://api.openai.com/v1/chat/completions",
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


def test_openai_client_missing_key_and_success() -> None:
    missing = OpenAIChatClient(api_key=None)
    with pytest.raises(ClassificationConfigurationError):
        missing.classify_json(system_prompt="sys", user_prompt="usr")

    client = OpenAIChatClient(api_key="sk-test-123", max_retries=2, sleep_fn=lambda _: None)
    expected = {"results": [{"id": 1, "category_id": 2, "confidence": 0.95}]}
    fake_resp = _FakeHTTPResponse({"choices": [{"message": {"content": json.dumps(expected)}}]})
    with patch("app.infrastructure.ai.openai_client.urllib_request.urlopen", return_value=fake_resp) as mocked:
        result = client.classify_json(system_prompt="sys", user_prompt="usr")
    assert result == expected
    assert mocked.call_count == 1


def test_openai_client_retries_429_respecting_retry_after() -> None:
    sleeps: list[float] = []
    client = OpenAIChatClient(
        api_key="sk-test-123",
        max_retries=2,
        retry_base_seconds=0.5,
        sleep_fn=sleeps.append,
    )
    expected = {"results": [{"id": 1, "category_id": 1, "confidence": 0.9}]}
    fake_resp = _FakeHTTPResponse({"choices": [{"message": {"content": json.dumps(expected)}}]})
    side_effects = [
        _make_http_error(429, headers={"Retry-After": "2"}),
        fake_resp,
    ]
    with patch("app.infrastructure.ai.openai_client.urllib_request.urlopen", side_effect=side_effects) as mocked:
        result = client.classify_json(system_prompt="sys", user_prompt="usr")
    assert result == expected
    assert mocked.call_count == 2
    assert sleeps == [2.0]


def test_openai_client_does_not_retry_401_and_retries_timeout() -> None:
    sleeps: list[float] = []
    client = OpenAIChatClient(
        api_key="sk-bad",
        max_retries=2,
        retry_base_seconds=0.25,
        sleep_fn=sleeps.append,
    )
    with patch(
        "app.infrastructure.ai.openai_client.urllib_request.urlopen",
        side_effect=_make_http_error(401),
    ) as mocked:
        with pytest.raises(LLMRequestError):
            client.classify_json(system_prompt="sys", user_prompt="usr")
    assert mocked.call_count == 1
    assert sleeps == []

    with patch(
        "app.infrastructure.ai.openai_client.urllib_request.urlopen",
        side_effect=TimeoutError("timed out"),
    ) as mocked_timeout:
        with pytest.raises(LLMTimeoutError):
            client.classify_json(system_prompt="sys", user_prompt="usr")
    assert mocked_timeout.call_count == 3
    assert sleeps == [0.25, 0.5]


def test_summary_parser_supports_legacy_and_header_formats(tmp_path: Path) -> None:
    job_dir = tmp_path / "jobs" / "job1"
    img_dir = job_dir / "tmp" / "outputs" / "images" / "2026-12-03"
    img_dir.mkdir(parents=True)
    (img_dir / "hero.jpg").write_bytes(b"\xff\xd8\xff\xe0hero")
    (img_dir / "second.png").write_bytes(b"\x89PNG\r\n\x1a\nsecond")
    upload_dir = tmp_path / "uploads"

    legacy_text = (
        "Title: FPT Schools giành 6 giải tại cuộc thi AI 2026\n"
        "URL: https://example.edu.vn/ai-2026\n\n"
        "Tại vòng chung kết, Title: không phải metadata ở đây.\n"
        "Summary: nội dung tiếng Việt có dấu được giữ nguyên.\n\n"
        "Images:\n"
        "- tmp/outputs/images/2026-12-03/hero.jpg\n"
        "- tmp/outputs/images/2026-12-03/second.png\n"
    )
    parsed = _parse_summary_text(
        legacy_text,
        job_dir=job_dir,
        upload_dir=upload_dir,
        job_id="job1",
    )
    assert parsed["title"] == "FPT Schools giành 6 giải tại cuộc thi AI 2026"
    assert parsed["url"] == "https://example.edu.vn/ai-2026"
    assert "Title: không phải metadata" in parsed["content"]
    assert "nội dung tiếng Việt có dấu" in parsed["content"]
    assert parsed["images"] == ["/images/job1/hero.jpg", "/images/job1/second.png"]
    assert parsed["thumbnail"] == "/images/job1/hero.jpg"
    assert (upload_dir / "images" / "job1" / "hero.jpg").is_file()

    header_text = (
        "Title: Header Format\n"
        "URL: https://example.com/header\n"
        "Published: 2026-12-03\n"
        "Image: https://cdn.example.com/thumb.jpg\n"
        "Summary: Short summary line\n"
    )
    parsed_header = _parse_summary_text(header_text)
    assert parsed_header["published_at"] == "2026-12-03"
    assert parsed_header["summary"] == "Short summary line"
    assert parsed_header["content"] == "Short summary line"
    assert parsed_header["thumbnail"] == "https://cdn.example.com/thumb.jpg"

    empty_parsed = _parse_summary_text("   \n ")
    assert empty_parsed["content"] == ""
    assert empty_parsed["images"] == []


def test_adapter_python_resolution_config_and_controlled_subprocess(tmp_path: Path) -> None:
    legacy_dir = tmp_path / "legacy_ai"
    (legacy_dir / "config").mkdir(parents=True)
    (legacy_dir / "config" / "pipeline_config.json").write_text(
        json.dumps({"llm": {"provider": "openai", "model": "gpt-4o-mini"}}),
        encoding="utf-8",
    )
    (legacy_dir / "config" / "classification_prompt.txt").write_text("prompt", encoding="utf-8")
    (legacy_dir / "main.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "assert Path('./config/pipeline_config.json').is_file()\n"
        "assert Path('./config/classification_prompt.txt').is_file()\n"
        "assert os.environ.get('OPENAI_API_KEY') == 'sk-controlled-test'\n"
        "print('INITIALIZING SHARED COMPONENTS', flush=True)\n"
        "out_dir = Path('./tmp/outputs/summaries/2026-12-03/120000_articles')\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "img_dir = Path('./tmp/outputs/images/2026-12-03')\n"
        "img_dir.mkdir(parents=True, exist_ok=True)\n"
        "(img_dir / 'pic.jpg').write_bytes(b'jpgdata')\n"
        "(out_dir / '01_test.txt').write_text(\n"
        "    'Title: Controlled Run\\nURL: https://fpt.edu.vn/news/1\\n\\n'\n"
        "    'Full Vietnamese article body.\\n\\nImages:\\n- tmp/outputs/images/2026-12-03/pic.jpg\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
        "print('PIPELINE COMPLETE', flush=True)\n",
        encoding="utf-8",
    )

    adapter = LegacyCrawlPipelineAdapter(
        legacy_ai_dir=legacy_dir,
        jobs_dir=tmp_path / "jobs",
        seen_cache_path=tmp_path / "cache" / "seen_links.db",
        upload_dir=tmp_path / "uploads",
        python_executable=Path(sys.executable),
        openai_api_key="sk-controlled-test",
    )
    assert Path(adapter.resolve_python_executable()).resolve() == Path(sys.executable).resolve()

    events: list[tuple[str, str | None, int | None]] = []
    result = adapter.run_pipeline(
        [{"type": "web", "slug": "fpt", "url": "https://fpt.edu.vn/news", "is_listing": True}],
        job_id="ctrl-job",
        progress_callback=lambda msg, step, pct: events.append((msg, step, pct)),
    )
    assert result["status"] == "success"
    assert result["num_files"] == 1
    article = result["data"]["fpt.edu.vn"][0]
    assert article["title"] == "Controlled Run"
    assert article["content"] == "Full Vietnamese article body."
    assert article["thumbnail"] == "/images/ctrl-job/pic.jpg"
    assert (tmp_path / "uploads" / "images" / "ctrl-job" / "pic.jpg").is_file()
    assert any(pct == 100 for _, _, pct in events)

    no_key_adapter = LegacyCrawlPipelineAdapter(
        legacy_ai_dir=legacy_dir,
        jobs_dir=tmp_path / "jobs",
        seen_cache_path=tmp_path / "cache" / "seen_links.db",
        upload_dir=tmp_path / "uploads",
        openai_api_key="",
    )
    with pytest.raises(CrawlPipelineError) as exc_info:
        no_key_adapter.run_pipeline([{"type": "rss", "url": "https://example.com/rss"}], job_id="no-key")
    assert exc_info.value.code == "OPENAI_KEY_MISSING"


def test_settings_parses_ai_and_retry_env() -> None:
    cfg = Settings.from_environment(
        {
            "APP_ENV": "test",
            "OPENAI_API_KEY": "sk-env-check",
            "LLM_MODEL": "gpt-4o-mini",
            "LLM_MAX_RETRIES": "4",
            "LLM_RETRY_BASE_SECONDS": "0.5",
            "LEGACY_AI_PYTHON": "/opt/legacy-ai/bin/python",
        }
    )
    assert cfg.openai_api_key == "sk-env-check"
    assert cfg.llm_max_retries == 4
    assert cfg.llm_retry_base_seconds == 0.5
    assert cfg.legacy_ai_python == Path("/opt/legacy-ai/bin/python")
