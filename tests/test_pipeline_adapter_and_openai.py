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
from app.ai.crawl_errors import (
    OpenAICallError,
    format_crawl_log,
    is_formatted_crawl_log,
    redact_secrets,
)
from app.config import Settings
from app.infrastructure.ai.crawl_pipeline import (
    InternalCrawlPipeline,
    _parse_summary_text,
)
from app.infrastructure.ai.openai_client import OpenAIChatClient
from app.infrastructure.crawling.cost_tracker import CostTracker
from app.infrastructure.crawling.engine import compute_window, extract_json, run_crawl_engine
from app.infrastructure.crawling.oai import run_oai_interleaved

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


def test_standardized_crawl_log_redaction_and_openai_error_taxonomy(tmp_path: Path) -> None:
    # 1. Secret redaction & exact UI log format
    clean, was_red = redact_secrets("Incorrect API key provided: sk-proj-AbCdEf1234567890secret.")
    assert was_red is True
    assert "sk-proj-" not in clean
    assert "[REDACTED]" in clean

    line = format_crawl_log(
        level="WARN",
        trigger="manual",
        code="OAI-003",
        message="OpenAI rate limited (HTTP 429), retrying in 3.0s",
        model="gpt-4o-mini",
        attempt="1/5",
    )
    assert is_formatted_crawl_log(line)
    assert "[WARN-MANUAL] [OAI-003]" in line
    assert "model=gpt-4o-mini attempt=1/5" in line

    # 2. SEC-004 unsafe image path blocking
    sec_drops: list[str] = []
    unsafe_parsed = _parse_summary_text(
        "Title: Security Test\nURL: https://example.edu.vn/sec\n\nBody.\n\nImages:\n- file:///etc/passwd\n- ../../../etc/hosts\n",
        job_dir=tmp_path / "jobs" / "j1",
        upload_dir=tmp_path / "uploads",
        job_id="j1",
        on_security_drop=sec_drops.append,
    )
    assert unsafe_parsed["images"] == []
    assert len(sec_drops) == 2

    # 3. OAI-002 insufficient_quota fails immediately without retries & redacts leaked key
    class _MockResp:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload
            self.headers: dict[str, str] = {}
            self.text = json.dumps(payload)

        def json(self) -> dict:
            return self._payload

    quota_resp = _MockResp(
        429,
        {
            "error": {
                "message": "You exceeded your current quota for key sk-secretKeyValue123456",
                "type": "insufficient_quota",
                "code": "insufficient_quota",
            }
        },
    )
    logged_events: list[tuple[str, str, str]] = []
    with patch("app.infrastructure.crawling.oai.requests.post", return_value=quota_resp) as mock_post:
        with pytest.raises(OpenAICallError) as exc_info:
            run_oai_interleaved(
                messages="Summarize",
                system="sys",
                llm="gpt-4o-mini",
                api_key="sk-test",
                event_logger=lambda lvl, code, msg, **_ctx: logged_events.append((lvl, code, msg)),
            )
    assert mock_post.call_count == 1
    assert exc_info.value.code == "OAI-002"
    assert exc_info.value.fatal is True
    assert "sk-secretKeyValue" not in str(exc_info.value)
    assert any(code == "SEC-003" for _, code, _ in logged_events)

    # 4. SEC-001 CostTracker hard budget cap aborts with fatal SEC-001
    ok_resp = _MockResp(
        200,
        {
            "choices": [{"finish_reason": "stop", "message": {"content": '{"Title":"T","Body":"B"}'}}],
            "usage": {"prompt_tokens": 50_000, "completion_tokens": 50_000, "total_tokens": 100_000},
        },
    )
    tiny_tracker = CostTracker(
        log_path=tmp_path / "cost_log.json",
        max_cost_usd=0.001,
        model="gpt-4o-mini",
    )
    with patch("app.infrastructure.crawling.oai.requests.post", return_value=ok_resp):
        with pytest.raises(OpenAICallError) as budget_exc:
            run_oai_interleaved(
                messages="Summarize",
                system="sys",
                llm="gpt-4o-mini",
                api_key="sk-test",
                cost_tracker=tiny_tracker,
            )
    assert budget_exc.value.code == "SEC-001"
    assert budget_exc.value.fatal is True

    # 5. OUT-001 invalid JSON from OpenAI skips article instead of saving "Summary unavailable"
    events: list[str] = []
    pipeline = InternalCrawlPipeline(
        config_dir=APP_ROOT / "config",
        jobs_dir=tmp_path / "jobs",
        seen_cache_path=tmp_path / "cache" / "seen.db",
        upload_dir=tmp_path / "uploads",
        openai_api_key="sk-test",
        llm_model="gpt-4o-mini",
        engine_fn=run_crawl_engine,
    )
    fake_rss = [
        {"title": "Bad Article", "url": "https://fpt.edu.vn/bad", "description": "<p>Bad</p>"},
        {"title": "Good Article", "url": "https://fpt.edu.vn/good", "description": "<p>Good</p>"},
    ]
    with (
        patch("app.infrastructure.crawling.engine.fetch_rss_feed", return_value=fake_rss),
        patch(
            "app.infrastructure.crawling.engine.run_oai_interleaved",
            side_effect=[
                ("NOT VALID JSON AT ALL", 15),
                ('{"Title": "Valid FPT News", "Body": "Clean summarized body."}', 30),
            ],
        ),
    ):
        res = pipeline.run_pipeline(
            [{"type": "rss", "url": "https://fpt.edu.vn/rss"}],
            job_id="skip-bad-json",
            progress_callback=lambda msg, _step, _pct: events.append(msg),
        )

    assert res["num_files"] == 1
    saved_items = res["data"]["fpt.edu.vn"]
    assert len(saved_items) == 1
    assert saved_items[0]["title"] == "Valid FPT News"
    assert "Summary unavailable" not in saved_items[0]["content"]
    assert any("[WARN-MANUAL] [OUT-001]" in line for line in events)


def test_listing_harvester_init_failure_does_not_deadlock(tmp_path: Path) -> None:
    from app.infrastructure.crawling.listing_harvester import ListingHarvester

    async def _boom(self) -> None:
        raise RuntimeError("Chromium executable missing in container")

    with patch.object(ListingHarvester, "_init_browser", _boom):
        with pytest.raises(RuntimeError, match="Headless Chromium initialization failed"):
            ListingHarvester(
                screenshot_dir=str(tmp_path / "shots"),
                image_dir=str(tmp_path / "imgs"),
            )


def test_listing_harvester_repairs_unmapped_uid_home_and_falls_back_from_patchright(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import os
    from unittest.mock import AsyncMock, MagicMock
    from app.infrastructure.crawling.listing_harvester import ListingHarvester

    # Simulate unmapped Docker UID (empty HOME)
    monkeypatch.setenv("HOME", "")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    ListingHarvester._ensure_writable_runtime_home()
    repaired_home = Path(os.environ["HOME"])
    assert repaired_home.is_dir()
    assert os.access(str(repaired_home), os.W_OK)

    # Simulate patchright driver failing at `.start()` ("Connection closed while reading from the driver")
    # and verify seamless fallback to standard playwright Chromium
    broken_patch_mgr = MagicMock()
    broken_patch_mgr.start = AsyncMock(
        side_effect=RuntimeError("Connection closed while reading from the driver")
    )

    fake_context = MagicMock()
    fake_browser = MagicMock()
    fake_browser.new_context = AsyncMock(return_value=fake_context)
    fake_pw = MagicMock()
    fake_pw.chromium.launch = AsyncMock(return_value=fake_browser)
    ok_pw_mgr = MagicMock()
    ok_pw_mgr.start = AsyncMock(return_value=fake_pw)

    dummy = MagicMock(spec=ListingHarvester)
    dummy.headless = True
    dummy.viewport_width = 1280
    dummy.viewport_height = 800
    dummy._ensure_writable_runtime_home = ListingHarvester._ensure_writable_runtime_home

    with (
        patch("patchright.async_api.async_playwright", return_value=broken_patch_mgr),
        patch("playwright.async_api.async_playwright", return_value=ok_pw_mgr),
    ):
        asyncio.run(ListingHarvester._init_browser(dummy))

    assert dummy._playwright is fake_pw
    assert dummy._browser is fake_browser
    assert dummy._context is fake_context
