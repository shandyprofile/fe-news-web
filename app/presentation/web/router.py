"""Server-rendered Jinja2 router registry."""

from fastapi import APIRouter

from app.presentation.web.routes import (
    auth,
    categories,
    crawling,
    fe_news,
    home,
    manual_news,
    media,
    news_management,
    sites,
    users,
)

web_router = APIRouter()
web_router.include_router(media.router)
web_router.include_router(auth.router)
web_router.include_router(home.router)
web_router.include_router(sites.router)
web_router.include_router(categories.router)
web_router.include_router(users.router)
web_router.include_router(manual_news.router)
web_router.include_router(news_management.router)
web_router.include_router(fe_news.router)
web_router.include_router(crawling.router)
