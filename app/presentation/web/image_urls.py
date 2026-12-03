"""Safe rendering rules for legacy and remote image references."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote, urlsplit

DEFAULT_IMAGE_URL = "/static/images/fe_new_default.png"
_HOST_LABEL = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")


def safe_image_url(value: object) -> str:
    """Return a renderable HTTP(S) or safe root-relative image URL.

    This function never fetches a remote URL. Browser load failures are handled
    by the shared image fallback script to avoid server-side request forgery.
    """
    if not isinstance(value, str):
        return DEFAULT_IMAGE_URL
    candidate = value.strip()
    if not candidate or len(candidate) > 4096:
        return DEFAULT_IMAGE_URL
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in candidate):
        return DEFAULT_IMAGE_URL
    if "\\" in candidate:
        return DEFAULT_IMAGE_URL

    try:
        parsed = urlsplit(candidate)
        if candidate.startswith("/"):
            if candidate.startswith("//") or parsed.scheme or parsed.netloc:
                return DEFAULT_IMAGE_URL
            decoded_path = unquote(parsed.path)
            if any(segment in {".", ".."} for segment in decoded_path.split("/")):
                return DEFAULT_IMAGE_URL
            return candidate

        if parsed.scheme.lower() not in {"http", "https"}:
            return DEFAULT_IMAGE_URL
        if not parsed.netloc or not parsed.hostname or parsed.username or parsed.password:
            return DEFAULT_IMAGE_URL
        if any(character.isspace() for character in parsed.netloc):
            return DEFAULT_IMAGE_URL
        host = parsed.hostname
        if ":" in host:
            ipaddress.IPv6Address(host)
        else:
            ascii_host = host.encode("idna").decode("ascii").rstrip(".")
            labels = ascii_host.split(".")
            if len(ascii_host) > 253 or not labels or not all(
                _HOST_LABEL.fullmatch(label) for label in labels
            ):
                return DEFAULT_IMAGE_URL
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            return DEFAULT_IMAGE_URL
    except (UnicodeError, ValueError):
        return DEFAULT_IMAGE_URL

    return candidate
