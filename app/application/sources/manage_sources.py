"""Use cases for the configured source catalog and crawl settings."""

from __future__ import annotations

from collections.abc import Callable

from app.application.ports.repositories import SiteInput
from app.application.unit_of_work import UnitOfWork
from app.business.sources.entities import Site


class ManageSources:
    """Coordinate source repository operations and transaction boundaries."""

    def __init__(self, unit_of_work_factory: Callable[[], UnitOfWork]) -> None:
        self._unit_of_work_factory = unit_of_work_factory

    def list_sites(self) -> list[Site]:
        """Return all configured web and RSS sources."""
        with self._unit_of_work_factory() as uow:
            return uow.sites.list_all()

    def get_site(self, site_id: int) -> Site | None:
        """Return one configured source when it exists."""
        with self._unit_of_work_factory() as uow:
            return uow.sites.get_by_id(site_id)

    def create_site(self, payload: SiteInput) -> Site:
        """Create a source and commit the transaction."""
        with self._unit_of_work_factory() as uow:
            site = uow.sites.create(payload)
            uow.commit()
            return site

    def update_site(self, site_id: int, payload: SiteInput) -> Site | None:
        """Update a source or return ``None`` when it does not exist."""
        with self._unit_of_work_factory() as uow:
            site = uow.sites.update(site_id, payload)
            if site is not None:
                uow.commit()
            return site

    def toggle_site(self, site_id: int) -> Site | None:
        """Toggle a source's enabled state, preserving the legacy action."""
        with self._unit_of_work_factory() as uow:
            site = uow.sites.toggle_enabled(site_id)
            if site is not None:
                uow.commit()
            return site

    def delete_site(self, site_id: int) -> bool:
        """Delete a source if possible; foreign-key failures remain visible."""
        with self._unit_of_work_factory() as uow:
            deleted = uow.sites.delete(site_id)
            if deleted:
                uow.commit()
            return deleted

    def get_settings(self) -> dict[str, str]:
        """Return the existing key/value crawl settings."""
        with self._unit_of_work_factory() as uow:
            return uow.settings.get_all()

    def update_settings(self, values: dict[str, str]) -> None:
        """Persist provided setting values without inventing new keys."""
        with self._unit_of_work_factory() as uow:
            uow.settings.upsert_many(values)
            uow.commit()
