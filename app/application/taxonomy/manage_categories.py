"""Use cases for editorial category management and ordering."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from app.application.ports.repositories import CategoryInput
from app.application.unit_of_work import UnitOfWork
from app.business.taxonomy.entities import Category


class ManageCategories:
    """Coordinate category repository operations and transaction boundaries."""

    def __init__(self, unit_of_work_factory: Callable[[], UnitOfWork]) -> None:
        self._unit_of_work_factory = unit_of_work_factory

    def list_categories(self) -> list[Category]:
        """Return categories in their configured sort order."""
        with self._unit_of_work_factory() as uow:
            return uow.categories.list_all()

    def get_category(self, category_id: int) -> Category | None:
        """Return one category when it exists."""
        with self._unit_of_work_factory() as uow:
            return uow.categories.get_by_id(category_id)

    def create_category(self, payload: CategoryInput) -> Category:
        """Create a category and commit the transaction."""
        with self._unit_of_work_factory() as uow:
            category = uow.categories.create(payload)
            uow.commit()
            return category

    def update_category(self, category_id: int, payload: CategoryInput) -> Category | None:
        """Update a category or return ``None`` when it does not exist."""
        with self._unit_of_work_factory() as uow:
            category = uow.categories.update(category_id, payload)
            if category is not None:
                uow.commit()
            return category

    def reorder_categories(self, orders: Sequence[tuple[int, int]]) -> None:
        """Persist the submitted category ordering in one transaction."""
        with self._unit_of_work_factory() as uow:
            uow.categories.update_orders(orders)
            uow.commit()

    def delete_category(self, category_id: int) -> bool:
        """Delete a category if possible; related-news constraints remain visible."""
        with self._unit_of_work_factory() as uow:
            deleted = uow.categories.delete(category_id)
            if deleted:
                uow.commit()
            return deleted
