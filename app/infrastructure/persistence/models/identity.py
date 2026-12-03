"""SQLAlchemy ORM model for the legacy ``users`` table."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class UserModel(Base):
    """Maps the existing ``users`` table without altering columns or constraints."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('admin','staff')", name="ck_users_role"),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
        nullable=True,
    )
    username: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    # The Python name communicates that this may still contain a legacy
    # plaintext value. The physical column name remains unchanged for schema
    # compatibility until an approved credential migration changes it.
    credential_value: Mapped[str] = mapped_column("password", Text, nullable=False)
    full_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    email: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    role: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default=text("1"),
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        server_default=text("CURRENT_TIMESTAMP"),
    )
