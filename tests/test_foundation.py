from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import Settings
from app.infrastructure.persistence.database import (
    build_engine,
    check_database,
)
from app.main import create_app


def test_application_startup_and_health_endpoint(
    client: TestClient,
) -> None:
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "connected"}
    assert response.headers.get("x-request-id")


def test_database_connection_uses_new_isolated_sqlite_file(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "connection-test.db"
    engine = build_engine(
        f"sqlite:///{database_path}",
        create_if_missing=True,
    )

    try:
        check_database(engine)
        assert database_path.is_file()
        with engine.connect() as connection:
            table_count = connection.execute(
                text("SELECT count(*) FROM sqlite_master WHERE type = 'table'")
            ).scalar_one()
        assert table_count == 0
    finally:
        engine.dispose()


def test_dashboard_renders_jinja_template(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "<html" in response.text.lower()
    assert "/static/css/app.css" in response.text


def test_jinja_environment_autoescapes_template_values(client: TestClient) -> None:
    rendered = client.app.state.templates.env.from_string("{{ value }}").render(
        value="<script>"
    )

    assert rendered == "&lt;script&gt;"


def test_static_asset_is_served(client: TestClient) -> None:
    response = client.get("/static/css/app.css")

    assert response.status_code == 200
    assert "text/css" in response.headers["content-type"]
    assert response.content


def test_unknown_api_route_uses_safe_error_envelope(client: TestClient) -> None:
    response = client.get("/api/v1/not-a-foundation-route")

    assert response.status_code == 404
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == "not_found"
    assert isinstance(body["error"]["message"], str)
    assert isinstance(body["error"]["details"], list)
    assert "traceback" not in response.text.lower()


def test_unhandled_api_exception_is_redacted_and_mapped(
    settings: Settings,
) -> None:
    app: FastAPI = create_app(settings=settings)

    def failing_endpoint() -> None:
        raise RuntimeError("private qa exception marker")

    app.add_api_route(
        "/api/v1/__qa_error__",
        failing_endpoint,
        methods=["GET"],
        include_in_schema=False,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/__qa_error__")

    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_server_error"
    assert "private qa exception marker" not in response.text
    assert "traceback" not in response.text.lower()
