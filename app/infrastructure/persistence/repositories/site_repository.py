"""SQLAlchemy implementation of ``SiteRepository``."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.application.ports.repositories import SiteInput
from app.business.sources.entities import Site
from app.infrastructure.persistence.models import SiteModel
from app.infrastructure.persistence.repositories.mappers import to_site_entity


class SqlAlchemySiteRepository:
    """Persists and retrieves ``sites`` rows via an injected SQLAlchemy session."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_all(self) -> list[Site]:
        stmt = select(SiteModel).order_by(SiteModel.name.asc(), SiteModel.id.asc())
        return [to_site_entity(row) for row in self._session.scalars(stmt)]

    def list_enabled(self) -> list[Site]:
        stmt = (
            select(SiteModel)
            .where(SiteModel.enabled == 1)
            .order_by(SiteModel.id.asc())
        )
        return [to_site_entity(row) for row in self._session.scalars(stmt)]

    def get_by_id(self, site_id: int) -> Site | None:
        row = self._session.get(SiteModel, site_id)
        return to_site_entity(row) if row is not None else None

    def create(self, payload: SiteInput) -> Site:
        is_web = payload.type == "web"
        row = SiteModel(
            name=payload.name,
            type=payload.type,
            base_url=payload.base_url,
            slug=payload.slug if is_web else None,
            is_listing=(1 if payload.is_listing else 0) if is_web else None,
            enabled=1 if payload.enabled else 0,
        )
        self._session.add(row)
        self._session.flush()
        return to_site_entity(row)

    def update(self, site_id: int, payload: SiteInput) -> Site | None:
        row = self._session.get(SiteModel, site_id)
        if row is None:
            return None

        is_web = payload.type == "web"
        row.name = payload.name
        row.type = payload.type
        row.base_url = payload.base_url
        row.slug = payload.slug if is_web else None
        row.is_listing = (1 if payload.is_listing else 0) if is_web else None
        row.enabled = 1 if payload.enabled else 0

        self._session.flush()
        return to_site_entity(row)

    def toggle_enabled(self, site_id: int) -> Site | None:
        row = self._session.get(SiteModel, site_id)
        if row is None:
            return None
        row.enabled = 0 if row.enabled == 1 else 1
        self._session.flush()
        return to_site_entity(row)

    def delete(self, site_id: int) -> bool:
        stmt = delete(SiteModel).where(SiteModel.id == site_id)
        result = self._session.execute(stmt)
        self._session.flush()
        return (result.rowcount or 0) > 0
