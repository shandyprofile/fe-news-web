"""URL normalization + canonical-URL utilities shared across the pipeline.

Normalization goals (deduplicating without collapsing distinct articles):
- lowercase scheme + host
- strip fragments (``#anchor``)
- drop tracking params: ``utm_*``, ``fbclid``, ``gclid``, ``mc_*``, ``ref``,
  ``ref_src``, ``igshid``, ``msclkid``, ``yclid``, ``_ga``
- preserve remaining query params (paginated pages, article IDs, etc.)
- collapse duplicate trailing slashes, but keep exactly one trailing slash
  if the original had one (WordPress permalinks require it)

The function is deliberately conservative — it never touches the path so two
articles that differ only by URL slug always stay distinct.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_TRACKING_PARAM_PREFIXES: tuple[str, ...] = ("utm_", "mc_")
_TRACKING_PARAM_EXACT: frozenset[str] = frozenset({
    "fbclid",
    "gclid",
    "igshid",
    "msclkid",
    "yclid",
    "_ga",
    "ref",
    "ref_src",
    "ref_url",
    "source",
    "share",
    "spm",
})


def _is_tracking_param(name: str) -> bool:
    lowered = name.lower()
    if lowered in _TRACKING_PARAM_EXACT:
        return True
    return any(lowered.startswith(p) for p in _TRACKING_PARAM_PREFIXES)


def normalize_url(url: str) -> str:
    """Return a normalized form of ``url`` safe for cross-run deduplication.

    Empty / non-http inputs pass through unchanged so callers can still see
    the original string in error paths.
    """
    if not url or not isinstance(url, str):
        return url or ""
    stripped = url.strip()
    if not stripped:
        return ""
    if "://" not in stripped:
        return stripped
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return stripped

    scheme = (parts.scheme or "").lower()
    netloc = (parts.netloc or "").lower()
    path = parts.path or ""

    if not scheme.startswith("http"):
        # ftp:, mailto:, javascript:, ... — leave alone.
        return stripped

    # Preserve exactly-one-trailing-slash if the original had a trailing slash.
    if path.endswith("/") and len(path) > 1:
        stripped_path = path.rstrip("/")
        path = stripped_path + "/"

    query_pairs = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    query = urlencode(query_pairs, doseq=True)

    # Drop fragment entirely — anchors on news pages are always navigation.
    return urlunsplit((scheme, netloc, path, query, ""))


def dedup_urls(urls: list[str]) -> list[str]:
    """Deduplicate a URL list while preserving input order using normalize_url."""
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        n = normalize_url(u)
        if not n or n in seen:
            continue
        seen.add(n)
        out.append(u)
    return out


def canonicalize_pair(url: str, canonical: str | None) -> str:
    """Prefer an explicit ``<link rel='canonical'>`` when present and same-host.

    Different-host canonicals are rejected — that's usually a syndication
    footer pointing at a different site, not the real canonical.
    """
    if not canonical:
        return normalize_url(url)
    try:
        src_host = urlsplit(url).netloc.lower()
        can_host = urlsplit(canonical).netloc.lower()
    except ValueError:
        return normalize_url(url)
    if src_host and can_host and src_host != can_host:
        return normalize_url(url)
    return normalize_url(canonical)
