from __future__ import annotations

import io
import json
from pathlib import Path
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
from app.infrastructure.ai.crawl_pipeline import (
    InternalCrawlPipeline,
    _parse_summary_text,
)
from app.infrastructure.ai.openai_client import OpenAIChatClient
from app.infrastructure.crawling.engine import compute_window, extract_json, run_crawl_engine

APP_ROOT = Path(__file__).resolve().parents[1]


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


def test_summary_parser_resolves_cwd_relative_job_image_paths_and_collisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    job_id = "722e8261e4064d6f"
    job_dir = tmp_path / "data" / "jobs" / job_id
    art1 = job_dir / "tmp" / "outputs" / "images" / "fschool_news_10"
    art2 = job_dir / "tmp" / "outputs" / "images" / "fschool_news_11"
    art1.mkdir(parents=True)
    art2.mkdir(parents=True)
    (art1 / "img_01.webp").write_bytes(b"webp-10")
    (art2 / "img_01.webp").write_bytes(b"webp-11")
    upload_dir = tmp_path / "uploads"

    text1 = (
        "Title: Article 10\n"
        "URL: https://example.edu.vn/10\n\n"
        "Body 10.\n\n"
        "Images:\n"
        f"- data/jobs/{job_id}/tmp/outputs/images/fschool_news_10/img_01.webp\n"
    )
    text2 = (
        "Title: Article 11\n"
        "URL: https://example.edu.vn/11\n\n"
        "Body 11.\n\n"
        "Images:\n"
        f"- data/jobs/{job_id}/tmp/outputs/images/fschool_news_11/img_01.webp\n"
    )

    p1 = _parse_summary_text(text1, job_dir=job_dir, upload_dir=upload_dir, job_id=job_id)
    p2 = _parse_summary_text(text2, job_dir=job_dir, upload_dir=upload_dir, job_id=job_id)

    assert p1["thumbnail"] == f"/images/{job_id}/img_01.webp"
    assert p2["thumbnail"] == f"/images/{job_id}/fschool_news_11_img_01.webp"
    assert (upload_dir / "images" / job_id / "img_01.webp").read_bytes() == b"webp-10"
    assert (upload_dir / "images" / job_id / "fschool_news_11_img_01.webp").read_bytes() == b"webp-11"


def test_internal_crawl_pipeline_rss_end_to_end_in_process(tmp_path: Path) -> None:
    events: list[tuple[str, str | None, int | None]] = []

    pipeline = InternalCrawlPipeline(
        config_dir=APP_ROOT / "config",
        jobs_dir=tmp_path / "jobs",
        seen_cache_path=tmp_path / "cache" / "seen_links.db",
        upload_dir=tmp_path / "uploads",
        openai_api_key="sk-internal-test",
        llm_model="gpt-4o-mini",
        engine_fn=run_crawl_engine,
    )

    fake_rss_items = [
        {
            "title": "FPT Edu AI Day",
            "url": "https://fpt.edu.vn/ai-day?utm_source=rss",
            "description": "<p>FPT Education hosted AI Day in Hanoi.</p>",
        }
    ]
    fake_oai_json = json.dumps(
        {
            "Title": "FPT Edu AI Day 2026",
            "Body": "FPT Education hosted AI Day in Hanoi with student showcases.",
        }
    )

    with (
        patch("app.infrastructure.crawling.engine.fetch_rss_feed", return_value=fake_rss_items),
        patch(
            "app.infrastructure.crawling.engine.run_oai_interleaved",
            return_value=(fake_oai_json, 42),
        ),
    ):
        result = pipeline.run_pipeline(
            [{"type": "rss", "url": "https://fpt.edu.vn/rss"}],
            job_id="internal-rss-1",
            progress_callback=lambda msg, step, pct: events.append((msg, step, pct)),
        )

    assert result["status"] == "success"
    assert result["num_files"] == 1
    article = result["data"]["fpt.edu.vn"][0]
    assert article["title"] == "FPT Edu AI Day 2026"
    assert "AI Day in Hanoi" in article["content"]
    assert article["url"] == "https://fpt.edu.vn/ai-day"
    assert any(pct == 100 for _, _, pct in events)

    no_key_pipeline = InternalCrawlPipeline(
        config_dir=APP_ROOT / "config",
        jobs_dir=tmp_path / "jobs",
        seen_cache_path=tmp_path / "cache" / "seen_links.db",
        upload_dir=tmp_path / "uploads",
        openai_api_key="",
    )
    with pytest.raises(CrawlPipelineError) as exc_info:
        no_key_pipeline.run_pipeline([{"type": "rss", "url": "https://example.com/rss"}], job_id="no-key")
    assert exc_info.value.code == "OPENAI_KEY_MISSING"


def test_engine_helpers_and_internal_config_files() -> None:
    start, end, desc = compute_window(12)
    assert start < end
    assert "sliding 12h" in desc
    assert extract_json('```json\n{"Title":"A","Body":"B"}\n```') == '{"Title":"A","Body":"B"}'
    assert (APP_ROOT / "config" / "pipeline_config.json").is_file()
    assert (APP_ROOT / "config" / "classification_prompt.txt").is_file()
    assert (APP_ROOT / "config" / "summarization_prompt.txt").is_file()


def test_settings_and_no_legacy_runtime_references() -> None:
    cfg = Settings.from_environment(
        {
            "APP_ENV": "test",
            "OPENAI_API_KEY": "sk-env-check",
            "LLM_MODEL": "gpt-4o-mini",
            "LLM_MAX_RETRIES": "4",
            "LLM_RETRY_BASE_SECONDS": "0.5",
            "CRAWL_CONFIG_DIR": str(APP_ROOT / "config"),
        }
    )
    assert cfg.openai_api_key == "sk-env-check"
    assert cfg.llm_max_retries == 4
    assert cfg.llm_retry_base_seconds == 0.5
    assert cfg.crawl_config_dir == APP_ROOT / "config"
    assert not hasattr(cfg, "legacy_ai_dir")
    assert not hasattr(cfg, "legacy_ai_python")

    forbidden = ("LEGACY_AI_DIR", "LEGACY_AI_PYTHON", "legacy/computer_use_ootb", "../legacy")
    files_to_scan = list((APP_ROOT / "app").rglob("*.py")) + [
        APP_ROOT / "docker-compose.yml",
        APP_ROOT / ".env.example",
        APP_ROOT / "Dockerfile",
        APP_ROOT / "README.md",
    ]
    for path in files_to_scan:
        content = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in content, f"Unexpected legacy reference {token!r} in {path}"
