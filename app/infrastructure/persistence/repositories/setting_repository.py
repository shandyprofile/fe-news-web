"""SQLAlchemy implementation of ``SettingRepository``."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.infrastructure.persistence.models import SettingModel


class SqlAlchemySettingRepository:
    """Persists and retrieves ``settings`` key-value rows."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, key: str) -> str | None:
        row = self._session.get(SettingModel, key)
        return row.value if row is not None else None

    def get_all(self) -> dict[str, str]:
        stmt = select(SettingModel.key, SettingModel.value)
        return {
            key: value
            for key, value in self._session.execute(stmt)
            if not str(key).startswith("_")
        }

    def upsert_many(self, values: dict[str, str]) -> None:
        if not values:
            return
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for key, value in values.items():
            stmt = sqlite_insert(SettingModel).values(
                key=key,
                value=str(value),
                updated_at=now,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[SettingModel.key],
                set_={"value": str(value), "updated_at": now},
            )
            self._session.execute(stmt)
        self._session.flush()
