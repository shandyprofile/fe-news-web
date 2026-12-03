"""Conservative URL normalization for cross-batch and DB ``source_url`` deduplication."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAM_PREFIXES: tuple[str, ...] = ("utm_", "mc_")
_TRACKING_PARAM_EXACT: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "igshid",
        "msclkid",
        "yclid",
        "_ga",
        "ref",
        "ref_src",
        "ref_url",
        "spm",
        "share",
    }
)


def _is_tracking_param(name: str) -> bool:
    lowered = name.lower()
    if lowered in _TRACKING_PARAM_EXACT:
        return True
    return any(lowered.startswith(prefix) for prefix in _TRACKING_PARAM_PREFIXES)


def normalize_source_url(url: str | None) -> str | None:
    """Normalize HTTP(S) URLs for deduplication while preserving article identity.

    Rules:
    - Lowercase scheme and hostname.
    - Strip default ports (:80 for http, :443 for https).
    - Strip URL fragments (#...).
    - Remove known tracking parameters (utm_*, mc_*, fbclid, gclid, etc.).
    - Preserve meaningful query parameters (e.g. ?id=123, ?p=45, ?page=2).
    - Normalize trailing slashes on non-root paths (/post/ -> /post, root -> /).
    - Preserve non-HTTP(S) or schemeless strings stripped without discarding them.
    """
    if url is None:
        return None
    stripped = url.strip()
    if not stripped:
        return None
    if "://" not in stripped:
        return stripped

    try:
        parts = urlsplit(stripped)
    except ValueError:
        return stripped

    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return stripped

    hostname = (parts.hostname or "").lower()
    if not hostname:
        return stripped

    port = parts.port
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = hostname
    else:
        netloc = f"{hostname}:{port}"

    if ":" in hostname and not hostname.startswith("["):
        netloc = f"[{hostname}]" if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443) else f"[{hostname}]:{port}"

    path = parts.path.rstrip("/") or "/"
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    query = urlencode(query_pairs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))
