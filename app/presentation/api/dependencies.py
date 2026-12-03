"""FastAPI dependencies for request-scoped infrastructure resources."""

from __future__ import annotations

from collections.abc import Generator

from fastapi import Request
from sqlalchemy.orm import Session


def get_db_session(request: Request) -> Generator[Session, None, None]:
    """Yield one SQLAlchemy session per request and always close it.

    Transaction commits remain the responsibility of an application use case;
    closing a session with an open transaction causes SQLAlchemy to roll it back.
    """
    session_factory = request.app.state.session_factory
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
