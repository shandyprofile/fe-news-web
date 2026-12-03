"""Add classification tracking and imported news IDs to crawl_jobs.

Revision ID: 20261203_0003
Revises: 20261203_0002
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "20261203_0003"
down_revision = "20261203_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add additive classification lifecycle columns to ``crawl_jobs``."""
    op.add_column("crawl_jobs", sa.Column("classification_status", sa.Text(), nullable=True))
    op.add_column(
        "crawl_jobs",
        sa.Column("classification_started_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "crawl_jobs",
        sa.Column("classification_finished_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "crawl_jobs",
        sa.Column("classification_result_json", sa.Text(), nullable=True),
    )
    op.add_column("crawl_jobs", sa.Column("classification_error", sa.Text(), nullable=True))
    op.add_column(
        "crawl_jobs",
        sa.Column(
            "imported_news_ids_json",
            sa.Text(),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Remove additive classification lifecycle columns from ``crawl_jobs``."""
    op.drop_column("crawl_jobs", "imported_news_ids_json")
    op.drop_column("crawl_jobs", "classification_error")
    op.drop_column("crawl_jobs", "classification_result_json")
    op.drop_column("crawl_jobs", "classification_finished_at")
    op.drop_column("crawl_jobs", "classification_started_at")
    op.drop_column("crawl_jobs", "classification_status")
