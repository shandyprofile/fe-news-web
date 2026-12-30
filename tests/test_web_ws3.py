from __future__ import annotations

import io
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from PIL import Image

from app.application.ports.repositories import CreateNewsInput, NewUserInput
from app.bootstrap import configure_database, configure_unit_of_work
from app.config import Settings
from app.infrastructure.persistence.database import build_engine, dispose_engine
from app.infrastructure.security.argon2_password_hasher import Argon2idPasswordHasher
from app.main import create_app

APP_ROOT = Path(__file__).resolve().parents[1]
TEST_SECRET = "ws3-test-signing-secret-with-at-least-32-bytes"


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(10, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def ws3_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, Settings]:
    db_path = tmp_path / "ws3-web.db"
    database_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)

    engine = build_engine(database_url, create_if_missing=True)
    with engine.connect():
        pass
    dispose_engine(engine)

    alembic_cfg = Config(str(APP_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(APP_ROOT / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(alembic_cfg, "head")

    settings = Settings(
        environment="test",
        debug=False,
        database_url=database_url,
        database_create_if_missing=False,
        upload_dir=tmp_path / "uploads",
        auth_signing_secret=TEST_SECRET,
    )
    hasher = Argon2idPasswordHasher()
    app_engine, sf = configure_database(settings)
    uow = configure_unit_of_work(sf)
    with uow:
        uow.users.create(
            NewUserInput(
                username="admin_user",
                password_hash=hasher.hash("AdminPass!1"),
                role="admin",
                enabled=True,
            )
        )
        uow.users.create(
            NewUserInput(
                username="staff_user",
                password_hash=hasher.hash("StaffPass!1"),
                role="staff",
                enabled=True,
            )
        )
        uow.commit()
    dispose_engine(app_engine)

    with TestClient(create_app(settings=settings)) as client:
        yield client, settings


def _login_form(client: TestClient, username: str, password: str) -> str:
    resp = client.post(
        "/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    csrf = client.cookies.get("news_csrf")
    assert csrf
    return csrf


def test_auth_redirects_role_gates_and_logout_csrf(
    ws3_client: tuple[TestClient, Settings],
) -> None:
    client, _ = ws3_client

    for protected in ("/", "/manual-news/", "/setting-sites/", "/fe-news/", "/crawling/"):
        r = client.get(protected, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"

    assert client.get("/login").status_code == 200

    # Staff login redirects to /manual-news and cannot access admin pages
    staff_csrf = _login_form(client, "staff_user", "StaffPass!1")
    for admin_path in (
        "/setting-sites/",
        "/categories-filter/",
        "/news-management/",
        "/fe-news/",
        "/crawling/",
        "/user-management/",
    ):
        r = client.get(admin_path, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/manual-news"

    assert client.post("/logout", data={}, follow_redirects=False).status_code == 403
    logout = client.post("/logout", data={"csrf_token": staff_csrf}, follow_redirects=False)
    assert logout.status_code == 303
    assert logout.headers["location"] == "/login"


def test_sites_categories_uploads_and_users_ssr_flows(
    ws3_client: tuple[TestClient, Settings],
) -> None:
    client, _ = ws3_client
    csrf = _login_form(client, "admin_user", "AdminPass!1")

    # Legacy static images resolve
    for path in (
        "/images/fe_new_default.png",
        "/images/Logo_FPT_University.svg",
        "/images/categories/banner.png",
        "/images/categories/footer.png",
    ):
        assert client.get(path).status_code == 200

    # Site create / toggle / edit / delete
    assert client.post("/setting-sites/create", data={"name": "Bad"}, follow_redirects=False).status_code == 403
    r = client.post(
        "/setting-sites/create",
        data={
            "csrf_token": csrf,
            "name": "Example Site",
            "type": "web",
            "baseUrl": "https://example.org",
            "slug": "/news",
            "is_listing": "on",
            "enabled": "on",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "Example Site" in client.get("/setting-sites/").text

    # Category create with valid PNG upload and invalid upload rejection
    bad_upload = client.post(
        "/categories-filter/create",
        data={"csrf_token": csrf, "category": "BadImg", "sort_order": "1"},
        files={"image": ("bad.png", b"not-an-image", "image/png")},
    )
    assert bad_upload.status_code == 400

    ok_upload = client.post(
        "/categories-filter/create",
        data={
            "csrf_token": csrf,
            "category": "Tech",
            "description": "Tech news",
            "sort_order": "1",
        },
        files={"image": ("cat.png", _png_bytes(), "image/png")},
        follow_redirects=False,
    )
    assert ok_upload.status_code == 303
    cat_page = client.get("/categories-filter/")
    assert "Tech" in cat_page.text

    # Uploaded image is served under /images/categories/
    uow = client.app.state.auth_unit_of_work_factory()
    with uow:
        cats = uow.categories.list_all()
        assert len(cats) == 1
        uploaded_url = cats[0].image_url
        assert uploaded_url and uploaded_url.startswith("/images/categories/")
    assert client.get(uploaded_url).status_code == 200

    # Reorder endpoint accepts X-CSRF-Token header
    reorder = client.post(
        "/categories-filter/reorder",
        json={"categories": [{"id": cats[0].id, "sort_order": 5}]},
        headers={"X-CSRF-Token": csrf},
    )
    assert reorder.status_code == 200

    # User add validates password complexity and hashes via Argon2id
    weak = client.post(
        "/user-management/add",
        data={
            "csrf_token": csrf,
            "username": "newstaff",
            "password": "weak",
            "confirm_password": "weak",
            "role": "staff",
        },
        follow_redirects=False,
    )
    assert weak.status_code == 303
    assert "error=" in weak.headers["location"]

    strong = client.post(
        "/user-management/add",
        data={
            "csrf_token": csrf,
            "username": "newstaff",
            "password": "StrongPass!1",
            "confirm_password": "StrongPass!1",
            "role": "staff",
            "enabled": "1",
        },
        follow_redirects=False,
    )
    assert strong.status_code == 303
    assert "success=" in strong.headers["location"]
    assert "newstaff" in client.get("/user-management/").text


def test_manual_news_update_escaping_and_newsletter_preview_vs_publish(
    ws3_client: tuple[TestClient, Settings],
) -> None:
    client, _ = ws3_client
    admin_csrf = _login_form(client, "admin_user", "AdminPass!1")

    # Create category first
    client.post(
        "/categories-filter/create",
        data={"csrf_token": admin_csrf, "category": "Tin tức", "sort_order": "1"},
        follow_redirects=False,
    )

    # Seed one record with malformed image_url ('123123') and XSS payload in title
    uow = client.app.state.auth_unit_of_work_factory()
    with uow:
        cat = uow.categories.list_all()[0]
        staff = uow.users.get_by_username("staff_user")
        assert staff is not None
        malformed_news = uow.news.create(
            CreateNewsInput(
                title="<script>alert(1)</script>",
                summary="Safe summary",
                content="Body content",
                category_id=cat.id,
                image_url="123123",
                status="draft",
                created_type="manual",
                created_by=staff.id,
            )
        )
        uow.commit()

    # Staff can edit their own draft and persist changes (fixing legacy incomplete handler)
    staff_csrf = _login_form(client, "staff_user", "StaffPass!1")
    edit_page = client.get(f"/manual-news/edit/{malformed_news.id}")
    assert edit_page.status_code == 200
    assert "<script>alert(1)</script>" not in edit_page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in edit_page.text
    assert "/static/images/fe_new_default.png" in edit_page.text

    save_edit = client.post(
        f"/manual-news/edit/{malformed_news.id}",
        data={
            "csrf_token": staff_csrf,
            "title": "Updated Staff Draft",
            "summary": "Updated summary",
            "content": "Updated content body",
            "category_id": str(cat.id),
        },
        follow_redirects=False,
    )
    assert save_edit.status_code == 303

    with uow:
        reloaded = uow.news.get_by_id(malformed_news.id)
        assert reloaded is not None
        assert reloaded.title == "Updated Staff Draft"
        assert reloaded.image_url == "123123"

    # Admin FE News curation & read-only preview vs explicit POST publish
    admin_csrf = _login_form(client, "admin_user", "AdminPass!1")
    fe_page = client.get("/fe-news/")
    assert fe_page.status_code == 200
    assert "Updated Staff Draft" in fe_page.text

    created_nl = client.post(
        "/fe-news/create-by-news-list",
        json={"newsList": [{"id": malformed_news.id, "category": "Tin tức"}]},
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert created_nl.status_code == 200
    nl_id = created_nl.json()["newsletter_id"]

    # GET preview must NOT publish the newsletter
    preview = client.get(f"/fe-news/get-template/{nl_id}")
    assert preview.status_code == 200
    assert "Updated Staff Draft" in preview.text
    with uow:
        nl = uow.newsletters.get_by_id(nl_id)
        assert nl is not None and nl.status == "draft"

    # Explicit POST publish transitions status to published
    pub = client.post(
        f"/fe-news/publish/{nl_id}",
        data={"csrf_token": admin_csrf},
        follow_redirects=False,
    )
    assert pub.status_code == 303
    with uow:
        nl = uow.newsletters.get_by_id(nl_id)
        assert nl is not None and nl.status == "published"

    # Crawling dashboard and setting save
    crawl_page = client.get("/crawling/")
    assert crawl_page.status_code == 200
    save_setting = client.post(
        "/crawling/save-setting",
        data={"csrf_token": admin_csrf, "timeSchedule": "07:30"},
        follow_redirects=False,
    )
    assert save_setting.status_code == 303
    with uow:
        assert uow.settings.get("timeSchedule") == "07:30"


def test_pinned_featured_category_sort_order_and_delete_protection(
    ws3_client: tuple[TestClient, Settings],
) -> None:
    from app.application.ports.repositories import CategoryInput

    client, _ = ws3_client
    csrf = _login_form(client, "admin_user", "AdminPass!1")

    uow = client.app.state.auth_unit_of_work_factory()
    with uow:
        c1 = uow.categories.create(
            CategoryInput(category="Tiêu điểm", description="Featured", sort_order=1)
        )
        c2 = uow.categories.create(
            CategoryInput(category="Tin tức", description="General", sort_order=2)
        )
        uow.commit()

    # Index page hides delete button for Category 1 (Tiêu điểm), shows it for Category 2
    list_html = client.get("/categories-filter/").text
    assert f"/categories-filter/delete/{c1.id}" not in list_html
    assert f"/categories-filter/delete/{c2.id}" in list_html

    # Direct POST delete against Category 1 is refused
    client.post(
        f"/categories-filter/delete/{c1.id}",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    with uow:
        assert uow.categories.get_by_id(c1.id) is not None

    # Edit page for Category 1 renders disabled Sort Order = 1; submitting sort_order=9 stays 1
    edit1_html = client.get(f"/categories-filter/edit/{c1.id}").text
    assert 'id="sortOrder"' in edit1_html and "disabled" in edit1_html
    client.post(
        f"/categories-filter/edit/{c1.id}",
        data={
            "csrf_token": csrf,
            "category": "Tiêu điểm",
            "description": "Updated desc",
            "sort_order": "9",
        },
        follow_redirects=False,
    )
    with uow:
        refreshed1 = uow.categories.get_by_id(c1.id)
        assert refreshed1 is not None and refreshed1.sort_order == 1

    # Non-featured categories reject sort_order < 2 on edit and enforce >= 2 on create/reorder
    bad_edit2 = client.post(
        f"/categories-filter/edit/{c2.id}",
        data={
            "csrf_token": csrf,
            "category": "Tin tức",
            "description": "General",
            "sort_order": "1",
        },
    )
    assert bad_edit2.status_code == 422

    client.post(
        "/categories-filter/reorder",
        json={
            "categories": [
                {"id": c2.id, "sort_order": 1},
                {"id": c1.id, "sort_order": 2},
            ]
        },
        headers={"X-CSRF-Token": csrf},
    )
    with uow:
        r1 = uow.categories.get_by_id(c1.id)
        r2 = uow.categories.get_by_id(c2.id)
        assert r1 is not None and r1.sort_order == 1
        assert r2 is not None and r2.sort_order >= 2


def test_newsletter_template_temporary_banner_footer_upload(
    ws3_client: tuple[TestClient, Settings],
) -> None:
    import io
    from PIL import Image

    client, _ = ws3_client
    buf = io.BytesIO()
    Image.new("RGB", (760, 180), color=(240, 112, 34)).save(buf, format="PNG")
    valid_png = buf.getvalue()

    # Staff cannot upload temporary newsletter banner/footer
    staff_csrf = _login_form(client, "staff_user", "StaffPass!1")
    staff_upload = client.post(
        "/fe-news/upload-template-image",
        files={"image": ("banner.png", valid_png, "image/png")},
        headers={"X-CSRF-Token": staff_csrf},
        follow_redirects=False,
    )
    assert staff_upload.status_code in {303, 403}

    # Admin without CSRF is rejected
    admin_csrf = _login_form(client, "admin_user", "AdminPass!1")
    no_csrf = client.post(
        "/fe-news/upload-template-image",
        files={"image": ("banner.png", valid_png, "image/png")},
    )
    assert no_csrf.status_code == 403

    # Corrupted image bytes return 400
    bad_upload = client.post(
        "/fe-news/upload-template-image",
        files={"image": ("fake.png", b"not-an-image", "image/png")},
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert bad_upload.status_code == 400

    # Valid temporary banner upload succeeds and is served under /images/newsletters/...
    ok_upload = client.post(
        "/fe-news/upload-template-image",
        files={"image": ("special-banner.png", valid_png, "image/png")},
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert ok_upload.status_code == 200
    temp_url = ok_upload.json()["image_url"]
    assert temp_url.startswith("/images/newsletters/")

    served = client.get(temp_url)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"

    # Newsletter preview renders temporary upload controls alongside default Banner & Footer
    created_nl = client.post(
        "/fe-news/create-by-news-list",
        json={"newsList": []},
        headers={"X-CSRF-Token": admin_csrf},
    )
    nl_id = created_nl.json()["newsletter_id"]
    preview_html = client.get(f"/fe-news/get-template/{nl_id}").text
    assert 'id="uploadTempBanner"' in preview_html
    assert 'id="uploadTempFooter"' in preview_html
    assert 'id="newsletterBannerImg"' in preview_html
    assert 'alt="FE News Banner"' in preview_html
    assert 'id="newsletterFooterImg"' in preview_html
    assert 'alt="FE News Footer"' in preview_html
    assert 'id="aiDisclaimerRow"' in preview_html
    assert 'id="aiDisclaimerText"' in preview_html
    assert 'id="toggleAiDisclaimer"' in preview_html
    assert 'id="inputAiDisclaimerText"' in preview_html
    assert "Nội dung sử dụng AI" in preview_html
    assert 'bgcolor="#eef5e6"' in preview_html
    assert "background-color:#eef5e6" in preview_html
    assert 'execCommand("copy")' in preview_html
    assert 'id="scriptText"' in preview_html
    assert "resolveTrackingUrl" in preview_html
    assert "mso-line-height-rule:exactly" in preview_html
    assert "opacity:0.01" in preview_html
    assert "Publish Newsletter" not in preview_html
    assert f'data-newsletter-id="{nl_id}"' in preview_html
    assert 'data-newsletter-status="draft"' in preview_html

    # AJAX publish triggered by Copy Template returns JSON and transitions status to published
    ajax_pub = client.post(
        f"/fe-news/publish/{nl_id}",
        data={"csrf_token": admin_csrf},
        headers={"Accept": "application/json", "X-CSRF-Token": admin_csrf},
    )
    assert ajax_pub.status_code == 200
    assert ajax_pub.json()["status"] == "published"

    published_preview = client.get(f"/fe-news/get-template/{nl_id}").text
    assert 'data-newsletter-status="published"' in published_preview


def test_news_management_created_by_list_add_and_edit_rules(
    ws3_client: tuple[TestClient, Settings],
) -> None:
    from app.application.ports.repositories import CreateNewsInput

    client, _ = ws3_client
    uow = client.app.state.auth_unit_of_work_factory()
    with uow:
        staff_user = uow.users.get_by_username("staff_user")
        assert staff_user is not None
        manual_item = uow.news.create(
            CreateNewsInput(
                title="Staff Manual Article",
                summary="Short summary",
                content="Manual article body written by staff.",
                status="draft",
                created_type="manual",
                created_by=staff_user.id,
            )
        )
        crawler_item = uow.news.create(
            CreateNewsInput(
                title="Automated Crawler Article",
                summary="Crawled summary",
                content="Crawled article body from source.",
                status="draft",
                created_type="crawler",
                created_by=None,
            )
        )
        uow.commit()

    admin_csrf = _login_form(client, "admin_user", "AdminPass!1")

    # 1. View List: header is "Created By"; crawler -> "Crawler", manual -> creator username
    list_resp = client.get("/news-management/")
    assert list_resp.status_code == 200
    assert ">Created By</th>" in list_resp.text
    assert ">Type</th>" not in list_resp.text
    assert ">Crawler</span>" in list_resp.text
    assert "staff_user" in list_resp.text

    # 2. Add News: Created Type is hidden; created record defaults to manual under admin_user
    add_form = client.get("/news-management/create")
    assert add_form.status_code == 200
    assert 'id="adminCreatedType"' not in add_form.text
    assert 'id="adminCreatedBy"' not in add_form.text

    create_resp = client.post(
        "/news-management/create",
        data={
            "csrf_token": admin_csrf,
            "title": "Admin Added Manual News",
            "summary": "Admin summary",
            "content": "Admin created body.",
            "status": "draft",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    list_after_create = client.get("/news-management/").text
    assert "Admin Added Manual News" in list_after_create
    assert "admin_user" in list_after_create

    # 3. Edit News (Manual): Created Type is disabled with capitalized options + disabled Created By input
    edit_manual = client.get(f"/news-management/edit/{manual_item.id}")
    assert edit_manual.status_code == 200
    assert 'id="adminCreatedType" disabled' in edit_manual.text
    assert ">Manual</option>" in edit_manual.text
    assert ">Crawler</option>" in edit_manual.text
    assert 'id="adminCreatedBy"' in edit_manual.text
    assert 'value="staff_user" disabled' in edit_manual.text

    # 4. Edit News (Crawler): Created Type is disabled (Crawler), no Created By input, and saving keeps crawler type
    edit_crawler = client.get(f"/news-management/edit/{crawler_item.id}")
    assert edit_crawler.status_code == 200
    assert 'id="adminCreatedType" disabled' in edit_crawler.text
    assert 'value="crawler" selected>Crawler</option>' in edit_crawler.text
    assert 'id="adminCreatedBy"' not in edit_crawler.text

    save_crawler = client.post(
        f"/news-management/edit/{crawler_item.id}",
        data={
            "csrf_token": admin_csrf,
            "title": "Automated Crawler Article Updated",
            "summary": "Crawled summary",
            "content": "Crawled article body from source.",
            "status": "approved",
        },
        follow_redirects=False,
    )
    assert save_crawler.status_code == 303
    with uow:
        refreshed_crawler = uow.news.get_by_id(crawler_item.id)
        assert refreshed_crawler is not None
        assert refreshed_crawler.created_type == "crawler"
