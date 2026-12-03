from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest

from app.application.identity.manage_users import (
    CannotManageOwnAccount,
    CreateUserCommand,
    InvalidUserRole,
    ManageUsers,
    UpdateUserCommand,
    UserAlreadyExists,
    WeakPassword,
)
from app.application.news.duplicate_checks import CheckDuplicateNews, DuplicateCheckUnavailable
from app.application.news.manage_news import (
    DuplicateNewsDetected,
    ManageNews,
    NewsValidationError,
)
from app.application.ports.repositories import (
    CreateNewsInput,
    NewsletterNewsSelection,
    NewUserInput,
    UpdateManualDraftInput,
    UpdateNewsInput,
    UpdateUserInput,
)
from app.application.publication.manage_newsletters import ManageNewsletters
from app.business.identity.entities import User
from app.business.news.entities import News, PagedNews, RecentNewsSnippet
from app.business.publication.entities import Newsletter
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher


class _Users:
    def __init__(self) -> None:
        self.rows: dict[int, User] = {}
        self.password_hashes: dict[int, str] = {}
        self.next_id = 1

    def list_all(self) -> list[User]:
        return list(self.rows.values())

    def get_by_id(self, user_id: int) -> User | None:
        return self.rows.get(user_id)

    def get_by_username(self, username: str) -> User | None:
        return next((user for user in self.rows.values() if user.username == username), None)

    def get_by_email(self, email: str) -> User | None:
        return next((user for user in self.rows.values() if user.email == email), None)

    def create(self, payload: NewUserInput) -> User:
        user = User(
            id=self.next_id,
            username=payload.username,
            full_name=payload.full_name,
            email=payload.email,
            role=payload.role,
            enabled=payload.enabled,
            created_at=None,
        )
        self.rows[user.id] = user
        self.password_hashes[user.id] = payload.password_hash
        self.next_id += 1
        return user

    def update(self, user_id: int, payload: UpdateUserInput) -> User | None:
        user = self.rows.get(user_id)
        if user is None:
            return None
        updated = replace(
            user,
            username=payload.username if payload.username is not None else user.username,
            full_name=(
                None
                if payload.clear_full_name
                else payload.full_name
                if payload.full_name is not None
                else user.full_name
            ),
            email=(
                None
                if payload.clear_email
                else payload.email
                if payload.email is not None
                else user.email
            ),
            role=payload.role if payload.role is not None else user.role,
            enabled=payload.enabled if payload.enabled is not None else user.enabled,
        )
        self.rows[user_id] = updated
        if payload.password_hash is not None:
            self.password_hashes[user_id] = payload.password_hash
        return updated

    def set_enabled(self, user_id: int, enabled: bool) -> bool:
        user = self.rows.get(user_id)
        if user is None:
            return False
        self.rows[user_id] = replace(user, enabled=enabled)
        return True

    def delete(self, user_id: int) -> bool:
        return self.rows.pop(user_id, None) is not None


class _News:
    def __init__(self) -> None:
        self.rows: dict[int, News] = {}
        self.recent: list[RecentNewsSnippet] = []
        self.fail_recent = False
        self.next_id = 1

    def get_by_id(self, news_id: int) -> News | None:
        return self.rows.get(news_id)

    def list_paged(
        self,
        *,
        page: int = 1,
        limit: int = 10,
        search: str = "",
        created_by: int | None = None,
        created_type: str | None = None,
    ) -> PagedNews:
        return PagedNews((), page, limit, 0, 1, search)

    def list_recent(self, days_ago: int) -> list[RecentNewsSnippet]:
        if self.fail_recent:
            raise RuntimeError("repository unavailable")
        return self.recent

    def create(self, payload: CreateNewsInput) -> News:
        row = News(
            id=self.next_id,
            newsletter_id=None,
            site_id=payload.site_id,
            title=payload.title,
            summary=payload.summary,
            content=payload.content,
            category=payload.category,
            category_id=payload.category_id,
            tags=payload.tags,
            image_url=payload.image_url,
            source_url=payload.source_url,
            status=payload.status,
            created_type=payload.created_type,
            created_by=payload.created_by,
            created_at=None,
            updated_at=None,
            approved_by=payload.approved_by,
            approved_at=payload.approved_at,
        )
        self.rows[row.id] = row
        self.next_id += 1
        return row

    def update(self, news_id: int, payload: UpdateNewsInput) -> News | None:
        old = self.rows.get(news_id)
        if old is None:
            return None
        updated = replace(
            old,
            site_id=payload.site_id,
            title=payload.title,
            summary=payload.summary,
            content=payload.content,
            category=payload.category,
            category_id=payload.category_id,
            tags=payload.tags,
            image_url=payload.image_url,
            source_url=payload.source_url,
            status=payload.status,
            created_type=payload.created_type,
            approved_by=payload.approved_by,
            approved_at=payload.approved_at,
        )
        self.rows[news_id] = updated
        return updated

    def update_draft_by_owner(
        self,
        news_id: int,
        user_id: int,
        payload: UpdateManualDraftInput,
    ) -> News | None:
        old = self.rows.get(news_id)
        if (
            old is None
            or old.created_by != user_id
            or old.status != "draft"
            or old.created_type != "manual"
        ):
            return None
        updated = replace(
            old,
            site_id=payload.site_id,
            title=payload.title,
            summary=payload.summary,
            content=payload.content,
            category_id=payload.category_id,
            tags=payload.tags,
            source_url=payload.source_url,
            image_url=payload.image_url or old.image_url,
        )
        self.rows[news_id] = updated
        return updated

    def delete(self, news_id: int) -> bool:
        return self.rows.pop(news_id, None) is not None

    def delete_draft_by_owner(self, news_id: int, user_id: int) -> bool:
        old = self.rows.get(news_id)
        if (
            old is None
            or old.created_by != user_id
            or old.status != "draft"
            or old.created_type != "manual"
        ):
            return False
        del self.rows[news_id]
        return True


class _Newsletters:
    def __init__(self) -> None:
        self.created: tuple[str, int | None, tuple[NewsletterNewsSelection, ...]] | None = None
        self.published: tuple[int, int | None] | None = None
        self.deleted_id: int | None = None
        self.next_id = 1

    def list_all_with_stats(self):
        return []

    def get_by_id(self, newsletter_id: int) -> Newsletter | None:
        return None

    def get_detail(self, newsletter_id: int):
        return None

    def create_with_news(
        self,
        *,
        title: str,
        created_by: int | None,
        selections: tuple[NewsletterNewsSelection, ...] | list[NewsletterNewsSelection],
    ) -> Newsletter:
        self.created = (title, created_by, tuple(selections))
        row = Newsletter(self.next_id, title, "draft", created_by, None, None, None)
        self.next_id += 1
        return row

    def publish(self, newsletter_id: int, *, published_by: int | None = None):
        self.published = (newsletter_id, published_by)
        return Newsletter(newsletter_id, "Edition", "published", 2, None, published_by, None)

    def delete_and_release_news(self, newsletter_id: int) -> int | None:
        self.deleted_id = newsletter_id
        return 3 if newsletter_id == 1 else None


class _UnitOfWork:
    def __init__(
        self,
        users: _Users,
        news: _News,
        newsletters: _Newsletters,
    ) -> None:
        self.users = users
        self.news = news
        self.newsletters = newsletters
        self.commits = 0

    def __enter__(self) -> _UnitOfWork:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def commit(self) -> None:
        self.commits += 1


def _factory() -> tuple[Callable[[], _UnitOfWork], _Users, _News, _Newsletters, list[_UnitOfWork]]:
    users = _Users()
    news = _News()
    newsletters = _Newsletters()
    opened: list[_UnitOfWork] = []

    def make_uow() -> _UnitOfWork:
        uow = _UnitOfWork(users, news, newsletters)
        opened.append(uow)
        return uow

    return make_uow, users, news, newsletters, opened


def test_manage_users_hashes_passwords_and_preserves_role_and_strength_rules(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    make_uow, users, _, _, opened = _factory()
    manager = ManageUsers(make_uow, password_hasher)

    user = manager.create_user(
        CreateUserCommand(
            username="writer",
            password="StrongPass1!",
            full_name="News Writer",
            email="writer@example.test",
        )
    )

    assert user.role == "staff"
    assert user.enabled is False
    stored_hash = users.password_hashes[user.id]
    assert stored_hash.startswith("$argon2id$")
    assert password_hasher.verify("StrongPass1!", stored_hash)
    assert "StrongPass1!" not in repr(
        CreateUserCommand(username="writer", password="StrongPass1!")
    )
    assert opened[-1].commits == 1

    with pytest.raises(WeakPassword):
        manager.create_user(CreateUserCommand(username="weak", password="weak"))
    with pytest.raises(InvalidUserRole):
        manager.create_user(
            CreateUserCommand(username="root", password="StrongPass1!", role="owner")
        )
    assert len(users.rows) == 1


def test_manage_users_conflicts_update_password_and_prevent_self_delete_or_disable(
    password_hasher: Argon2idPasswordHasher,
) -> None:
    make_uow, users, _, _, _ = _factory()
    manager = ManageUsers(make_uow, password_hasher)
    first = manager.create_user(
        CreateUserCommand(username="first", password="StrongPass1!", email="one@test")
    )
    second = manager.create_user(
        CreateUserCommand(username="second", password="StrongPass2!", email="two@test")
    )

    with pytest.raises(UserAlreadyExists):
        manager.create_user(
            CreateUserCommand(username="first", password="StrongPass3!")
        )
    with pytest.raises(UserAlreadyExists):
        manager.update_user(second.id, UpdateUserCommand(email="one@test"))

    changed = manager.update_user(
        first.id,
        UpdateUserCommand(password="ChangedPass3!", role="admin", enabled=True),
    )
    assert changed is not None and changed.role == "admin" and changed.enabled
    assert password_hasher.verify("ChangedPass3!", users.password_hashes[first.id])
    normalized = manager.update_user(first.id, UpdateUserCommand(role=""))
    assert normalized is not None and normalized.role == "staff"
    assert manager.toggle_user_enabled(second.id, acting_user_id=first.id) is not None

    with pytest.raises(CannotManageOwnAccount):
        manager.delete_user(first.id, acting_user_id=first.id)
    with pytest.raises(CannotManageOwnAccount):
        manager.toggle_user_enabled(first.id, acting_user_id=first.id)


def _news_input(**overrides: object) -> CreateNewsInput:
    values: dict[str, object] = {
        "title": "A useful report",
        "content": "Article body",
        "summary": "Short summary",
        "category_id": 3,
        "image_url": "https://example.test/image.jpg",
        "status": "published",
        "created_type": "crawler",
        "created_by": 99,
        "approved_by": 4,
    }
    values.update(overrides)
    return CreateNewsInput(**values)  # type: ignore[arg-type]


def _news_manager(make_uow: Callable[[], _UnitOfWork]) -> ManageNews:
    return ManageNews(make_uow, CheckDuplicateNews(make_uow))


def test_create_manual_news_forces_owned_draft_after_duplicate_check() -> None:
    make_uow, _, news_repo, _, opened = _factory()
    manager = _news_manager(make_uow)

    news = manager.create_manual_draft(
        _news_input(),
        author_id=7,
    )

    assert news.status == "draft"
    assert news.created_type == "manual"
    assert news.created_by == 7
    assert news.approved_by is None
    assert news.category_id == 3
    assert news.category is None
    assert len(news_repo.rows) == 1
    assert opened[-1].commits == 1


def test_admin_news_create_sets_actor_and_approval_metadata() -> None:
    make_uow, _, news_repo, _, opened = _factory()
    manager = _news_manager(make_uow)

    created = manager.create_news(
        _news_input(),
        acting_user_id=15,
    )

    assert created.created_by == 15
    assert created.created_type == "crawler"
    assert created.approved_by == 15
    assert created.approved_at is not None
    assert news_repo.rows[created.id] == created
    assert opened[-1].commits == 1


def test_manual_news_requires_content_and_fails_closed_on_duplicate_or_check_error() -> None:
    make_uow, _, news_repo, _, _ = _factory()
    manager = _news_manager(make_uow)
    with pytest.raises(NewsValidationError):
        manager.create_manual_draft(_news_input(title="  "), author_id=4)

    news_repo.recent = [
        RecentNewsSnippet(55, "A useful report", "Short summary", "Article body")
    ]
    with pytest.raises(DuplicateNewsDetected):
        manager.create_manual_draft(_news_input(), author_id=4)
    assert news_repo.rows == {}

    news_repo.recent = []
    news_repo.fail_recent = True
    with pytest.raises(DuplicateCheckUnavailable):
        manager.create_manual_draft(_news_input(), author_id=4)
    assert news_repo.rows == {}


def test_crawler_import_skips_duplicates_and_creates_remaining_drafts_atomically() -> None:
    make_uow, _, news_repo, _, opened = _factory()
    news_repo.recent = [
        RecentNewsSnippet(51, "Duplicate headline", "Already stored", "Existing article")
    ]
    manager = _news_manager(make_uow)

    result = manager.import_crawler_drafts(
        [
            _news_input(
                title="Duplicate headline",
                summary="Already stored",
                content="Existing article",
            ),
            _news_input(
                title="Fresh weather update",
                summary="A new forecast",
                content="Different content about tomorrow's forecast.",
            ),
        ],
        created_by=19,
    )

    assert len(result.created_news) == 1
    assert result.created_news[0].title == "Fresh weather update"
    assert result.created_news[0].status == "draft"
    assert result.created_news[0].created_type == "crawler"
    assert result.created_news[0].created_by == 19
    assert len(result.skipped_duplicates) == 1
    assert len(news_repo.rows) == 1
    assert opened[-1].commits == 1


def test_crawler_import_fails_closed_when_duplicate_check_is_unavailable() -> None:
    make_uow, _, news_repo, _, _ = _factory()
    news_repo.fail_recent = True
    manager = _news_manager(make_uow)

    with pytest.raises(DuplicateCheckUnavailable):
        manager.import_crawler_drafts([_news_input()], created_by=19)

    assert news_repo.rows == {}


def test_manual_draft_update_is_owner_scoped_and_ignores_own_duplicate() -> None:
    make_uow, _, news_repo, _, opened = _factory()
    existing = news_repo.create(
        _news_input(
            title="Before edit",
            status="draft",
            created_type="manual",
            created_by=7,
            approved_by=None,
        )
    )
    news_repo.recent = [
        RecentNewsSnippet(existing.id, existing.title, existing.summary, existing.content)
    ]
    manager = _news_manager(make_uow)

    denied = manager.update_manual_draft(
        existing.id,
        8,
        UpdateManualDraftInput(title="Other user's edit", content="Article body"),
    )
    assert denied is None
    assert news_repo.rows[existing.id].title == "Before edit"

    updated = manager.update_manual_draft(
        existing.id,
        7,
        UpdateManualDraftInput(
            title="After edit",
            content="Updated body",
            summary="Updated summary",
            category_id=4,
        ),
    )
    assert updated is not None and updated.title == "After edit"
    assert updated.category_id == 4
    assert opened[-1].commits == 1


def test_manual_draft_update_blocks_other_duplicates_and_preserves_status_rules() -> None:
    make_uow, _, news_repo, _, opened = _factory()
    existing = news_repo.create(
        _news_input(
            title="Draft title",
            status="draft",
            created_type="manual",
            created_by=7,
            approved_by=None,
        )
    )
    news_repo.recent = [
        RecentNewsSnippet(90, "Replacement headline", "Same summary", "New article body")
    ]
    manager = _news_manager(make_uow)

    with pytest.raises(DuplicateNewsDetected):
        manager.update_manual_draft(
            existing.id,
            7,
            UpdateManualDraftInput(
                title="Replacement headline",
                content="New article body",
                summary="Same summary",
            ),
        )
    assert news_repo.rows[existing.id].title == "Draft title"

    approved = manager.update_news(
        existing.id,
        UpdateNewsInput(
            title="Published headline",
            content="Article body",
            status="published",
            created_type="manual",
        ),
        acting_user_id=11,
    )
    assert approved is not None
    assert approved.approved_by == 11
    assert approved.approved_at is not None
    assert opened[-1].commits == 1


def test_newsletter_creation_explicit_publish_and_delete_release() -> None:
    make_uow, _, _, newsletters_repo, opened = _factory()
    manager = ManageNewsletters(
        make_uow,
        clock=lambda: datetime(2026, 12, 1, 14, 5, 6),
    )
    selections = [NewsletterNewsSelection(news_id=5, category="Spotlight")]

    created = manager.create_newsletter(selections, created_by=11)
    assert created.status == "draft"
    assert newsletters_repo.created == (
        "01/12/2026 14:05:06",
        11,
        tuple(selections),
    )
    assert opened[-1].commits == 1

    published = manager.publish_newsletter(created.id, published_by=12)
    assert published is not None and published.status == "published"
    assert newsletters_repo.published == (created.id, 12)
    assert opened[-1].commits == 1

    released_count = manager.delete_newsletter(created.id)
    assert released_count == 3
    assert newsletters_repo.deleted_id == created.id
    assert opened[-1].commits == 1
    assert manager.delete_newsletter(999) is None
    assert opened[-1].commits == 0
