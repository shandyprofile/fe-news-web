from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher
from app.main import create_app


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Provide an isolated application configuration and SQLite path."""
    return Settings(
        environment="test",
        debug=False,
        database_url=f"sqlite:///{tmp_path / 'foundation-test.db'}",
        database_create_if_missing=True,
        upload_dir=tmp_path / "uploads",
        jobs_dir=tmp_path / "jobs",
        logs_dir=tmp_path / "logs",
    )


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    """Run the app lifespan against the isolated test database."""
    with TestClient(create_app(settings=settings)) as test_client:
        yield test_client


@pytest.fixture
def password_hasher() -> Argon2idPasswordHasher:
    """Use a low-cost Argon2id adapter for deterministic, isolated unit tests."""
    return Argon2idPasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
