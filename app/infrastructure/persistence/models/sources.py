"""SQLAlchemy ORM models for the legacy ``sites`` and ``settings`` tables."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class SiteModel(Base):
    """Maps the existing ``sites`` table, preserving ``baseUrl`` column spelling."""

    __tablename__ = "sites"
    __table_args__ = (
        CheckConstraint("type IN ('web','rss')", name="ck_sites_type"),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
        nullable=True,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    base_url: Mapped[str] = mapped_column("baseUrl", Text, nullable=False)
    slug: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_listing: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default=text("0"),
    )
    enabled: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default=text("1"),
    )


class SettingModel(Base):
    """Maps the existing ``settings`` key-value table."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        server_default=text("CURRENT_TIMESTAMP"),
    )
