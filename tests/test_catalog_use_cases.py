from __future__ import annotations

from dataclasses import dataclass

from app.application.ports.repositories import CategoryInput, SiteInput
from app.application.sources.manage_sources import ManageSources
from app.application.taxonomy.manage_categories import ManageCategories
from app.business.sources.entities import Site
from app.business.taxonomy.entities import Category


@dataclass
class _Sites:
    commits: int = 0
    deletes: list[int] | None = None

    def list_all(self) -> list[Site]:
        return []

    def get_by_id(self, site_id: int) -> Site | None:
        return None

    def create(self, payload: SiteInput) -> Site:
        return Site(1, payload.name, payload.type, payload.base_url, payload.slug,
                    payload.is_listing, payload.enabled)

    def update(self, site_id: int, payload: SiteInput) -> Site | None:
        return None

    def toggle_enabled(self, site_id: int) -> Site | None:
        return None

    def delete(self, site_id: int) -> bool:
        if self.deletes is None:
            self.deletes = []
        self.deletes.append(site_id)
        return site_id == 7


@dataclass
class _Settings:
    values: dict[str, str] | None = None

    def get_all(self) -> dict[str, str]:
        return dict(self.values or {})

    def upsert_many(self, values: dict[str, str]) -> None:
        self.values = {**(self.values or {}), **values}


@dataclass
class _Categories:
    commits: int = 0
    orders: list[tuple[int, int]] | None = None

    def list_all(self) -> list[Category]:
        return []

    def get_by_id(self, category_id: int) -> Category | None:
        return None

    def create(self, payload: CategoryInput) -> Category:
        return Category(3, payload.category, payload.image_url, payload.description, payload.sort_order)

    def update(self, category_id: int, payload: CategoryInput) -> Category | None:
        return None

    def update_orders(self, orders: list[tuple[int, int]]) -> None:
        self.orders = orders

    def delete(self, category_id: int) -> bool:
        return False


class _Uow:
    def __init__(self, sites: _Sites, settings: _Settings, categories: _Categories) -> None:
        self.sites = sites
        self.settings = settings
        self.categories = categories

    def __enter__(self) -> _Uow:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        return None

    def commit(self) -> None:
        self.sites.commits += 1
        self.categories.commits += 1


def test_source_create_and_settings_update_commit_through_uow() -> None:
    sites = _Sites()
    settings = _Settings()
    categories = _Categories()
    use_case = ManageSources(lambda: _Uow(sites, settings, categories))

    site = use_case.create_site(
        SiteInput(name="News RSS", type="rss", base_url="https://example.org/feed")
    )
    use_case.update_settings({"timeSchedule": "08:00"})

    assert site.id == 1
    assert sites.commits == 2
    assert use_case.get_settings() == {"timeSchedule": "08:00"}


def test_missing_source_delete_does_not_commit_and_existing_delete_does() -> None:
    sites = _Sites()
    use_case = ManageSources(lambda: _Uow(sites, _Settings(), _Categories()))

    assert use_case.delete_site(9) is False
    assert sites.commits == 0
    assert use_case.delete_site(7) is True
    assert sites.commits == 1


def test_category_create_and_reorder_commit() -> None:
    sites = _Sites()
    categories = _Categories()
    use_case = ManageCategories(lambda: _Uow(sites, _Settings(), categories))

    category = use_case.create_category(CategoryInput(category="News", sort_order=4))
    use_case.reorder_categories([(category.id, 1)])

    assert category.category == "News"
    assert categories.orders == [(3, 1)]
    assert categories.commits == 2


def test_missing_category_update_does_not_commit() -> None:
    sites = _Sites()
    categories = _Categories()
    use_case = ManageCategories(lambda: _Uow(sites, _Settings(), categories))

    assert use_case.update_category(999, CategoryInput(category="Missing")) is None
    assert categories.commits == 0
