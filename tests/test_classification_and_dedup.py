from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest

from app.ai.classification import NewsClassificationService
from app.ai.contracts import LLMRequestError
from app.application.ai.classify_news import ClassifyNews
from app.application.ports.repositories import (
    CategoryInput,
    CreateNewsInput,
    NewUserInput,
    SiteInput,
)
from app.bootstrap import configure_database, configure_unit_of_work
from app.business.jobs.entities import ClassificationStatus, CrawlJobStatus
from app.business.news.url_normalization import normalize_source_url
from app.config import Settings
from app.infrastructure.ai.legacy_pipeline_adapter import _read_output_directory
from app.infrastructure.persistence.database import build_engine, dispose_engine
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher
from app.main import create_app

APP_ROOT = Path(__file__).resolve().parents[1]
TEST_SECRET = "ws6-test-signing-secret-with-at-least-32-bytes"


class _CountingLLMClient:
    def __init__(self, category_id: int, *, fail: bool = False) -> None:
        self.category_id = category_id
        self.fail = fail
        self.calls: list[str] = []

    def classify_json(self, *, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        self.calls.append(user_prompt)
        if self.fail:
            raise LLMRequestError("Simulated OpenAI error.")
        # Extract news IDs from the serialized prompt JSON list
        import json
        import re

        match = re.search(r"Danh sách news:\n(\[.*?\])\n\nYêu cầu:", user_prompt, re.DOTALL)
        assert match is not None
        items = json.loads(match.group(1))
        return {
            "results": [
                {"id": item["id"], "category_id": self.category_id, "confidence": 0.91}
                for item in items
            ]
        }


@pytest.fixture
def env_with_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Settings, int, int]:
    db_path = tmp_path / "cls-dedup.db"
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
        cat = uow.categories.create(
            CategoryInput(category="Công Nghệ", description="AI & Tech", sort_order=1)
        )
        unrelated = uow.news.create(
            CreateNewsInput(
                title="Pre-existing Unrelated Draft",
                summary="Unrelated summary",
                content="Should not be classified by a new crawl job.",
                source_url="https://example.org/pre-existing",
                status="draft",
                created_type="manual",
            )
        )
        uow.commit()
    dispose_engine(app_engine)
    return settings, cat.id, unrelated.id


def _login_admin(client: TestClient) -> str:
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": "admin1", "password": "admin-pass-123"},
    )
    assert resp.status_code == 200
    csrf = client.cookies.get("news_csrf")
    assert csrf
    return csrf


def test_normalize_source_url_rules() -> None:
    assert (
        normalize_source_url("HTTPS://Example.COM:443/news/post-1/?utm_source=fb&fbclid=123#top")
        == "https://example.com/news/post-1"
    )
    assert (
        normalize_source_url("http://example.com:80/news/post-1/")
        == "http://example.com/news/post-1"
    )
    # Meaningful query parameters must stay distinct
    assert (
        normalize_source_url("https://example.com/article?id=101&utm_medium=email")
        == "https://example.com/article?id=101"
    )
    assert (
        normalize_source_url("https://example.com/article?id=102")
        == "https://example.com/article?id=102"
    )
    assert normalize_source_url(None) is None
    assert normalize_source_url("   ") is None


def test_read_output_directory_deduplicates_normalized_urls(tmp_path: Path) -> None:
    root = tmp_path / "summaries" / "2026-12-03"
    f1 = root / "100000_articles"
    f2 = root / "100100_articles"
    f1.mkdir(parents=True)
    f2.mkdir(parents=True)

    (f1 / "01.txt").write_text(
        "Title: Article A\nURL: https://fpt.edu.vn/tin-tuc/ai/?utm_source=seed1#frag\n\nBody A\n\nImages:\n- (none)\n",
        encoding="utf-8",
    )
    (f2 / "01.txt").write_text(
        "Title: Article A Duplicate\nURL: https://fpt.edu.vn/tin-tuc/ai\n\nBody A copy\n\nImages:\n- (none)\n",
        encoding="utf-8",
    )

    grouped = _read_output_directory(root)
    assert len(grouped["fpt.edu.vn"]) == 1
    assert grouped["fpt.edu.vn"][0]["title"] == "Article A"


def test_import_deduplicates_source_url_and_triggers_job_scoped_classification(
    env_with_data: tuple[Settings, int, int],
) -> None:
    settings, cat_id, unrelated_id = env_with_data
    app = create_app(settings=settings)

    with TestClient(app) as client:
        csrf = _login_admin(client)
        llm = _CountingLLMClient(cat_id)
        app.state.classify_news = ClassifyNews(
            app.state.auth_unit_of_work_factory,
            NewsClassificationService(llm),
        )

        # Create a completed crawl job record
        with app.state.auth_unit_of_work_factory() as uow:
            uow.crawl_jobs.create(
                job_id="job-cls-1",
                status=CrawlJobStatus.COMPLETED.value,
                sources=[{"type": "rss", "url": "https://vnexpress.net/rss"}],
                params={"hours": 24.0},
            )
            uow.commit()

        # Import batch with:
        # 1) valid new article
        # 2) duplicate within same batch differing only by utm_source/trailing slash/fragment
        # 3) duplicate against pre-existing DB record
        # 4) article without source_url (must not be silently discarded)
        import_resp = client.post(
            "/api/v1/news/crawler-import",
            headers={"X-CSRF-Token": csrf},
            json={
                "crawl_job_id": "job-cls-1",
                "items": [
                    {
                        "title": "FPT Launches AI Lab",
                        "content": "FPT opened a new AI lab in Hanoi.",
                        "source_url": "https://fpt.edu.vn/ai-lab/?utm_source=rss#main",
                    },
                    {
                        "title": "Totally Different Headline",
                        "content": "Completely different text below threshold.",
                        "source_url": "https://fpt.edu.vn/ai-lab",
                    },
                    {
                        "title": "Copy of Pre-existing",
                        "content": "Different wording but same source_url.",
                        "source_url": "https://example.org/pre-existing/?fbclid=xyz",
                    },
                    {
                        "title": "No Source URL Article",
                        "content": "Valid article without a source_url.",
                        "source_url": None,
                    },
                ],
            },
        )
        assert import_resp.status_code == 200
        import_data = import_resp.json()
        assert import_data["total"] == 2
        assert import_data["skipped_duplicates"] == 2
        created_ids = import_data["created_ids"]
        assert len(created_ids) == 2

        # Re-importing the exact same batch is idempotent (0 created)
        retry_import = client.post(
            "/api/v1/news/crawler-import",
            headers={"X-CSRF-Token": csrf},
            json={
                "crawl_job_id": "job-cls-1",
                "items": [
                    {
                        "title": "FPT Launches AI Lab",
                        "content": "FPT opened a new AI lab in Hanoi.",
                        "source_url": "https://fpt.edu.vn/ai-lab",
                    }
                ],
            },
        )
        assert retry_import.status_code == 200
        assert retry_import.json()["total"] == 0
        assert retry_import.json()["skipped_duplicates"] == 1

        # Trigger POST /fe-news/classify for this crawl job
        cls_resp = client.post(
            "/fe-news/classify",
            headers={"X-CSRF-Token": csrf},
            json={"news_ids": created_ids, "crawl_job_id": "job-cls-1"},
        )
        assert cls_resp.status_code == 200
        assert cls_resp.json()["classification_status"] == "COMPLETED"
        assert len(cls_resp.json()["results"]) == 2
        assert len(llm.calls) == 1

        # Unrelated pre-existing draft must remain unclassified (category_id is None)
        with app.state.auth_unit_of_work_factory() as uow:
            unrelated = uow.news.get_by_id(unrelated_id)
            assert unrelated is not None
            assert unrelated.category_id is None
            for cid in created_ids:
                imported = uow.news.get_by_id(cid)
                assert imported is not None
                assert imported.category_id == cat_id

        # Retrying classification for the same completed job must not re-invoke LLM
        dup_cls = client.post(
            "/fe-news/classify",
            headers={"X-CSRF-Token": csrf},
            json={"news_ids": created_ids, "crawl_job_id": "job-cls-1"},
        )
        assert dup_cls.status_code == 200
        assert dup_cls.json()["status"] == "skipped"
        assert len(llm.calls) == 1

        # Job detail exposes classification status, timestamps, imported IDs, and results
        job_detail = client.get("/api/v1/crawl-jobs/job-cls-1").json()
        assert job_detail["status"] == CrawlJobStatus.COMPLETED.value
        assert job_detail["classification_status"] == ClassificationStatus.COMPLETED.value
        assert job_detail["classification_started_at"] is not None
        assert job_detail["classification_finished_at"] is not None
        assert len(job_detail["classification_result"]) == 2


def test_classification_failure_preserves_completed_crawl_and_recovers_on_restart(
    env_with_data: tuple[Settings, int, int],
) -> None:
    settings, cat_id, _ = env_with_data
    app = create_app(settings=settings)

    with TestClient(app) as client:
        csrf = _login_admin(client)
        app.state.classify_news = ClassifyNews(
            app.state.auth_unit_of_work_factory,
            NewsClassificationService(_CountingLLMClient(cat_id, fail=True)),
        )

        with app.state.auth_unit_of_work_factory() as uow:
            uow.crawl_jobs.create(
                job_id="job-cls-fail",
                status=CrawlJobStatus.COMPLETED.value,
                sources=[{"type": "rss", "url": "https://vnexpress.net/rss"}],
                params={"hours": 24.0},
            )
            uow.crawl_jobs.create(
                job_id="job-cls-stale",
                status=CrawlJobStatus.COMPLETED.value,
                sources=[{"type": "rss", "url": "https://vnexpress.net/rss"}],
                params={"hours": 24.0},
            )
            uow.crawl_jobs.try_start_classification("job-cls-stale")
            uow.commit()

        import_resp = client.post(
            "/api/v1/news/crawler-import",
            headers={"X-CSRF-Token": csrf},
            json={
                "crawl_job_id": "job-cls-fail",
                "items": [
                    {
                        "title": "FPT News Item",
                        "content": "Some crawled article content.",
                        "source_url": "https://fpt.edu.vn/news-item",
                    }
                ],
            },
        )
        created_ids = import_resp.json()["created_ids"]
        cls_resp = client.post(
            "/fe-news/classify",
            headers={"X-CSRF-Token": csrf},
            json={"news_ids": created_ids, "crawl_job_id": "job-cls-fail"},
        )
        assert cls_resp.status_code == 502

        detail = client.get("/api/v1/crawl-jobs/job-cls-fail").json()
        assert detail["status"] == CrawlJobStatus.COMPLETED.value
        assert detail["classification_status"] == ClassificationStatus.FAILED.value
        assert "Simulated OpenAI error" in (detail["classification_error"] or "")

    # Simulate restart recovery: stale RUNNING classification becomes FAILED
    app2 = create_app(settings=settings)
    with TestClient(app2) as client2:
        _login_admin(client2)
        stale_detail = client2.get("/api/v1/crawl-jobs/job-cls-stale").json()
        assert stale_detail["status"] == CrawlJobStatus.COMPLETED.value
        assert stale_detail["classification_status"] == ClassificationStatus.FAILED.value
        assert "interrupted" in (stale_detail["classification_error"] or "").lower()


def test_crawling_js_calls_classify_after_import() -> None:
    crawling_js = (APP_ROOT / "app" / "static" / "js" / "crawling.js").read_text(encoding="utf-8")
    assert "/api/v1/news/crawler-import" in crawling_js
    assert "/fe-news/classify" in crawling_js
    assert "crawl_job_id" in crawling_js
