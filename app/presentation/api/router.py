"""Version 1 API router registry."""

from fastapi import APIRouter

from app.presentation.api.routes.auth import router as auth_router
from app.presentation.api.routes.classifications import router as classifications_router
from app.presentation.api.routes.crawl_jobs import router as crawl_jobs_router
from app.presentation.api.routes.crawler_import import router as crawler_import_router
from app.presentation.api.routes.duplicate_checks import router as duplicate_checks_router
from app.presentation.api.routes.health import router as health_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(duplicate_checks_router)
api_router.include_router(crawler_import_router)
api_router.include_router(crawl_jobs_router)
api_router.include_router(classifications_router)
