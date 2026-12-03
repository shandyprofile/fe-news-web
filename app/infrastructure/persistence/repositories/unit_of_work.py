"""SQLAlchemy implementation of the application ``UnitOfWork`` protocol."""

from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.persistence.repositories.category_repository import (
    SqlAlchemyCategoryRepository,
)
from app.infrastructure.persistence.repositories.news_repository import (
    SqlAlchemyNewsRepository,
)
from app.infrastructure.persistence.repositories.newsletter_repository import (
    SqlAlchemyNewsletterRepository,
)
from app.infrastructure.persistence.repositories.setting_repository import (
    SqlAlchemySettingRepository,
)
from app.infrastructure.persistence.repositories.crawl_job_repository import (
    SqlAlchemyCrawlJobRepository,
)
from app.infrastructure.persistence.repositories.site_repository import (
    SqlAlchemySiteRepository,
)
from app.infrastructure.persistence.repositories.user_repository import (
    SqlAlchemyUserRepository,
)


class SqlAlchemyUnitOfWork:
    """Manages one SQLAlchemy session and its repository adapters per transaction."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._session: Session | None = None

    def __enter__(self) -> SqlAlchemyUnitOfWork:
        session = self._session_factory()
        self._session = session
        self.users = SqlAlchemyUserRepository(session)
        self.sites = SqlAlchemySiteRepository(session)
        self.settings = SqlAlchemySettingRepository(session)
        self.categories = SqlAlchemyCategoryRepository(session)
        self.news = SqlAlchemyNewsRepository(session)
        self.newsletters = SqlAlchemyNewsletterRepository(session)
        self.crawl_jobs = SqlAlchemyCrawlJobRepository(session)
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        if self._session is None:
            return
        try:
            if exc_type is not None:
                self._session.rollback()
        finally:
            self._session.close()
            self._session = None

    def commit(self) -> None:
        """Commit the active unit-of-work transaction."""
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        self._session.commit()

    def rollback(self) -> None:
        """Roll back the active unit-of-work transaction."""
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        self._session.rollback()
