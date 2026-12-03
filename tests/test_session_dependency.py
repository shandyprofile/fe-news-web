from __future__ import annotations

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings
from app.main import create_app
from app.presentation.api.dependencies import get_db_session


class TrackingSession(Session):
    """Session test double recording whether the request dependency closes it."""

    closed_by_dependency = False

    def close(self) -> None:
        self.closed_by_dependency = True
        super().close()


def test_request_session_dependency_closes_session(settings: Settings) -> None:
    app: FastAPI = create_app(settings=settings)
    sessions: list[TrackingSession] = []

    def session_factory() -> TrackingSession:
        session = TrackingSession(bind=app.state.engine)
        sessions.append(session)
        return session

    def session_probe(session: Session = Depends(get_db_session)) -> dict[str, int]:
        return {"result": int(session.execute(text("SELECT 1")).scalar_one())}

    app.add_api_route(
        "/api/v1/__qa_session_probe__",
        session_probe,
        methods=["GET"],
        include_in_schema=False,
    )

    with TestClient(app) as client:
        client.app.state.session_factory = session_factory
        response = client.get("/api/v1/__qa_session_probe__")

    assert response.status_code == 200
    assert response.json() == {"result": 1}
    assert len(sessions) == 1
    assert sessions[0].closed_by_dependency
