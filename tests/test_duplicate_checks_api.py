from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.identity.principal import (
    AuthenticatedPrincipal,
    AuthenticationMethod,
    UserRole,
)
from app.business.news.duplicate_detection import DuplicateCheckResult
from app.presentation.api.auth_dependencies import require_staff_or_admin
from app.presentation.errors import register_exception_handlers
from app.presentation.api.routes.duplicate_checks import router


class _DuplicateUseCase:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.items = None

    def execute(self, items):
        self.items = items
        if self.fail:
            from app.application.news.duplicate_checks import DuplicateCheckUnavailable

            raise DuplicateCheckUnavailable
        return [
            DuplicateCheckResult(
                id=items[0].id,
                is_duplicate=True,
                duplicate_with_id=12,
                duplicate_with_index=0,
                duplicate_with_source="newsStore",
                similarity=100.0,
            )
        ]


def _client(use_case: _DuplicateUseCase) -> TestClient:
    app = FastAPI()
    app.state.check_duplicate_news = use_case
    principal = AuthenticatedPrincipal(
        user_id=7,
        username="staff-user",
        role=UserRole.STAFF,
        authentication_method=AuthenticationMethod.BEARER,
        csrf_claim="x" * 32,
    )
    app.dependency_overrides[require_staff_or_admin] = lambda: principal
    app.include_router(router, prefix="/api/v1")
    register_exception_handlers(app)
    return TestClient(app)


def test_duplicate_check_api_uses_database_backed_use_case_and_approved_threshold() -> None:
    use_case = _DuplicateUseCase()
    client = _client(use_case)

    response = client.post(
        "/api/v1/news/duplicate-checks",
        json={
            "items": [
                {
                    "id": None,
                    "title": "FPT opens a campus",
                    "summary": "News summary",
                    "content": "Article body",
                }
            ],
            "threshold": 70.0,
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "results": [
            {
                "id": None,
                "is_duplicate": True,
                "duplicate_with_id": 12,
                "duplicate_with_index": 0,
                "duplicate_with_source": "newsStore",
                "similarity": 100.0,
            }
        ]
    }
    assert use_case.items[0].title == "FPT opens a campus"


def test_duplicate_check_api_rejects_nonapproved_threshold() -> None:
    response = _client(_DuplicateUseCase()).post(
        "/api/v1/news/duplicate-checks",
        json={"items": [{"title": "Article"}], "threshold": 80},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "Article" not in response.text


def test_duplicate_check_api_fails_closed_when_use_case_is_unavailable() -> None:
    response = _client(_DuplicateUseCase(fail=True)).post(
        "/api/v1/news/duplicate-checks",
        json={"items": [{"title": "Article"}]},
    )

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "service_unavailable",
            "message": "The requested service is unavailable.",
            "details": [],
        }
    }
