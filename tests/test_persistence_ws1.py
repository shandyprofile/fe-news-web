from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.application.ports.repositories import (
    CategoryInput,
    CreateNewsInput,
    NewUserInput,
    NewsCategoryAssignment,
    NewsletterNewsSelection,
    SiteInput,
    UpdateManualDraftInput,
    UpdateUserInput,
)
from app.business.identity.entities import User
from app.business.news.entities import News
from app.business.publication.entities import Newsletter
from app.business.sources.entities import Site
from app.business.taxonomy.entities import Category
from app.infrastructure.persistence.database import (
    build_engine,
    build_session_factory,
    dispose_engine,
)
from app.infrastructure.persistence.repositories import SqlAlchemyUnitOfWork
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher

APP_ROOT = Path(__file__).resolve().parents[1]


def _make_alembic_config(database_url: str) -> Config:
    config = Config(str(APP_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(APP_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


@pytest.fixture
def migrated_uow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[SqlAlchemyUnitOfWork, str]:
    db_path = tmp_path / "ws1-isolated.db"
    database_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)

    engine = build_engine(database_url, create_if_missing=True)
    with engine.connect():
        pass
    dispose_engine(engine)

    alembic_cfg = _make_alembic_config(database_url)
    command.upgrade(alembic_cfg, "head")

    runtime_engine = build_engine(database_url, create_if_missing=False)
    session_factory = build_session_factory(runtime_engine)
    uow = SqlAlchemyUnitOfWork(session_factory)
    try:
        yield uow, database_url
    finally:
        dispose_engine(runtime_engine)


def test_alembic_baseline_creates_expected_schema_and_passes_check(
    migrated_uow: tuple[SqlAlchemyUnitOfWork, str],
) -> None:
    _, database_url = migrated_uow
    alembic_cfg = _make_alembic_config(database_url)
    command.check(alembic_cfg)

    engine = build_engine(database_url, create_if_missing=False)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        expected = {
            "alembic_version",
            "categories",
            "crawl_schedules",
            "email_campaigns",
            "email_templates",
            "news",
            "newsletters",
            "settings",
            "sites",
            "subscribers",
            "users",
        }
        assert expected.issubset(tables)
        user_columns = [col["name"] for col in inspector.get_columns("users")]
        assert "password" in user_columns
        assert "credential_value" not in user_columns

        site_columns = [col["name"] for col in inspector.get_columns("sites")]
        assert "baseUrl" in site_columns

        news_columns = [col["name"] for col in inspector.get_columns("news")]
        assert news_columns[-1] == "category_id"

        with engine.connect() as conn:
            fk_enabled = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
        assert fk_enabled == 1
    finally:
        dispose_engine(engine)


def test_user_site_setting_and_category_repositories(
    migrated_uow: tuple[SqlAlchemyUnitOfWork, str],
    password_hasher: Argon2idPasswordHasher,
) -> None:
    uow, _ = migrated_uow
    with uow:
        user = uow.users.create(
            NewUserInput(
                username="editor1",
                password_hash=password_hasher.hash("editor-password"),
                full_name="Editor One",
                email="editor1@example.org",
                role="staff",
            )
        )
        assert isinstance(user, User)
        assert user.enabled is True
        assert not hasattr(user, "password")

        updated_user = uow.users.update(
            user.id,
            UpdateUserInput(role="admin", clear_full_name=True),
        )
        assert updated_user is not None
        assert updated_user.role == "admin"
        assert updated_user.full_name is None

        assert uow.users.set_enabled(user.id, False) is True
        fetched_user = uow.users.get_by_username("editor1")
        assert fetched_user is not None and fetched_user.enabled is False
        assert not hasattr(fetched_user, "password")
        credential = uow.users.get_password_credential("editor1")
        assert credential is not None
        assert password_hasher.verify("editor-password", credential.credential_value)
        assert "editor-password" not in repr(credential)
        replacement_hash = password_hasher.hash("editor-password")
        assert uow.users.update_password_hash_if_unchanged(
            user.id,
            expected_credential=credential.credential_value,
            password_hash=replacement_hash,
        ) is True
        assert uow.users.update_password_hash_if_unchanged(
            user.id,
            expected_credential=credential.credential_value,
            password_hash=password_hasher.hash("stale-write"),
        ) is False
        upgraded_credential = uow.users.get_password_credential("editor1")
        assert upgraded_credential is not None
        assert upgraded_credential.credential_value == replacement_hash

        web_site = uow.sites.create(
            SiteInput(
                name="Example Web",
                type="web",
                base_url="https://example.org/news",
                slug="example_web",
                is_listing=True,
                enabled=True,
            )
        )
        rss_site = uow.sites.create(
            SiteInput(
                name="Example RSS",
                type="rss",
                base_url="https://example.org/feed.xml",
                slug="ignored_slug",
                is_listing=True,
                enabled=False,
            )
        )
        assert isinstance(web_site, Site)
        assert rss_site.slug is None
        assert rss_site.is_listing is False
        assert [s.id for s in uow.sites.list_enabled()] == [web_site.id]

        toggled = uow.sites.toggle_enabled(rss_site.id)
        assert toggled is not None and toggled.enabled is True

        uow.settings.upsert_many({"timeSchedule": "07:00", "spotlight": "off"})
        uow.settings.upsert_many({"timeSchedule": "08:30"})
        assert uow.settings.get("timeSchedule") == "08:30"
        assert uow.settings.get_all() == {"timeSchedule": "08:30", "spotlight": "off"}

        cat_b = uow.categories.create(CategoryInput(category="Culture", sort_order=20))
        cat_a = uow.categories.create(CategoryInput(category="Tech", sort_order=10))
        assert isinstance(cat_a, Category)
        assert [c.id for c in uow.categories.list_all()] == [cat_a.id, cat_b.id]

        uow.categories.update_orders([(cat_b.id, 1), (cat_a.id, 2)])
        assert [c.id for c in uow.categories.list_all()] == [cat_b.id, cat_a.id]
        uow.commit()


def test_news_and_newsletter_repositories_and_rollback(
    migrated_uow: tuple[SqlAlchemyUnitOfWork, str],
    password_hasher: Argon2idPasswordHasher,
) -> None:
    uow, _ = migrated_uow
    with uow:
        author = uow.users.create(
            NewUserInput(
                username="author1",
                password_hash=password_hasher.hash("author-one-password"),
                role="staff",
            )
        )
        other_user = uow.users.create(
            NewUserInput(
                username="author2",
                password_hash=password_hasher.hash("author-two-password"),
                role="staff",
            )
        )
        site = uow.sites.create(
            SiteInput(name="Site A", type="rss", base_url="https://example.org/rss")
        )
        cat1 = uow.categories.create(CategoryInput(category="Spotlight", sort_order=1))
        cat2 = uow.categories.create(CategoryInput(category="News", sort_order=2))

        manual_news = uow.news.create(
            CreateNewsInput(
                site_id=site.id,
                title="Draft Story",
                content="Full body",
                category_id=cat2.id,
                status="draft",
                created_type="manual",
                created_by=author.id,
            )
        )
        assert isinstance(manual_news, News)
        assert manual_news.summary == "Full body"

        denied = uow.news.update_draft_by_owner(
            manual_news.id,
            other_user.id,
            UpdateManualDraftInput(title="Hijack", content="Bad"),
        )
        assert denied is None

        updated = uow.news.update_draft_by_owner(
            manual_news.id,
            author.id,
            UpdateManualDraftInput(
                title="Updated Draft",
                summary="Short summary",
                content="Updated body",
                site_id=site.id,
                category_id=cat1.id,
                image_url="/images/news/sample.jpg",
            ),
        )
        assert updated is not None
        assert updated.title == "Updated Draft"
        assert updated.category_id == cat1.id
        assert updated.updated_at is not None

        paged = uow.news.list_paged(
            page=1,
            limit=10,
            search="Spotlight",
            created_by=author.id,
            created_type="manual",
        )
        assert paged.total_items == 1
        assert paged.items[0].resolved_category == "Spotlight"

        assert len(uow.news.list_recent(3)) == 1
        assert uow.news.update_categories([NewsCategoryAssignment(manual_news.id, cat2.id)]) == 1

        newsletter = uow.newsletters.create_with_news(
            title="01/12/2026 16:00:00",
            created_by=author.id,
            selections=[NewsletterNewsSelection(news_id=manual_news.id, category="News")],
        )
        assert isinstance(newsletter, Newsletter)
        assert newsletter.status == "draft"

        detail = uow.newsletters.get_detail(newsletter.id)
        assert detail is not None
        assert len(detail.groups) == 1
        assert detail.groups[0].category.id == cat2.id
        assert detail.groups[0].news_items[0].status == "published"

        published = uow.newsletters.publish(newsletter.id, published_by=author.id)
        assert published is not None and published.status == "published"

        summaries = uow.newsletters.list_all_with_stats()
        assert len(summaries) == 1 and summaries[0].total_news == 1

        released = uow.newsletters.delete_and_release_news(newsletter.id)
        assert released == 1
        after_release = uow.news.get_by_id(manual_news.id)
        assert after_release is not None
        assert after_release.newsletter_id is None
        assert after_release.status == "draft"
        uow.commit()

    with pytest.raises(RuntimeError, match="abort"):
        with uow:
            uow.categories.create(CategoryInput(category="TransientCategory", sort_order=50))
            raise RuntimeError("abort")

    with uow:
        assert uow.categories.get_by_name("TransientCategory") is None

    with pytest.raises(IntegrityError):
        with uow:
            uow.news.create(
                CreateNewsInput(
                    site_id=999999,
                    title="Invalid FK",
                    content="Should fail FK check",
                )
            )


def test_news_category_compatibility_preserves_both_fields_and_prefers_linked_label(
    migrated_uow: tuple[SqlAlchemyUnitOfWork, str],
) -> None:
    uow, _ = migrated_uow
    with uow:
        category = uow.categories.create(CategoryInput(category="Taxonomy label"))
        conflict = uow.news.create(
            CreateNewsInput(
                title="Conflicting historical labels",
                content="Body",
                category="Legacy text label",
                category_id=category.id,
            )
        )
        text_only = uow.news.create(
            CreateNewsInput(
                title="Text-only historical label",
                content="Body",
                category="Unlinked legacy label",
                category_id=None,
            )
        )

        assert conflict.category == "Legacy text label"
        assert conflict.category_id == category.id
        assert text_only.category == "Unlinked legacy label"
        assert text_only.category_id is None

        list_items = {item.news.id: item for item in uow.news.list_all()}
        assert list_items[conflict.id].resolved_category == "Taxonomy label"
        assert list_items[text_only.id].resolved_category == "Unlinked legacy label"
        uow.commit()


def test_user_repository_rejects_plaintext_credentials(
    migrated_uow: tuple[SqlAlchemyUnitOfWork, str],
) -> None:
    uow, _ = migrated_uow
    with uow:
        with pytest.raises(ValueError, match="Argon2id hashes"):
            uow.users.create(
                NewUserInput(username="unhashed", password_hash="plaintext-value")
            )
        assert uow.users.get_by_username("unhashed") is None
