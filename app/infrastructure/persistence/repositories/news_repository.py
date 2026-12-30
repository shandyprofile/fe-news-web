"""SQLAlchemy implementation of ``NewsRepository``."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.application.ports.repositories import (
    CreateNewsInput,
    NewsCategoryAssignment,
    UpdateManualDraftInput,
    UpdateNewsInput,
)
from app.business.news.entities import (
    News,
    NewsListItem,
    PagedNews,
    RecentNewsSnippet,
)
from app.infrastructure.persistence.models import (
    CategoryModel,
    NewsModel,
    SiteModel,
    UserModel,
)
from app.infrastructure.persistence.repositories.mappers import to_news_entity


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SqlAlchemyNewsRepository:
    """Persists and queries ``news`` records without leaking ORM objects."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, news_id: int) -> News | None:
        row = self._session.get(NewsModel, news_id)
        return to_news_entity(row) if row is not None else None

    def list_all(self) -> list[NewsListItem]:
        creator = aliased(UserModel)
        approver = aliased(UserModel)
        resolved_category = func.coalesce(CategoryModel.category, NewsModel.category)

        stmt = (
            select(
                NewsModel,
                SiteModel.name,
                creator.username,
                approver.username,
                resolved_category,
            )
            .outerjoin(SiteModel, SiteModel.id == NewsModel.site_id)
            .outerjoin(creator, creator.id == NewsModel.created_by)
            .outerjoin(approver, approver.id == NewsModel.approved_by)
            .outerjoin(CategoryModel, CategoryModel.id == NewsModel.category_id)
            .order_by(NewsModel.created_at.desc(), NewsModel.id.desc())
        )
        return [
            NewsListItem(
                news=to_news_entity(news_row),
                site_name=site_name,
                created_by_username=created_by_username,
                approved_by_username=approved_by_username,
                resolved_category=category_label,
            )
            for news_row, site_name, created_by_username, approved_by_username, category_label in self._session.execute(
                stmt
            )
        ]

    def list_paged(
        self,
        *,
        page: int = 1,
        limit: int = 10,
        search: str = "",
        created_by: int | None = None,
        created_type: str | None = None,
    ) -> PagedNews:
        page_num = max(1, page)
        limit_num = max(1, limit)
        offset = (page_num - 1) * limit_num

        creator = aliased(UserModel)
        approver = aliased(UserModel)
        resolved_category = func.coalesce(CategoryModel.category, NewsModel.category)

        filters = []
        if created_by is not None:
            filters.append(NewsModel.created_by == created_by)
        if created_type is not None:
            filters.append(NewsModel.created_type == created_type)

        trimmed_search = search.strip()
        if trimmed_search:
            keyword = f"%{trimmed_search}%"
            filters.append(
                or_(
                    NewsModel.title.like(keyword),
                    NewsModel.summary.like(keyword),
                    SiteModel.name.like(keyword),
                    resolved_category.like(keyword),
                    creator.username.like(keyword),
                    NewsModel.created_type.like(keyword),
                )
            )

        count_stmt = (
            select(func.count(NewsModel.id))
            .select_from(NewsModel)
            .outerjoin(SiteModel, SiteModel.id == NewsModel.site_id)
            .outerjoin(creator, creator.id == NewsModel.created_by)
            .outerjoin(CategoryModel, CategoryModel.id == NewsModel.category_id)
            .where(*filters)
        )
        total_items = int(self._session.scalar(count_stmt) or 0)
        total_pages = max(1, math.ceil(total_items / limit_num))

        data_stmt = (
            select(
                NewsModel,
                SiteModel.name,
                creator.username,
                approver.username,
                resolved_category,
            )
            .outerjoin(SiteModel, SiteModel.id == NewsModel.site_id)
            .outerjoin(creator, creator.id == NewsModel.created_by)
            .outerjoin(approver, approver.id == NewsModel.approved_by)
            .outerjoin(CategoryModel, CategoryModel.id == NewsModel.category_id)
            .where(*filters)
            .order_by(NewsModel.created_at.desc(), NewsModel.id.desc())
            .limit(limit_num)
            .offset(offset)
        )
        items = tuple(
            NewsListItem(
                news=to_news_entity(news_row),
                site_name=site_name,
                created_by_username=created_by_username,
                approved_by_username=approved_by_username,
                resolved_category=category_label,
            )
            for news_row, site_name, created_by_username, approved_by_username, category_label in self._session.execute(
                data_stmt
            )
        )

        return PagedNews(
            items=items,
            current_page=page_num,
            limit=limit_num,
            total_items=total_items,
            total_pages=total_pages,
            search=trimmed_search,
        )

    def list_drafts(self) -> list[NewsListItem]:
        resolved_category = func.coalesce(CategoryModel.category, NewsModel.category)
        stmt = (
            select(NewsModel, SiteModel.name, resolved_category)
            .outerjoin(SiteModel, SiteModel.id == NewsModel.site_id)
            .outerjoin(CategoryModel, CategoryModel.id == NewsModel.category_id)
            .where(NewsModel.status == "draft")
            .order_by(NewsModel.created_at.desc(), NewsModel.id.desc())
        )
        return [
            NewsListItem(
                news=to_news_entity(news_row),
                site_name=site_name,
                created_by_username=None,
                approved_by_username=None,
                resolved_category=category_label,
            )
            for news_row, site_name, category_label in self._session.execute(stmt)
        ]

    def list_recent(self, days_ago: int) -> list[RecentNewsSnippet]:
        window_modifier = f"-{max(0, int(days_ago))} days"
        stmt = (
            select(NewsModel.id, NewsModel.title, NewsModel.summary, NewsModel.content)
            .where(func.datetime(NewsModel.created_at) > func.datetime("now", window_modifier))
            .order_by(NewsModel.created_at.desc(), NewsModel.id.desc())
        )
        return [
            RecentNewsSnippet(
                id=news_id,
                title=title,
                summary=summary,
                content=content,
            )
            for news_id, title, summary, content in self._session.execute(stmt)
        ]

    def list_source_urls(self) -> list[str]:
        stmt = (
            select(NewsModel.source_url)
            .where(NewsModel.source_url.is_not(None))
            .where(func.trim(NewsModel.source_url) != "")
        )
        return [url for url in self._session.scalars(stmt) if url]

    def create(self, payload: CreateNewsInput) -> News:
        row = NewsModel(
            site_id=payload.site_id,
            title=payload.title,
            summary=payload.summary if payload.summary is not None else payload.content,
            content=payload.content,
            category=payload.category,
            category_id=payload.category_id,
            tags=payload.tags,
            image_url=payload.image_url,
            source_url=payload.source_url,
            status=payload.status,
            created_type=payload.created_type,
            created_by=payload.created_by,
            approved_by=payload.approved_by,
            approved_at=payload.approved_at,
        )
        self._session.add(row)
        self._session.flush()
        return to_news_entity(row)

    def update(self, news_id: int, payload: UpdateNewsInput) -> News | None:
        row = self._session.get(NewsModel, news_id)
        if row is None:
            return None

        row.site_id = payload.site_id
        row.title = payload.title
        row.summary = payload.summary
        row.content = payload.content
        row.category = payload.category
        row.category_id = payload.category_id
        row.tags = payload.tags
        row.image_url = payload.image_url
        row.source_url = payload.source_url
        row.status = payload.status
        row.created_type = payload.created_type
        row.approved_by = payload.approved_by
        row.approved_at = payload.approved_at
        row.updated_at = _utc_now_naive()

        self._session.flush()
        return to_news_entity(row)

    def update_draft_by_owner(
        self,
        news_id: int,
        user_id: int,
        payload: UpdateManualDraftInput,
    ) -> News | None:
        stmt = select(NewsModel).where(
            NewsModel.id == news_id,
            NewsModel.created_by == user_id,
            NewsModel.status == "draft",
            NewsModel.created_type == "manual",
        )
        row = self._session.scalar(stmt)
        if row is None:
            return None

        row.site_id = payload.site_id
        row.title = payload.title
        row.summary = payload.summary
        row.content = payload.content
        row.category_id = payload.category_id
        row.tags = payload.tags
        row.source_url = payload.source_url
        if payload.image_url:
            row.image_url = payload.image_url
        row.updated_at = _utc_now_naive()

        self._session.flush()
        return to_news_entity(row)

    def update_categories(self, assignments: Sequence[NewsCategoryAssignment]) -> int:
        now = _utc_now_naive()
        updated = 0
        for assignment in assignments:
            stmt = (
                update(NewsModel)
                .where(NewsModel.id == assignment.news_id)
                .values(category_id=assignment.category_id, updated_at=now)
            )
            result = self._session.execute(stmt)
            updated += result.rowcount or 0
        self._session.flush()
        return updated

    def delete(self, news_id: int) -> bool:
        stmt = delete(NewsModel).where(NewsModel.id == news_id)
        result = self._session.execute(stmt)
        self._session.flush()
        return (result.rowcount or 0) > 0

    def delete_draft_by_owner(self, news_id: int, user_id: int) -> bool:
        stmt = delete(NewsModel).where(
            NewsModel.id == news_id,
            NewsModel.created_by == user_id,
            NewsModel.status == "draft",
            NewsModel.created_type == "manual",
        )
        result = self._session.execute(stmt)
        self._session.flush()
        return (result.rowcount or 0) > 0
