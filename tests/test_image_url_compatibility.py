from __future__ import annotations

import pytest

from app.presentation.web.image_urls import DEFAULT_IMAGE_URL, safe_image_url


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        123123,
        "123123",
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "//attacker.example/image.png",
        "https:///missing-host.png",
        "https://a b/image.png",
        "https://example..org/image.png",
        "https://-invalid.org/image.png",
        "https://user:secret@example.com/image.png",
        "https://example.com:99999/image.png",
        "/images/%2e%2e/private.png",
    ],
)
def test_invalid_or_missing_image_reference_uses_placeholder(value: object) -> None:
    assert safe_image_url(value) == DEFAULT_IMAGE_URL


@pytest.mark.parametrize(
    "value",
    [
        "https://example.org/image.jpg?size=large",
        "http://example.org/image.jpg",
        "/images/local-image.jpg",
        "/uploads/news/image.jpg",
    ],
)
def test_supported_legacy_and_remote_urls_are_preserved(value: str) -> None:
    assert safe_image_url(value) == value


def test_dashboard_uses_shared_image_placeholder_and_error_fallback(client) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert f'src="{DEFAULT_IMAGE_URL}"' in response.text
    assert f'data-image-fallback="{DEFAULT_IMAGE_URL}"' in response.text
    assert "/static/js/image-fallback.js" in response.text

    script = client.get("/static/js/image-fallback.js")
    assert script.status_code == 200
    assert 'document.addEventListener("error"' in script.text
    assert 'image.src = fallback' in script.text
