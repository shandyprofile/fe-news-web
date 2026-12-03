"""Mappers converting SQLAlchemy ORM rows into framework-free domain entities."""

from __future__ import annotations

from app.business.identity.entities import User
from app.business.news.entities import News
from app.business.publication.entities import Newsletter
from app.business.sources.entities import Site
from app.business.taxonomy.entities import Category
from app.infrastructure.persistence.models import (
    CategoryModel,
    NewsModel,
    NewsletterModel,
    SiteModel,
    UserModel,
)


def to_user_entity(row: UserModel) -> User:
    """Convert a ``UserModel`` ORM row into a ``User`` entity."""
    return User(
        id=row.id,
        username=row.username,
        full_name=row.full_name,
        email=row.email,
        role=row.role,
        enabled=bool(row.enabled if row.enabled is not None else 1),
        created_at=row.created_at,
    )


def to_site_entity(row: SiteModel) -> Site:
    """Convert a ``SiteModel`` ORM row into a ``Site`` entity."""
    return Site(
        id=row.id,
        name=row.name,
        type=row.type,
        base_url=row.base_url,
        slug=row.slug,
        is_listing=bool(row.is_listing),
        enabled=bool(row.enabled if row.enabled is not None else 1),
    )


def to_category_entity(row: CategoryModel) -> Category:
    """Convert a ``CategoryModel`` ORM row into a ``Category`` entity."""
    return Category(
        id=row.id,
        category=row.category,
        image_url=row.image_url,
        description=row.description,
        sort_order=row.sort_order if row.sort_order is not None else 99,
    )


def to_news_entity(row: NewsModel) -> News:
    """Convert a ``NewsModel`` ORM row into a ``News`` entity."""
    return News(
        id=row.id,
        newsletter_id=row.newsletter_id,
        site_id=row.site_id,
        title=row.title,
        summary=row.summary,
        content=row.content,
        category=row.category,
        category_id=row.category_id,
        tags=row.tags,
        image_url=row.image_url,
        source_url=row.source_url,
        status=row.status,
        created_type=row.created_type,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        approved_by=row.approved_by,
        approved_at=row.approved_at,
    )


def to_newsletter_entity(row: NewsletterModel) -> Newsletter:
    """Convert a ``NewsletterModel`` ORM row into a ``Newsletter`` entity."""
    return Newsletter(
        id=row.id,
        title=row.title,
        status=row.status,
        created_by=row.created_by,
        created_at=row.created_at,
        published_by=row.published_by,
        published_at=row.published_at,
    )
