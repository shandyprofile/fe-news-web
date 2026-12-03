"""SQLAlchemy engine and session construction.

This module deliberately does not create tables or run migrations. Schema changes
belong to reviewed Alembic revisions after the legacy database baseline is approved.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker


def build_engine(database_url: str, *, create_if_missing: bool = False) -> Engine:
    """Build an engine, refusing an unexpected missing SQLite file by default.

    ``create_if_missing`` is an explicit opt-in for a new, isolated application
    database (for example, the development Compose volume). It must not be enabled
    when pointing at the preserved legacy database.
    """
    url = make_url(database_url)
    connect_args: dict[str, object] = {}

    if url.get_backend_name() == "sqlite":
        connect_args["check_same_thread"] = False
        sqlite_path = _sqlite_file_path(url)
        if sqlite_path is not None and not sqlite_path.exists():
            if not create_if_missing:
                raise FileNotFoundError(
                    "Configured SQLite database file does not exist: "
                    f"{sqlite_path}. Verify DATABASE_URL or explicitly enable "
                    "database creation for a new application database."
                )
            sqlite_path.parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(url, connect_args=connect_args, pool_pre_ping=True)
    if url.get_backend_name() == "sqlite":
        _register_sqlite_foreign_keys(engine)
    return engine


def _register_sqlite_foreign_keys(engine: Engine) -> None:
    """Enable SQLite foreign-key enforcement on every opened connection."""

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: object, _connection_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a session factory with explicit transaction control for use cases."""
    return sessionmaker(
        bind=engine,
        class_=Session,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


def check_database(engine: Engine) -> bool:
    """Return whether a lightweight read-only SQLite connectivity check succeeds."""
    try:
        with engine.connect() as connection:
            return connection.execute(text("SELECT 1")).scalar_one() == 1
    except SQLAlchemyError:
        return False


def dispose_engine(engine: Engine) -> None:
    """Release pooled connections during application shutdown."""
    engine.dispose()


def _sqlite_file_path(url: URL) -> Path | None:
    """Resolve file-backed SQLite paths; return None for memory databases."""
    database = url.database
    if not database or database == ":memory:" or url.query.get("mode") == "memory":
        return None

    if database.startswith("file:"):
        database = database[5:].split("?", maxsplit=1)[0]
        database = unquote(database)

    path = Path(database).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path
