"""SQLAlchemy ORM model for the legacy ``categories`` table."""

from __future__ import annotations

from sqlalchemy import Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class CategoryModel(Base):
    """Maps the existing ``categories`` table."""

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
        nullable=True,
    )
    category: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default=text("99"),
    )
