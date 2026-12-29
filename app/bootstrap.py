"""Composition root for application services and infrastructure adapters."""

from __future__ import annotations

from collections.abc import Callable
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.ai.classification import NewsClassificationService
from app.ai.pipeline import ProcessingPipeline
from app.application.ai.classify_news import ClassifyNews
from app.application.health import CheckHealth
from app.application.identity.authenticate_account import AuthenticateAccount
from app.application.identity.password_authentication import AuthenticatePassword
from app.application.jobs.manage_crawl_jobs import ManageCrawlJobs
from app.application.news.duplicate_checks import CheckDuplicateNews
from app.application.news.manage_news import ManageNews
from app.application.identity.manage_users import ManageUsers
from app.application.publication.manage_newsletters import ManageNewsletters
from app.application.sources.manage_sources import ManageSources
from app.application.taxonomy.manage_categories import ManageCategories
from app.application.unit_of_work import UnitOfWork
from app.config import Settings
from app.infrastructure.ai.crawl_pipeline import InternalCrawlPipeline
from app.infrastructure.ai.openai_client import OpenAIChatClient
from app.infrastructure.jobs.session_log_writer import CrawlSessionLogWriter
from app.infrastructure.jobs.worker import CrawlJobWorker
from app.infrastructure.persistence.database import (
    build_engine,
    build_session_factory,
    check_database,
)
from app.infrastructure.persistence.repositories import SqlAlchemyUnitOfWork
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher
from app.infrastructure.security.jwt_access_tokens import (
    AccessTokenConfiguration,
    JwtAccessTokenService,
)


def configure_database(settings: Settings) -> tuple[Engine, sessionmaker[Session]]:
    """Create the SQLAlchemy engine and request session factory."""
    engine = build_engine(
        settings.database_url,
        create_if_missing=settings.database_create_if_missing,
    )
    return engine, build_session_factory(engine)


def configure_health_check(engine: Engine) -> CheckHealth:
    """Wire the framework-neutral health use case to the database adapter."""
    return CheckHealth(database_probe=lambda: check_database(engine))


def configure_unit_of_work(session_factory: sessionmaker[Session]) -> SqlAlchemyUnitOfWork:
    """Create a request- or job-scoped SQLAlchemy unit of work."""
    return SqlAlchemyUnitOfWork(session_factory)


def configure_duplicate_check_use_case(
    unit_of_work_factory: Callable[[], UnitOfWork],
) -> CheckDuplicateNews:
    """Wire the deterministic news matcher to the repository port."""
    return CheckDuplicateNews(unit_of_work_factory)


def configure_manage_news_use_case(
    unit_of_work_factory: Callable[[], UnitOfWork],
    duplicate_checker: CheckDuplicateNews,
) -> ManageNews:
    """Wire news administration to repositories and duplicate validation."""
    return ManageNews(unit_of_work_factory, duplicate_checker)


def configure_manage_users_use_case(
    unit_of_work_factory: Callable[[], UnitOfWork],
) -> ManageUsers:
    """Wire user administration to the repository and Argon2id adapter."""
    return ManageUsers(unit_of_work_factory, Argon2idPasswordHasher())


def configure_manage_sources_use_case(
    unit_of_work_factory: Callable[[], UnitOfWork],
) -> ManageSources:
    """Wire source and setting use cases to the repository port."""
    return ManageSources(unit_of_work_factory)


def configure_manage_categories_use_case(
    unit_of_work_factory: Callable[[], UnitOfWork],
) -> ManageCategories:
    """Wire taxonomy use cases to the repository port."""
    return ManageCategories(unit_of_work_factory)


def configure_manage_newsletters_use_case(
    unit_of_work_factory: Callable[[], UnitOfWork],
) -> ManageNewsletters:
    """Wire newsletter curation to the repository port."""
    return ManageNewsletters(unit_of_work_factory)


def configure_classify_news_use_case(
    settings: Settings,
    unit_of_work_factory: Callable[[], UnitOfWork],
) -> ClassifyNews:
    """Wire AI news classification to the OpenAI adapter and category repository."""
    llm_client = OpenAIChatClient(
        api_key=settings.openai_api_key,
        model=settings.llm_model,
        timeout_seconds=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
        retry_base_seconds=settings.llm_retry_base_seconds,
    )
    return ClassifyNews(
        unit_of_work_factory,
        NewsClassificationService(llm_client),
    )


def configure_crawl_jobs(
    settings: Settings,
    unit_of_work_factory: Callable[[], UnitOfWork],
    *,
    pipeline: ProcessingPipeline | None = None,
    manage_news: ManageNews | None = None,
    classify_news: ClassifyNews | None = None,
    enable_scheduler: bool | None = None,
) -> tuple[ManageCrawlJobs, CrawlJobWorker]:
    """Wire crawl job use cases and the single in-process background worker."""
    resolved_pipeline = pipeline or InternalCrawlPipeline(
        config_dir=settings.crawl_config_dir,
        jobs_dir=settings.jobs_dir,
        seen_cache_path=settings.seen_cache_path,
        upload_dir=settings.upload_dir,
        openai_api_key=settings.openai_api_key,
        llm_model=settings.llm_model,
    )
    session_log_writer = CrawlSessionLogWriter(settings.logs_dir)
    manage_crawl_jobs = ManageCrawlJobs(
        unit_of_work_factory,
        session_logger=session_log_writer,
    )
    worker = CrawlJobWorker(
        uow_factory=unit_of_work_factory,
        pipeline=resolved_pipeline,
        manage_jobs=manage_crawl_jobs,
        manage_news=manage_news,
        classify_news=classify_news,
        session_logger=session_log_writer,
        enable_scheduler=(
            settings.environment != "test"
            if enable_scheduler is None
            else enable_scheduler
        ),
    )
    manage_crawl_jobs.set_enqueue_callback(worker.enqueue)
    manage_crawl_jobs.set_cancel_callback(worker.request_cancel)
    return manage_crawl_jobs, worker


def configure_authentication(
    settings: Settings,
    unit_of_work_factory: Callable[[], UnitOfWork],
) -> tuple[AuthenticateAccount | None, JwtAccessTokenService | None]:
    """Wire account authentication only when an environment secret is supplied.

    Leaving ``AUTH_SIGNING_SECRET`` unset disables login without preventing
    application startup. Production never falls back to a committed or legacy
    signing secret.
    """
    if settings.auth_signing_secret is None:
        return None, None

    token_service = JwtAccessTokenService(
        AccessTokenConfiguration(
            signing_secret=settings.auth_signing_secret,
            issuer=settings.auth_token_issuer,
            audience=settings.auth_token_audience,
            lifetime_seconds=settings.auth_token_lifetime_seconds,
            secure_cookies=settings.environment == "production",
        )
    )
    password_authenticator = AuthenticatePassword(
        unit_of_work_factory,
        Argon2idPasswordHasher(),
    )
    account_authenticator = AuthenticateAccount(
        password_authenticator,
        unit_of_work_factory,
    )
    return account_authenticator, token_service
