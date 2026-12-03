from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from fastapi.testclient import TestClient

from app.application.ports.repositories import NewUserInput
from app.bootstrap import configure_unit_of_work
from app.config import Settings
from app.infrastructure.persistence.database import (
    build_engine,
    build_session_factory,
    dispose_engine,
)
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher
from app.infrastructure.persistence.repositories import SqlAlchemyUnitOfWork
from app.main import create_app

APP_ROOT = Path(__file__).resolve().parents[1]


def _alembic_config(database_url: str) -> Config:
    config = Config(str(APP_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(APP_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


@pytest.fixture
def authenticated_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, int]:
    """Run the composed app against a migrated, isolated SQLite database."""
    database_url = f"sqlite:///{tmp_path / 'auth-integration.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    engine = build_engine(database_url, create_if_missing=True)
    with engine.connect():
        pass
    dispose_engine(engine)
    command.upgrade(_alembic_config(database_url), "head")

    runtime_engine = build_engine(database_url, create_if_missing=False)
    session_factory = build_session_factory(runtime_engine)
    def uow_factory() -> SqlAlchemyUnitOfWork:
        return configure_unit_of_work(session_factory)

    hasher = Argon2idPasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
    with uow_factory() as uow:
        user = uow.users.create(
            NewUserInput(
                username="integration-admin",
                password_hash=hasher.hash("StrongPass1!"),
                role="admin",
                enabled=True,
            )
        )
        uow.commit()
        user_id = user.id
    dispose_engine(runtime_engine)

    settings = Settings(
        environment="test",
        debug=False,
        database_url=database_url,
        database_create_if_missing=False,
        upload_dir=tmp_path / "uploads",
        auth_signing_secret="test-secret-that-is-at-least-thirty-two-bytes",
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        yield client, user_id


def test_composed_auth_cookie_duplicate_api_and_csrf_flow(
    authenticated_client: tuple[TestClient, int],
) -> None:
    client, user_id = authenticated_client

    unauthenticated = client.get("/api/v1/auth/me")
    assert unauthenticated.status_code == 401

    login = client.post(
        "/api/v1/auth/login",
        json={"username": "integration-admin", "password": "StrongPass1!"},
    )
    assert login.status_code == 200
    assert login.headers["cache-control"] == "no-store"
    assert login.json()["user"]["id"] == user_id
    assert "StrongPass1!" not in login.text

    current_user = client.get("/api/v1/auth/me")
    assert current_user.status_code == 200
    assert current_user.json()["user"]["role"] == "admin"

    duplicate_check = client.post(
        "/api/v1/news/duplicate-checks",
        json={"items": [{"title": "A new article", "content": "Article body"}]},
    )
    assert duplicate_check.status_code == 200
    assert duplicate_check.json()["results"][0]["is_duplicate"] is False

    denied_logout = client.post("/api/v1/auth/logout")
    assert denied_logout.status_code == 403
    logout = client.post(
        "/api/v1/auth/logout",
        headers={"X-CSRF-Token": login.json()["csrf_token"]},
    )
    assert logout.status_code == 204
    assert client.get("/api/v1/auth/me").status_code == 401


def test_login_is_disabled_when_signing_secret_is_missing(client: TestClient) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "someone", "password": "guess"},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
    assert "guess" not in response.text


def test_crawler_import_requires_csrf_and_skips_duplicates(
    authenticated_client: tuple[TestClient, int],
) -> None:
    client, _user_id = authenticated_client
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "integration-admin", "password": "StrongPass1!"},
    )
    assert login.status_code == 200
    csrf_token = login.json()["csrf_token"]
    payload = {
        "items": [
            {
                "title": "A distinct crawler import for integration coverage",
                "summary": "Unique import summary",
                "content": "Unique import article content for the crawler endpoint.",
                "category": "Transient legacy label",
                "image_url": "123123",
                "source_url": "https://example.org/unique-crawler-import",
            }
        ]
    }

    csrf_denied = client.post("/api/v1/news/crawler-import", json=payload)
    assert csrf_denied.status_code == 403

    imported = client.post(
        "/api/v1/news/crawler-import",
        json=payload,
        headers={"X-CSRF-Token": csrf_token},
    )
    assert imported.status_code == 200
    assert imported.json()["success"] is True
    assert imported.json()["total"] == 1
    assert imported.json()["skipped_duplicates"] == 0
    assert "Unique import article content" not in imported.text

    news_id = imported.json()["created_ids"][0]
    with client.app.state.auth_unit_of_work_factory() as uow:
        imported_news = uow.news.get_by_id(news_id)
    assert imported_news is not None
    assert imported_news.created_type == "crawler"
    assert imported_news.status == "draft"
    assert imported_news.category is None
    assert imported_news.category_id is None
    assert imported_news.image_url == "123123"

    duplicate = client.post(
        "/api/v1/news/crawler-import",
        json=payload,
        headers={"X-CSRF-Token": csrf_token},
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["success"] is False
    assert duplicate.json()["total"] == 0
    assert duplicate.json()["skipped_duplicates"] == 1

    staff_hasher = Argon2idPasswordHasher(
        time_cost=1,
        memory_cost=8192,
        parallelism=1,
    )
    with client.app.state.auth_unit_of_work_factory() as uow:
        uow.users.create(
            NewUserInput(
                username="integration-staff",
                password_hash=staff_hasher.hash("StrongPass1!"),
                role="staff",
                enabled=True,
            )
        )
        uow.commit()

    staff_login = client.post(
        "/api/v1/auth/login",
        json={"username": "integration-staff", "password": "StrongPass1!"},
    )
    assert staff_login.status_code == 200
    staff_import = client.post(
        "/api/v1/news/crawler-import",
        json=payload,
        headers={"X-CSRF-Token": staff_login.json()["csrf_token"]},
    )
    assert staff_import.status_code == 403
