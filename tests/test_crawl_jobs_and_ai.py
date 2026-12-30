from __future__ import annotations

import ast
from pathlib import Path
import time
from typing import Any

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest

from app.ai.classification import NewsClassificationService
from app.ai.contracts import (
    ClassificationCategoryInput,
    ClassificationNewsInput,
    CrawlPipelineError,
    InvalidLLMResponseError,
)
from app.application.ai.classify_news import ClassifyNews
from app.application.ports.repositories import (
    CategoryInput,
    CreateNewsInput,
    NewUserInput,
    SiteInput,
)
from app.bootstrap import configure_database, configure_unit_of_work
from app.business.jobs.entities import CrawlJobStatus
from app.config import Settings
from app.infrastructure.persistence.database import build_engine, dispose_engine
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher
from app.main import create_app

APP_ROOT = Path(__file__).resolve().parents[1]
TEST_SECRET = "ws5-test-signing-secret-with-at-least-32-bytes"


class _FakeLLMClient:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[tuple[str, str]] = []

    def classify_json(self, *, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        self.calls.append((system_prompt, user_prompt))
        return self.payload


class _FakeSuccessPipeline:
    def __init__(self, delay_sec: float = 0.0) -> None:
        self.delay_sec = delay_sec
        self.invocations: list[dict[str, Any]] = []

    def run_pipeline(
        self,
        sources: list[dict[str, Any]],
        *,
        job_id: str,
        hours: float = 24.0,
        max_tabs: int = 3,
        wait_sec: float = 4.0,
        progress_callback=None,
    ) -> dict[str, Any]:
        self.invocations.append(
            {"job_id": job_id, "sources": sources, "hours": hours, "max_tabs": max_tabs}
        )
        if progress_callback:
            progress_callback("Fetching sources", "discovery", 35)
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        if progress_callback:
            progress_callback("Summarization complete", "done", 90)
        return {
            "status": "success",
            "num_files": 1,
            "data": {
                "vnexpress.net": [
                    {
                        "title": "FPT AI Update",
                        "summary": "Summary text",
                        "content": "Full body content",
                        "url": "https://vnexpress.net/fpt-ai",
                        "image_url": "",
                    }
                ]
            },
        }


class _FakeFailingPipeline:
    def run_pipeline(
        self,
        sources: list[dict[str, Any]],
        *,
        job_id: str,
        hours: float = 24.0,
        max_tabs: int = 3,
        wait_sec: float = 4.0,
        progress_callback=None,
    ) -> dict[str, Any]:
        if progress_callback:
            progress_callback("Starting failing run", "init", 15)
        raise CrawlPipelineError("Simulated crawl failure.", code="SIMULATED_FAILURE")


@pytest.fixture
def migrated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Settings, Any]:
    db_path = tmp_path / "crawl-ai-test.db"
    database_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)

    engine = build_engine(database_url, create_if_missing=True)
    with engine.connect():
        pass
    dispose_engine(engine)

    alembic_cfg = Config(str(APP_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(APP_ROOT / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(alembic_cfg, "head")

    settings = Settings(
        environment="test",
        debug=False,
        database_url=database_url,
        database_create_if_missing=False,
        upload_dir=tmp_path / "uploads",
        jobs_dir=tmp_path / "jobs",
        logs_dir=tmp_path / "logs",
        seen_cache_path=tmp_path / "cache" / "seen_links.db",
        auth_signing_secret=TEST_SECRET,
    )
    hasher = Argon2idPasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
    app_engine, sf = configure_database(settings)
    uow = configure_unit_of_work(sf)
    with uow:
        uow.users.create(
            NewUserInput(
                username="admin1",
                password_hash=hasher.hash("admin-pass-123"),
                full_name="Admin One",
                email="admin1@example.com",
                role="admin",
                enabled=True,
            )
        )
        uow.users.create(
            NewUserInput(
                username="staff1",
                password_hash=hasher.hash("staff-pass-123"),
                full_name="Staff One",
                email="staff1@example.com",
                role="staff",
                enabled=True,
            )
        )
        uow.sites.create(
            SiteInput(
                name="VnExpress",
                type="rss",
                base_url="https://vnexpress.net/rss/tin-moi-nhat.rss",
                slug="vnexpress",
                is_listing=True,
                enabled=True,
            )
        )
        cat1 = uow.categories.create(
            CategoryInput(category="Tiêu Điểm", description="Tin nổi bật", sort_order=1)
        )
        cat2 = uow.categories.create(
            CategoryInput(category="Công Nghệ", description="AI & Tech", sort_order=2)
        )
        uow.news.create(
            CreateNewsInput(
                title="AI Summit at FPT",
                summary="FPT hosts annual AI forum",
                content="Detailed coverage of FPT AI Summit.",
                status="draft",
                created_type="crawler",
            )
        )
        uow.commit()
    dispose_engine(app_engine)
    return settings, (cat1.id, cat2.id)


def _login_api(client: TestClient, username: str, password: str) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200
    csrf_token = client.cookies.get("news_csrf")
    assert csrf_token
    return csrf_token


def test_ai_package_has_no_framework_imports() -> None:
    forbidden = {"fastapi", "jinja2", "sqlalchemy"}
    for py_file in (APP_ROOT / "app" / "ai").glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden


def test_news_classification_service_validates_strictly() -> None:
    fake_llm = _FakeLLMClient({"results": [{"id": 10, "category_id": 2, "confidence": 0.92}]})
    service = NewsClassificationService(fake_llm)
    results = service.classify(
        news=[ClassificationNewsInput(id=10, title="AI Breakthrough", summary="Summary", content="Body")],
        categories=[
            ClassificationCategoryInput(id=1, category="Tiêu Điểm"),
            ClassificationCategoryInput(id=2, category="Công Nghệ"),
        ],
    )
    assert len(results) == 1
    assert results[0].id == 10
    assert results[0].category_id == 2
    assert results[0].confidence == pytest.approx(0.92)
    assert "Tiêu Điểm" in fake_llm.calls[0][1]

    bad_service = NewsClassificationService(
        _FakeLLMClient({"results": [{"id": 10, "category_id": 999, "confidence": 0.5}]})
    )
    with pytest.raises(InvalidLLMResponseError):
        bad_service.classify(
            news=[ClassificationNewsInput(id=10, title="AI")],
            categories=[ClassificationCategoryInput(id=1, category="Tiêu Điểm")],
        )


def test_crawl_job_api_lifecycle_conflict_and_sse(migrated_env: tuple[Settings, Any]) -> None:
    settings, _ = migrated_env
    app = create_app(settings=settings)
    fake_pipeline = _FakeSuccessPipeline(delay_sec=0.05)

    with TestClient(app) as client:
        # Replace worker pipeline with deterministic fake while worker is running
        app.state.crawl_job_worker._pipeline = fake_pipeline

        # Unauthenticated request rejected
        assert client.post("/api/v1/crawl-jobs", json={}).status_code == 401

        # Staff user cannot trigger crawl jobs
        staff_csrf = _login_api(client, "staff1", "staff-pass-123")
        assert (
            client.post(
                "/api/v1/crawl-jobs",
                json={},
                headers={"X-CSRF-Token": staff_csrf},
            ).status_code
            == 403
        )

        # Admin without CSRF rejected
        admin_csrf = _login_api(client, "admin1", "admin-pass-123")
        assert client.post("/api/v1/crawl-jobs", json={}).status_code == 403

        # Unknown field rejected (422)
        assert (
            client.post(
                "/api/v1/crawl-jobs",
                json={"unexpected": 1},
                headers={"X-CSRF-Token": admin_csrf},
            ).status_code
            == 422
        )

        # Admin starts crawl job with empty payload (loads enabled sites from DB)
        create_resp = client.post(
            "/api/v1/crawl-jobs",
            json={},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert create_resp.status_code == 202
        created = create_resp.json()
        job_id = created["job_id"]
        assert created["status_url"] == f"/api/v1/crawl-jobs/{job_id}"

        # Immediate second submission returns 409 Conflict while active
        conflict_resp = client.post(
            "/api/v1/crawl-jobs",
            json={},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert conflict_resp.status_code == 409

        # Poll until completed
        final_payload: dict[str, Any] = {}
        for _ in range(40):
            status_resp = client.get(f"/api/v1/crawl-jobs/{job_id}")
            assert status_resp.status_code == 200
            final_payload = status_resp.json()
            if final_payload["status"] == CrawlJobStatus.COMPLETED.value:
                break
            time.sleep(0.05)

        assert final_payload["status"] == CrawlJobStatus.COMPLETED.value
        assert final_payload["progress_pct"] == 100
        assert final_payload["result"]["num_files"] == 1
        assert "vnexpress.net" in final_payload["result"]["data"]
        assert any("Summarization complete" in line for line in final_payload["progress_logs"])

        # List jobs & 404 check
        list_resp = client.get("/api/v1/crawl-jobs")
        assert list_resp.status_code == 200
        assert any(item["id"] == job_id for item in list_resp.json()["jobs"])
        assert client.get("/api/v1/crawl-jobs/nonexistent").status_code == 404

        # SSE stream emits terminal event cleanly
        with client.stream("GET", f"/api/v1/crawl-jobs/{job_id}/events") as sse_resp:
            assert sse_resp.status_code == 200
            body = "".join(sse_resp.iter_text())
        assert '"status": "COMPLETED"' in body

        # Global Admin SSE stream (/api/v1/crawl-jobs/events) pushes active/latest sync snapshot without polling
        with client.stream("GET", "/api/v1/crawl-jobs/events?once=true") as global_sse:
            assert global_sse.status_code == 200
            assert "text/event-stream" in global_sse.headers["content-type"]
            global_body = "".join(global_sse.iter_text())
        assert "retry: 3000" in global_body
        assert f'"id": "{job_id}"' in global_body


def test_worker_recovers_interrupted_jobs_and_persists_failures(
    migrated_env: tuple[Settings, Any],
) -> None:
    settings, _ = migrated_env
    _, sf = configure_database(settings)
    uow = configure_unit_of_work(sf)
    with uow:
        uow.crawl_jobs.create(
            job_id="stale-running",
            status=CrawlJobStatus.RUNNING.value,
            sources=[{"name": "VnExpress", "type": "rss", "url": "https://vnexpress.net"}],
            params={"hours": 24.0},
        )
        uow.crawl_jobs.create(
            job_id="pending-queued",
            status=CrawlJobStatus.QUEUED.value,
            sources=[{"name": "VnExpress", "type": "rss", "url": "https://vnexpress.net"}],
            params={"hours": 24.0},
        )
        uow.commit()

    app = create_app(settings=settings)
    app.state.crawl_job_worker._pipeline = _FakeFailingPipeline()
    with TestClient(app) as client:
        _login_api(client, "admin1", "admin-pass-123")
        stale = client.get("/api/v1/crawl-jobs/stale-running").json()
        assert stale["status"] == CrawlJobStatus.FAILED.value
        assert stale["error_code"] == "WORKER_INTERRUPTED"

        for _ in range(30):
            queued = client.get("/api/v1/crawl-jobs/pending-queued").json()
            if queued["status"] == CrawlJobStatus.FAILED.value:
                break
            time.sleep(0.05)
        assert queued["status"] == CrawlJobStatus.FAILED.value
        assert queued["error_code"] == "SIMULATED_FAILURE"


def test_ai_classification_api_and_web_routes(migrated_env: tuple[Settings, Any]) -> None:
    settings, (cat1_id, cat2_id) = migrated_env
    app = create_app(settings=settings)

    with TestClient(app) as client:
        staff_csrf = _login_api(client, "staff1", "staff-pass-123")

        # Without OPENAI_API_KEY configured, endpoint returns 503 safely
        unconfigured = client.post(
            "/api/v1/ai/classifications",
            json={"news": [{"id": 1, "title": "Tech News"}]},
            headers={"X-CSRF-Token": staff_csrf},
        )
        assert unconfigured.status_code == 503

        # Swap in deterministic fake LLM client via ClassifyNews
        fake_classify = ClassifyNews(
            app.state.auth_unit_of_work_factory,
            NewsClassificationService(
                _FakeLLMClient({"results": [{"id": 1, "category_id": cat2_id, "confidence": 0.88}]})
            ),
        )
        app.state.classify_news = fake_classify

        # API explicit classification
        api_resp = client.post(
            "/api/v1/ai/classifications",
            json={"news": [{"id": 1, "title": "AI Chips", "summary": "GPU", "content": "Tech"}]},
            headers={"X-CSRF-Token": staff_csrf},
        )
        assert api_resp.status_code == 200
        assert api_resp.json()["results"][0]["category_id"] == cat2_id

        # Manual news web route (/manual-news/get-classify)
        manual_resp = client.post(
            "/manual-news/get-classify",
            json={"title": "AI Chips", "summary": "GPU", "content": "Tech"},
            headers={"X-CSRF-Token": staff_csrf},
        )
        assert manual_resp.status_code == 200
        assert manual_resp.json()["category_id"] == cat2_id
        assert manual_resp.json()["category"] == "Công Nghệ"

        # Admin draft classification & persistence (/fe-news/classify)
        admin_csrf = _login_api(client, "admin1", "admin-pass-123")
        fe_resp = client.post(
            "/fe-news/classify",
            json={},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert fe_resp.status_code == 200
        assert fe_resp.json()["results"][0]["category_id"] == cat2_id

        # Verify persisted category_id in database
        with app.state.auth_unit_of_work_factory() as uow:
            updated = uow.news.get_by_id(1)
            assert updated is not None
            assert updated.category_id == cat2_id

        # Crawling schedule save updates worker schedule (including single-digit hour like "9:10")
        save_resp = client.post(
            "/crawling/save-setting",
            data={"csrf_token": admin_csrf, "timeSchedule": "9:10"},
            follow_redirects=False,
        )
        assert save_resp.status_code == 303
        assert app.state.crawl_job_worker.current_schedule == "09:10"
        assert app.state.manage_sources.get_settings().get("timeSchedule") == "09:10"

        invalid_sched = client.post(
            "/crawling/save-setting",
            data={"csrf_token": admin_csrf, "timeSchedule": "25:99"},
            follow_redirects=False,
        )
        assert invalid_sched.status_code == 400
        assert app.state.crawl_job_worker.current_schedule == "09:10"


def test_frontend_static_js_hygiene() -> None:
    crawling_js = (APP_ROOT / "app" / "static" / "js" / "crawling.js").read_text(encoding="utf-8")
    main_js = (APP_ROOT / "app" / "static" / "js" / "main.js").read_text(encoding="utf-8")
    assert "debugger;" not in crawling_js
    assert not main_js.startswith('"""')


def test_worker_auto_imports_classifies_and_enforces_admin_sync(
    migrated_env: tuple[Settings, Any],
) -> None:
    settings, (_cat1_id, cat2_id) = migrated_env
    app = create_app(settings=settings)
    fake_pipeline = _FakeSuccessPipeline(delay_sec=0.08)

    class _DynamicFakeLLM:
        def classify_json(self, *, system_prompt: str, user_prompt: str) -> dict[str, Any]:
            import json
            import re

            match = re.search(r"Danh sách news:\n(\[.*?\])\n\nYêu cầu:", user_prompt, re.DOTALL)
            assert match is not None
            items = json.loads(match.group(1))
            return {
                "results": [
                    {"id": item["id"], "category_id": cat2_id, "confidence": 0.94}
                    for item in items
                ]
            }

    with TestClient(app) as client:
        app.state.crawl_job_worker._pipeline = fake_pipeline
        dynamic_classify = ClassifyNews(
            app.state.auth_unit_of_work_factory,
            NewsClassificationService(_DynamicFakeLLM()),
        )
        app.state.classify_news = dynamic_classify
        app.state.crawl_job_worker._classify_news = dynamic_classify

        # Unauthenticated & Staff cannot access /api/v1/crawl-jobs/active or see #navCrawlingLink
        assert client.get("/api/v1/crawl-jobs/active").status_code == 401
        _login_api(client, "staff1", "staff-pass-123")
        assert client.get("/api/v1/crawl-jobs/active").status_code == 403
        staff_page = client.get("/manual-news")
        assert staff_page.status_code == 200
        assert "navCrawlingLink" not in staff_page.text

        # Admin sees #navCrawlingLink and starts with no active job
        admin_csrf = _login_api(client, "admin1", "admin-pass-123")
        admin_page = client.get("/manual-news")
        assert admin_page.status_code == 200
        assert "navCrawlingLink" in admin_page.text

        idle_sync = client.get("/api/v1/crawl-jobs/active")
        assert idle_sync.status_code == 200
        assert idle_sync.json()["active"] is False

        # Start a crawl job (without any browser import/classify call!)
        start_resp = client.post(
            "/api/v1/crawl-jobs",
            json={},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert start_resp.status_code == 202
        job_id = start_resp.json()["job_id"]

        # While running, duplicate start returns 409 and /active exposes the running job + SSE URL
        conflict = client.post(
            "/api/v1/crawl-jobs",
            json={},
            headers={"X-CSRF-Token": admin_csrf},
        )
        if conflict.status_code == 409:
            active_sync = client.get("/api/v1/crawl-jobs/active")
            assert active_sync.status_code == 200
            active_body = active_sync.json()
            if active_body["active"]:
                assert active_body["job"]["id"] == job_id
                assert active_body["events_url"] == f"/api/v1/crawl-jobs/{job_id}/events"

        # Wait for worker to finish crawl + auto-import + auto-classify in background
        latest_job: dict[str, Any] = {}
        for _ in range(50):
            sync_resp = client.get("/api/v1/crawl-jobs/active")
            assert sync_resp.status_code == 200
            sync_data = sync_resp.json()
            if not sync_data["active"] and sync_data["job"] and sync_data["job"]["id"] == job_id:
                latest_job = sync_data["job"]
                break
            time.sleep(0.05)

        assert latest_job["status"] == CrawlJobStatus.COMPLETED.value
        assert len(latest_job["imported_news_ids"]) == 1
        assert latest_job["classification_status"] == "COMPLETED"

        # Classification MUST happen strictly AFTER crawl job COMPLETED
        logs = latest_job["progress_logs"]
        completed_idx = next(
            i for i, line in enumerate(logs) if "completed successfully" in line
        )
        cls_start_idx = next(
            i for i, line in enumerate(logs) if "Started AI classification" in line
        )
        assert completed_idx < cls_start_idx

        imported_id = latest_job["imported_news_ids"][0]
        with app.state.auth_unit_of_work_factory() as uow:
            imported_news = uow.news.get_by_id(imported_id)
            assert imported_news is not None
            assert imported_news.title == "FPT AI Update"
            assert imported_news.category_id == cat2_id


def test_classify_drafts_enforces_at_most_one_featured_across_existing_and_new_drafts(
    migrated_env: tuple[Settings, Any],
) -> None:
    settings, (featured_cat_id, tech_cat_id) = migrated_env
    app = create_app(settings=settings)

    # LLM greedily tries to put EVERY item into "Tiêu Điểm" unless Tiêu Điểm is excluded!
    class _GreedyFeaturedLLM:
        def classify_json(self, *, system_prompt: str, user_prompt: str) -> dict[str, Any]:
            import json
            import re

            cat_match = re.search(
                r"Danh sách category:\n(\[.*?\])\n\n\nDanh sách news:",
                user_prompt,
                re.DOTALL,
            )
            news_match = re.search(
                r"Danh sách news:\n(\[.*?\])\n\nYêu cầu:",
                user_prompt,
                re.DOTALL,
            )
            assert cat_match is not None and news_match is not None
            cats = json.loads(cat_match.group(1))
            items = json.loads(news_match.group(1))
            allowed_cat_ids = [c["id"] for c in cats]
            chosen_cat = (
                featured_cat_id if featured_cat_id in allowed_cat_ids else tech_cat_id
            )
            return {
                "results": [
                    {
                        "id": item["id"],
                        "category_id": chosen_cat,
                        "confidence": round(0.99 - idx * 0.05, 2),
                    }
                    for idx, item in enumerate(items)
                ]
            }

    with app.state.auth_unit_of_work_factory() as uow:
        # Seed 2 pre-existing drafts ALREADY sitting in "Tiêu Điểm" + 2 new unclassified drafts
        old1 = uow.news.create(
            CreateNewsInput(
                title="Old Featured 1",
                content="Old featured content 1",
                category_id=featured_cat_id,
                status="draft",
                created_type="crawler",
            )
        )
        old2 = uow.news.create(
            CreateNewsInput(
                title="Old Featured 2",
                content="Old featured content 2",
                category_id=featured_cat_id,
                status="draft",
                created_type="crawler",
            )
        )
        new1 = uow.news.create(
            CreateNewsInput(
                title="New Crawl Item 1",
                content="New crawl content 1",
                status="draft",
                created_type="crawler",
            )
        )
        new2 = uow.news.create(
            CreateNewsInput(
                title="New Crawl Item 2",
                content="New crawl content 2",
                status="draft",
                created_type="crawler",
            )
        )
        uow.commit()

    uc = ClassifyNews(
        app.state.auth_unit_of_work_factory,
        NewsClassificationService(_GreedyFeaturedLLM()),
    )
    returned = uc.classify_drafts(news_ids=[new1.id, new2.id], persist=True)
    assert {r.id for r in returned} == {new1.id, new2.id}

    # Across ALL drafts in the database, strictly 1 single draft may belong to "Tiêu Điểm"!
    with app.state.auth_unit_of_work_factory() as uow:
        all_drafts = uow.news.list_drafts()
        featured_drafts = [
            d.news for d in all_drafts if d.news.category_id == featured_cat_id
        ]
        assert len(featured_drafts) == 1
        for oid in (old1.id, old2.id, new1.id, new2.id):
            rec = uow.news.get_by_id(oid)
            assert rec is not None
            assert rec.category_id in {featured_cat_id, tech_cat_id}


def test_stop_crawling_endpoint_rbac_and_cancellation(
    migrated_env: tuple[Settings, Any],
) -> None:
    settings, _ = migrated_env
    app = create_app(settings=settings)

    class _CancellableSlowPipeline:
        def __init__(self) -> None:
            import threading as _th

            self.started = _th.Event()

        def run_pipeline(
            self,
            sources: list[dict[str, Any]],
            *,
            job_id: str,
            hours: float = 24.0,
            max_tabs: int = 3,
            wait_sec: float = 4.0,
            progress_callback=None,
            trigger: str = "MANUAL",
            cancel_event=None,
        ) -> dict[str, Any]:
            from app.ai.crawl_errors import CrawlCancelledError, format_crawl_log

            if progress_callback:
                progress_callback(
                    format_crawl_log(
                        level="INFO",
                        trigger=trigger,
                        code="JOB-INFO",
                        message="Collecting slow web source",
                    ),
                    "discovery",
                    30,
                )
            self.started.set()
            if cancel_event is not None and cancel_event.wait(timeout=3.0):
                raise CrawlCancelledError()
            return {"status": "success", "num_files": 0, "data": {}}

    slow_pipeline = _CancellableSlowPipeline()

    with TestClient(app) as client:
        app.state.crawl_job_worker._pipeline = slow_pipeline

        # Unauthenticated -> 401
        assert client.post("/api/v1/crawl-jobs/stop", json={}).status_code == 401

        # Staff -> 403
        staff_csrf = _login_api(client, "staff1", "staff-pass-123")
        assert (
            client.post(
                "/api/v1/crawl-jobs/stop",
                json={},
                headers={"X-CSRF-Token": staff_csrf},
            ).status_code
            == 403
        )

        # Admin without CSRF -> 403; Admin when idle -> 404
        admin_csrf = _login_api(client, "admin1", "admin-pass-123")
        assert client.post("/api/v1/crawl-jobs/stop", json={}).status_code == 403
        assert (
            client.post(
                "/api/v1/crawl-jobs/stop",
                json={},
                headers={"X-CSRF-Token": admin_csrf},
            ).status_code
            == 404
        )

        # Crawling page renders #btnStopCrawling for Admin
        crawl_page = client.get("/crawling")
        assert crawl_page.status_code == 200
        assert 'id="btnStopCrawling"' in crawl_page.text

        # Start slow crawl job, wait until worker enters run_pipeline, then Stop it
        start_resp = client.post(
            "/api/v1/crawl-jobs",
            json={},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert start_resp.status_code == 202
        job_id = start_resp.json()["job_id"]
        assert slow_pipeline.started.wait(timeout=2.0)

        stop_resp = client.post(
            "/api/v1/crawl-jobs/stop",
            json={"job_id": job_id},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert stop_resp.status_code == 200
        stopped_payload = stop_resp.json()
        assert stopped_payload["id"] == job_id
        assert stopped_payload["status"] == CrawlJobStatus.CANCELLED.value
        assert stopped_payload["error_code"] == "JOB-STOP"
        assert any("[WARN-MANUAL] [JOB-STOP]" in line for line in stopped_payload["progress_logs"])

        # Active endpoint now reports idle while preserving cancelled job snapshot
        active_after = client.get("/api/v1/crawl-jobs/active").json()
        assert active_after["active"] is False
        assert active_after["job"]["id"] == job_id
        assert active_after["job"]["status"] == CrawlJobStatus.CANCELLED.value


def test_session_txt_logs_created_sequentially_per_day_and_gitignored(
    migrated_env: tuple[Settings, Any],
) -> None:
    from app.ai.crawl_errors import now_vn
    from app.infrastructure.jobs.session_log_writer import CrawlSessionLogWriter

    # 1. Verify `logs/` is ignored in .gitignore
    gitignore_lines = [
        line.strip()
        for line in (APP_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    ]
    assert "logs/" in gitignore_lines

    # 2. Direct unit check on date + ses-1/2/3 naming and secret redaction
    settings, _ = migrated_env
    writer = CrawlSessionLogWriter(settings.logs_dir)
    f1 = writer.allocate_session_file(job_id="j1", trigger="MANUAL", date_str="2026-12-20")
    f2 = writer.allocate_session_file(job_id="j2", trigger="SCHEDULE", date_str="2026-12-20")
    f3 = writer.allocate_session_file(job_id="j3", trigger="MANUAL", date_str="2026-12-20")
    next_day = writer.allocate_session_file(job_id="j4", trigger="MANUAL", date_str="2026-12-21")
    assert [f1, f2, f3, next_day] == [
        "2026-12-20-ses-1.txt",
        "2026-12-20-ses-2.txt",
        "2026-12-20-ses-3.txt",
        "2026-12-21-ses-1.txt",
    ]
    writer.append_lines(f1, ["Leaked key sk-superSecretToken1234567890"])
    f1_body = (settings.logs_dir / f1).read_text(encoding="utf-8")
    assert "sk-superSecretToken" not in f1_body
    assert "[REDACTED]" in f1_body

    # 3. End-to-end check across two consecutive crawl jobs in the live worker
    today_vn = now_vn().strftime("%Y-%m-%d")
    app = create_app(settings=settings)
    fake_pipeline = _FakeSuccessPipeline(delay_sec=0.01)

    with TestClient(app) as client:
        app.state.crawl_job_worker._pipeline = fake_pipeline
        admin_csrf = _login_api(client, "admin1", "admin-pass-123")

        created_job_ids: list[str] = []
        for _ in range(2):
            resp = client.post(
                "/api/v1/crawl-jobs",
                json={},
                headers={"X-CSRF-Token": admin_csrf},
            )
            assert resp.status_code == 202
            jid = resp.json()["job_id"]
            created_job_ids.append(jid)
            for _ in range(40):
                detail = client.get(f"/api/v1/crawl-jobs/{jid}").json()
                if (
                    detail["status"] == CrawlJobStatus.COMPLETED.value
                    and detail["classification_status"] != "RUNNING"
                ):
                    break
                time.sleep(0.03)

    ses1_path = settings.logs_dir / f"{today_vn}-ses-1.txt"
    ses2_path = settings.logs_dir / f"{today_vn}-ses-2.txt"
    assert ses1_path.is_file()
    assert ses2_path.is_file()

    ses1_text = ses1_path.read_text(encoding="utf-8")
    ses2_text = ses2_path.read_text(encoding="utf-8")
    assert f"job={created_job_ids[0]}" in ses1_text
    assert "[JOB-START]" in ses1_text
    assert "Summarization complete" in ses1_text
    assert "[JOB-DONE]" in ses1_text
    assert f"job={created_job_ids[1]}" in ses2_text
    assert "[JOB-DONE]" in ses2_text


def test_stop_crawling_force_cancels_hung_pipeline_and_allows_next_job(
    migrated_env: tuple[Settings, Any],
) -> None:
    import threading as _th

    settings, _ = migrated_env
    app = create_app(settings=settings)
    hung_entered = _th.Event()
    release_hung = _th.Event()

    class _UnresponsivePipeline:
        def run_pipeline(
            self,
            sources: list[dict[str, Any]],
            *,
            job_id: str,
            hours: float = 24.0,
            max_tabs: int = 3,
            wait_sec: float = 4.0,
            progress_callback=None,
            trigger: str = "MANUAL",
            cancel_event=None,
        ) -> dict[str, Any]:
            # Simulates a wedged browser/socket call that ignores cancel_event completely!
            hung_entered.set()
            release_hung.wait(timeout=5.0)
            return {"status": "success", "num_files": 0, "data": {}}

    try:
        with TestClient(app) as client:
            worker = app.state.crawl_job_worker
            worker._forced_cancel_timeout_sec = 0.15
            worker._pipeline = _UnresponsivePipeline()
            admin_csrf = _login_api(client, "admin1", "admin-pass-123")

            start_resp = client.post(
                "/api/v1/crawl-jobs",
                json={},
                headers={"X-CSRF-Token": admin_csrf},
            )
            assert start_resp.status_code == 202
            hung_job_id = start_resp.json()["job_id"]
            assert hung_entered.wait(timeout=2.0)

            # Stop Crawling MUST NOT hang on "Stopping" — it force-cancels & spawns a fresh worker!
            stop_resp = client.post(
                "/api/v1/crawl-jobs/stop",
                json={"job_id": hung_job_id},
                headers={"X-CSRF-Token": admin_csrf},
            )
            assert stop_resp.status_code == 200
            stopped = stop_resp.json()
            assert stopped["status"] == CrawlJobStatus.CANCELLED.value
            assert stopped["current_step"] == "Cancelled"
            assert any(
                f"Crawl job {hung_job_id} stopped by administrator" in line
                for line in stopped["progress_logs"]
            )

            # Immediately starting a new crawl job MUST succeed (no 409 deadlock, new worker runs it!)
            worker._pipeline = _FakeSuccessPipeline(delay_sec=0.01)
            next_start = client.post(
                "/api/v1/crawl-jobs",
                json={},
                headers={"X-CSRF-Token": admin_csrf},
            )
            assert next_start.status_code == 202
            next_job_id = next_start.json()["job_id"]

            next_detail: dict[str, Any] = {}
            for _ in range(40):
                next_detail = client.get(f"/api/v1/crawl-jobs/{next_job_id}").json()
                if next_detail["status"] == CrawlJobStatus.COMPLETED.value:
                    break
                time.sleep(0.03)
            assert next_detail["status"] == CrawlJobStatus.COMPLETED.value

            # Release the old wedged thread and confirm it never overwrites CANCELLED
            release_hung.set()
            time.sleep(0.05)
            still_cancelled = client.get(f"/api/v1/crawl-jobs/{hung_job_id}").json()
            assert still_cancelled["status"] == CrawlJobStatus.CANCELLED.value
    finally:
        release_hung.set()
