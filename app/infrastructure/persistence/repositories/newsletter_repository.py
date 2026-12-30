"""SQLAlchemy implementation of ``NewsletterRepository``."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased

from app.application.ports.repositories import NewsletterNewsSelection
from app.business.publication.entities import (
    Newsletter,
    NewsletterCategoryGroup,
    NewsletterDetail,
    NewsletterSummary,
)
from app.infrastructure.persistence.models import (
    CategoryModel,
    NewsModel,
    NewsletterModel,
    SettingModel,
    UserModel,
)
from app.infrastructure.persistence.repositories.mappers import (
    to_category_entity,
    to_news_entity,
    to_newsletter_entity,
)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SqlAlchemyNewsletterRepository:
    """Persists and queries ``newsletters`` and their curated ``news`` items."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_all_with_stats(self) -> list[NewsletterSummary]:
        creator = aliased(UserModel)
        publisher = aliased(UserModel)

        stmt = (
            select(
                NewsletterModel,
                creator.username,
                publisher.username,
                func.count(NewsModel.id),
            )
            .outerjoin(creator, creator.id == NewsletterModel.created_by)
            .outerjoin(publisher, publisher.id == NewsletterModel.published_by)
            .outerjoin(NewsModel, NewsModel.newsletter_id == NewsletterModel.id)
            .group_by(NewsletterModel.id)
            .order_by(NewsletterModel.created_at.desc(), NewsletterModel.id.desc())
        )
        return [
            NewsletterSummary(
                newsletter=to_newsletter_entity(newsletter_row),
                created_by_username=created_by_username,
                published_by_username=published_by_username,
                total_news=int(total_news or 0),
            )
            for newsletter_row, created_by_username, published_by_username, total_news in self._session.execute(
                stmt
            )
        ]

    def get_by_id(self, newsletter_id: int) -> Newsletter | None:
        row = self._session.get(NewsletterModel, newsletter_id)
        return to_newsletter_entity(row) if row is not None else None

    @staticmethod
    def _order_setting_key(newsletter_id: int) -> str:
        return f"_newsletter_order:{newsletter_id}"

    def _load_curated_order(self, newsletter_id: int) -> dict[int, int]:
        row = self._session.get(SettingModel, self._order_setting_key(newsletter_id))
        if row is None or not row.value:
            return {}
        try:
            parsed = json.loads(row.value)
        except (TypeError, ValueError):
            return {}
        if not isinstance(parsed, list):
            return {}
        order_map: dict[int, int] = {}
        for pos, raw_id in enumerate(parsed):
            if isinstance(raw_id, int) and raw_id not in order_map:
                order_map[raw_id] = pos
        return order_map

    def get_detail(self, newsletter_id: int) -> NewsletterDetail | None:
        newsletter_row = self._session.get(NewsletterModel, newsletter_id)
        if newsletter_row is None:
            return None

        categories_stmt = (
            select(CategoryModel)
            .join(NewsModel, NewsModel.category_id == CategoryModel.id)
            .where(NewsModel.newsletter_id == newsletter_id)
            .distinct()
            .order_by(CategoryModel.sort_order.asc(), CategoryModel.id.asc())
        )
        category_rows = list(self._session.scalars(categories_stmt))

        curated_order = self._load_curated_order(newsletter_id)
        news_stmt = (
            select(NewsModel)
            .where(NewsModel.newsletter_id == newsletter_id)
            .order_by(NewsModel.approved_at.asc(), NewsModel.id.asc())
        )
        all_rows = list(self._session.scalars(news_stmt))
        all_rows.sort(
            key=lambda r: (
                curated_order.get(r.id, 10**9),
                r.approved_at or datetime.min,
                r.id or 0,
            )
        )

        news_by_category: dict[int | None, list[NewsModel]] = defaultdict(list)
        for item in all_rows:
            news_by_category[item.category_id].append(item)

        groups = tuple(
            NewsletterCategoryGroup(
                category=to_category_entity(category_row),
                news_items=tuple(
                    to_news_entity(news_row)
                    for news_row in news_by_category.get(category_row.id, ())
                ),
            )
            for category_row in category_rows
        )
        uncategorized = tuple(
            to_news_entity(news_row)
            for news_row in news_by_category.get(None, ())
        )
        return NewsletterDetail(
            newsletter=to_newsletter_entity(newsletter_row),
            groups=groups,
            uncategorized_news=uncategorized,
        )

    def create_with_news(
        self,
        *,
        title: str,
        created_by: int | None,
        selections: Sequence[NewsletterNewsSelection],
    ) -> Newsletter:
        now = _utc_now_naive()
        newsletter_row = NewsletterModel(
            title=title,
            created_by=created_by,
            status="draft",
        )
        self._session.add(newsletter_row)
        self._session.flush()

        all_categories = list(self._session.scalars(select(CategoryModel)))
        cat_by_id: dict[int, CategoryModel] = {
            int(cat.id): cat for cat in all_categories if cat.id is not None
        }
        cat_by_name: dict[str, CategoryModel] = {
            cat.category.strip().lower(): cat
            for cat in all_categories
            if cat.category and cat.category.strip()
        }

        indexed_selections = sorted(
            enumerate(selections),
            key=lambda pair: (
                pair[1].sort_order if pair[1].sort_order is not None else pair[0],
                pair[0],
            ),
        )

        ordered_news_ids: list[int] = []
        for rank, (_orig_idx, selection) in enumerate(indexed_selections):
            item_ts = now + timedelta(microseconds=rank)
            ordered_news_ids.append(int(selection.news_id))
            values: dict[str, object] = {
                "newsletter_id": newsletter_row.id,
                "status": "published",
                "approved_by": created_by,
                "approved_at": item_ts,
                "updated_at": item_ts,
            }

            if selection.category_id is not None and selection.category_id in cat_by_id:
                resolved_cat = cat_by_id[selection.category_id]
                values["category_id"] = resolved_cat.id
                values["category"] = (
                    selection.category
                    if selection.category is not None
                    else resolved_cat.category
                )
            elif selection.category is not None:
                values["category"] = selection.category
                matched_cat = cat_by_name.get(selection.category.strip().lower())
                if matched_cat is not None:
                    values["category_id"] = matched_cat.id

            stmt = (
                update(NewsModel)
                .where(NewsModel.id == selection.news_id)
                .values(**values)
            )
            self._session.execute(stmt)

        if ordered_news_ids and newsletter_row.id is not None:
            order_key = self._order_setting_key(int(newsletter_row.id))
            order_json = json.dumps(ordered_news_ids)
            order_stmt = sqlite_insert(SettingModel).values(
                key=order_key,
                value=order_json,
                updated_at=now,
            )
            order_stmt = order_stmt.on_conflict_do_update(
                index_elements=[SettingModel.key],
                set_={"value": order_json, "updated_at": now},
            )
            self._session.execute(order_stmt)

        self._session.flush()
        return to_newsletter_entity(newsletter_row)

    def publish(
        self,
        newsletter_id: int,
        *,
        published_by: int | None = None,
    ) -> Newsletter | None:
        row = self._session.get(NewsletterModel, newsletter_id)
        if row is None:
            return None

        row.status = "published"
        row.published_at = _utc_now_naive()
        if published_by is not None:
            row.published_by = published_by

        self._session.flush()
        return to_newsletter_entity(row)

    def delete_and_release_news(self, newsletter_id: int) -> int | None:
        row = self._session.get(NewsletterModel, newsletter_id)
        if row is None:
            return None

        release_stmt = (
            update(NewsModel)
            .where(NewsModel.newsletter_id == newsletter_id)
            .values(newsletter_id=None, status="draft")
        )
        release_result = self._session.execute(release_stmt)

        self._session.execute(
            delete(SettingModel).where(
                SettingModel.key == self._order_setting_key(newsletter_id)
            )
        )
        delete_stmt = delete(NewsletterModel).where(NewsletterModel.id == newsletter_id)
        self._session.execute(delete_stmt)
        self._session.flush()
        return int(release_result.rowcount or 0)
