"""SQLAlchemy implementation of ``CategoryRepository``."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.application.ports.repositories import CategoryInput
from app.business.taxonomy.entities import Category
from app.infrastructure.persistence.models import CategoryModel
from app.infrastructure.persistence.repositories.mappers import to_category_entity


class SqlAlchemyCategoryRepository:
    """Persists and retrieves ``categories`` rows via an injected SQLAlchemy session."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_all(self) -> list[Category]:
        stmt = select(CategoryModel).order_by(
            CategoryModel.sort_order.asc(),
            CategoryModel.id.asc(),
        )
        return [to_category_entity(row) for row in self._session.scalars(stmt)]

    def get_by_id(self, category_id: int) -> Category | None:
        row = self._session.get(CategoryModel, category_id)
        return to_category_entity(row) if row is not None else None

    def get_by_name(self, name: str) -> Category | None:
        stmt = select(CategoryModel).where(CategoryModel.category == name)
        row = self._session.scalar(stmt)
        return to_category_entity(row) if row is not None else None

    def create(self, payload: CategoryInput) -> Category:
        row = CategoryModel(
            category=payload.category,
            image_url=payload.image_url,
            description=payload.description,
            sort_order=payload.sort_order,
        )
        self._session.add(row)
        self._session.flush()
        return to_category_entity(row)

    def update(self, category_id: int, payload: CategoryInput) -> Category | None:
        row = self._session.get(CategoryModel, category_id)
        if row is None:
            return None

        row.category = payload.category
        row.image_url = payload.image_url
        row.description = payload.description
        row.sort_order = payload.sort_order

        self._session.flush()
        return to_category_entity(row)

    def update_orders(self, orders: Sequence[tuple[int, int]]) -> None:
        for category_id, sort_order in orders:
            stmt = (
                update(CategoryModel)
                .where(CategoryModel.id == category_id)
                .values(sort_order=sort_order)
            )
            self._session.execute(stmt)
        self._session.flush()

    def delete(self, category_id: int) -> bool:
        stmt = delete(CategoryModel).where(CategoryModel.id == category_id)
        result = self._session.execute(stmt)
        self._session.flush()
        return (result.rowcount or 0) > 0
