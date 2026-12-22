"""FastAPI application factory and ASGI entry point."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from app.application.health import CheckHealth
from app.application.unit_of_work import UnitOfWork
from app.bootstrap import (
    configure_authentication,
    configure_classify_news_use_case,
    configure_crawl_jobs,
    configure_database,
    configure_duplicate_check_use_case,
    configure_health_check,
    configure_manage_news_use_case,
    configure_manage_users_use_case,
    configure_manage_sources_use_case,
    configure_manage_categories_use_case,
    configure_manage_newsletters_use_case,
    configure_unit_of_work,
)
from app.config import Settings
from app.infrastructure.persistence.database import dispose_engine
from app.logging_config import configure_logging
from app.presentation.api.router import api_router
from app.presentation.errors import register_exception_handlers
from app.presentation.middleware import RequestContextMiddleware
from app.presentation.web.router import web_router
from app.presentation.web.image_urls import DEFAULT_IMAGE_URL, safe_image_url

APP_DIRECTORY = Path(__file__).resolve().parent
TEMPLATE_DIRECTORY = APP_DIRECTORY / "templates"
STATIC_DIRECTORY = APP_DIRECTORY / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a configured app without creating tables or running migrations."""
    app_settings = settings or Settings.from_environment()
    configure_logging(app_settings.log_level)
    engine, session_factory = configure_database(app_settings)
    health_check: CheckHealth = configure_health_check(engine)

    def unit_of_work_factory() -> UnitOfWork:
        """Create a fresh SQLAlchemy unit of work for each application use case."""
        return configure_unit_of_work(session_factory)

    authenticate_account, access_token_service = configure_authentication(
        app_settings,
        unit_of_work_factory,
    )
    check_duplicate_news = configure_duplicate_check_use_case(unit_of_work_factory)
    manage_news = configure_manage_news_use_case(
        unit_of_work_factory,
        check_duplicate_news,
    )
    manage_users = configure_manage_users_use_case(unit_of_work_factory)
    manage_sources = configure_manage_sources_use_case(unit_of_work_factory)
    manage_categories = configure_manage_categories_use_case(unit_of_work_factory)
    manage_newsletters = configure_manage_newsletters_use_case(unit_of_work_factory)
    classify_news = configure_classify_news_use_case(app_settings, unit_of_work_factory)
    manage_crawl_jobs, crawl_job_worker = configure_crawl_jobs(
        app_settings,
        unit_of_work_factory,
        manage_news=manage_news,
        classify_news=classify_news,
    )
    templates = Jinja2Templates(directory=str(TEMPLATE_DIRECTORY))
    templates.env.autoescape = True
    templates.env.filters["safe_image_url"] = safe_image_url
    templates.env.globals["default_image_url"] = DEFAULT_IMAGE_URL

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.settings = app_settings
        application.state.engine = engine
        application.state.session_factory = session_factory
        application.state.health_check = health_check
        application.state.templates = templates
        application.state.auth_unit_of_work_factory = unit_of_work_factory
        application.state.authenticate_account = authenticate_account
        application.state.access_token_service = access_token_service
        application.state.check_duplicate_news = check_duplicate_news
        application.state.manage_news = manage_news
        application.state.manage_users = manage_users
        application.state.manage_sources = manage_sources
        application.state.manage_categories = manage_categories
        application.state.manage_newsletters = manage_newsletters
        application.state.classify_news = classify_news
        application.state.manage_crawl_jobs = manage_crawl_jobs
        application.state.crawl_job_worker = crawl_job_worker
        app_settings.upload_dir.expanduser().mkdir(parents=True, exist_ok=True)
        app_settings.jobs_dir.expanduser().mkdir(parents=True, exist_ok=True)
        crawl_job_worker.start()
        try:
            yield
        finally:
            crawl_job_worker.stop()
            dispose_engine(engine)

    application = FastAPI(
        title="News Application Foundation",
        version="0.1.0",
        debug=app_settings.debug,
        lifespan=lifespan,
    )
    application.state.settings = app_settings
    application.state.engine = engine
    application.state.session_factory = session_factory
    application.state.health_check = health_check
    application.state.templates = templates
    application.state.auth_unit_of_work_factory = unit_of_work_factory
    application.state.authenticate_account = authenticate_account
    application.state.access_token_service = access_token_service
    application.state.check_duplicate_news = check_duplicate_news
    application.state.manage_news = manage_news
    application.state.manage_users = manage_users
    application.state.manage_sources = manage_sources
    application.state.manage_categories = manage_categories
    application.state.manage_newsletters = manage_newsletters
    application.state.classify_news = classify_news
    application.state.manage_crawl_jobs = manage_crawl_jobs
    application.state.crawl_job_worker = crawl_job_worker
    application.add_middleware(RequestContextMiddleware)
    application.include_router(api_router, prefix="/api/v1")
    application.include_router(web_router)
    application.mount(
        "/static",
        StaticFiles(directory=str(STATIC_DIRECTORY), check_dir=True),
        name="static",
    )
    register_exception_handlers(application)
    return application


app = create_app()
