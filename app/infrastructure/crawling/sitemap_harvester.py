"""Sitemap-based article discovery.

Walks a sitemap index (or a single sitemap) with a browser-like User-Agent,
extracts every ``<url>`` entry, parses ``<lastmod>`` into a naive VN-TZ
datetime, and returns entries whose lastmod lands inside ``[window_start,
window_end]``. Entries without a parseable lastmod are surfaced separately
so callers can either include them (unresolved bucket) or skip them.

Rationale: WordPress sites like fschool.fpt.edu.vn expose the full archive
via ``/sitemap.xml`` — thousands of URLs, each with a per-post lastmod. That
is the correct discovery channel for historical / year-scoped sweeps.
Listing-page pagination alone tops out around 10-20 pages of "latest news"
and is unusable for a 2025 archive walk.

lastmod is technically the modification date, not the publication date. For
pre-filter purposes that's fine — an article whose lastmod is 2025-XX-XX
was almost certainly published in 2025 or earlier, so the window filter
still yields the right superset. Downstream classification uses the actual
printed publish date on the article page, so an old article revised in
2025 is correctly discarded by the classifier.
"""

from __future__ import annotations

import gzip
import io
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional
from xml.etree import ElementTree as ET


_VN_TZ = timezone(timedelta(hours=7))

_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36 (fschool-newsbot; +respect-robots)"
    ),
    "Accept": "application/xml, text/xml, */*",
}

# Strip xmlns so ElementTree doesn't force us to write {ns}url everywhere.
_NS_ATTR = re.compile(r"""\s(?:xmlns(?::\w+)?|\w+:\w+)=(?:"[^"]*"|'[^']*')""")
_NS_TAG = re.compile(r"""(</?)[A-Za-z][\w.-]*:""")


@dataclass
class SitemapEntry:
    url: str
    lastmod_iso: str = ""             # raw string from <lastmod>
    lastmod_vn: Optional[datetime] = None   # naive VN-TZ datetime
    source_sitemap: str = ""          # which sub-sitemap produced this URL


@dataclass
class SitemapDiscoveryResult:
    in_window: list[SitemapEntry] = field(default_factory=list)
    undated: list[SitemapEntry] = field(default_factory=list)
    out_of_window: int = 0
    total_urls: int = 0
    walked_sitemaps: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)   # (url, message)


class SitemapFetchError(RuntimeError):
    pass


FetcherFn = "callable[[str], bytes]"   # (url) -> raw bytes; raises on error


def _fetch_bytes_urllib(url: str, timeout: int = 30, max_retries: int = 2) -> bytes:
    """Default fetcher: urllib GET with retries + gzip transparency.

    Raises SitemapFetchError on definitive failure. Callers can pass a
    browser-backed fetcher instead when a host serves Cloudflare 403s to
    non-browser UAs.
    """
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            req = urllib.request.Request(url, headers=_FETCH_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if url.endswith(".gz") or resp.headers.get("Content-Encoding") == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except OSError:
                        pass
                return raw
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as e:
            last_err = e
            if attempt >= max_retries:
                break
            time.sleep(1.0 + attempt * 1.5)
        except Exception as e:  # noqa: BLE001
            last_err = e
            break
    raise SitemapFetchError(f"{url} — {last_err}")


def _fetch_bytes(
    url: str,
    fetcher: Optional[FetcherFn] = None,
    timeout: int = 30,
    max_retries: int = 2,
) -> bytes:
    """Dispatch to a caller-supplied fetcher, or fall back to urllib."""
    if fetcher is None:
        return _fetch_bytes_urllib(url, timeout=timeout, max_retries=max_retries)
    try:
        raw = fetcher(url)
    except SitemapFetchError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SitemapFetchError(f"{url} — {exc}") from exc
    if url.endswith(".gz"):
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw


_ROBOTS_SM_RE = re.compile(r"^\s*sitemap\s*:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_COMMON_SITEMAP_PATHS: tuple[str, ...] = (
    "/sitemap_index.xml",
    "/sitemap.xml",
    "/wp-sitemap.xml",
    "/post-sitemap.xml",
    "/news-sitemap.xml",
)

# Child sitemaps that expose landing/hub pages, not real articles. WordPress
# generates page-sitemap.xml for /about, /contact, /cap-tieu-hoc-style hubs;
# category/tag/author sitemaps are index pages, not news items. Skipping them
# during index expansion avoids classifying static pages as fresh news whenever
# staff edits bump their <lastmod>.
_SITEMAP_CHILD_SKIP_PATTERNS: tuple[str, ...] = (
    "page-sitemap",
    "category-sitemap",
    "tag-sitemap",
    "author-sitemap",
    "wp-sitemap-users",
    "wp-sitemap-taxonomies",
)


def _should_skip_child_sitemap(url: str) -> bool:
    u = url.lower()
    return any(pat in u for pat in _SITEMAP_CHILD_SKIP_PATTERNS)


def _host_root(url: str) -> str:
    """Return ``scheme://host`` for ``url`` (no trailing slash)."""
    from urllib.parse import urlsplit
    p = urlsplit(url)
    if not p.scheme or not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc}"


def autodetect_sitemap_urls(
    listing_url: str,
    fetcher: Optional[FetcherFn] = None,
    verbose: bool = False,
) -> list[str]:
    """Return a best-effort list of sitemap URLs for the host owning ``listing_url``.

    Order:
      1. ``Sitemap:`` directives in robots.txt (canonical).
      2. Common fallback paths on the host root.

    Non-XML responses are dropped. Duplicates are removed while preserving
    order.
    """
    root = _host_root(listing_url)
    if not root:
        return []
    candidates: list[str] = []
    # 1. robots.txt
    try:
        robots_bytes = _fetch_bytes(f"{root}/robots.txt", fetcher=fetcher, timeout=10, max_retries=1)
        robots_text = robots_bytes.decode("utf-8", errors="replace")
        for m in _ROBOTS_SM_RE.finditer(robots_text):
            candidates.append(m.group(1).strip())
    except SitemapFetchError as e:
        if verbose:
            print(f"[Sitemap] robots.txt unreachable at {root}: {e}")
    # 2. common paths
    for p in _COMMON_SITEMAP_PATHS:
        candidates.append(f"{root}{p}")

    # Dedup preserve-order, then probe each for a real XML sitemap response.
    seen: set[str] = set()
    ordered: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            ordered.append(c)

    valid: list[str] = []
    for cand in ordered:
        try:
            raw = _fetch_bytes(cand, fetcher=fetcher, timeout=10, max_retries=1)
        except SitemapFetchError:
            continue
        head = raw[:600].lstrip().lower()
        if b"<sitemapindex" in head or b"<urlset" in head:
            valid.append(cand)
        elif verbose:
            print(f"[Sitemap] {cand} responded but is not XML sitemap (skipped)")
    if verbose:
        print(f"[Sitemap] autodetect for {root}: {valid or 'none found'}")
    return valid


def _parse_lastmod(text: str) -> Optional[datetime]:
    """Convert a sitemap <lastmod> string to a naive VN-TZ datetime.

    Accepts:
      - ``2025-07-04T09:30:00+07:00``
      - ``2025-07-04T02:30:00Z``
      - ``2025-07-04`` (date only → 00:00 VN)
    """
    if not text:
        return None
    s = text.strip().replace("Z", "+00:00")
    try:
        # Date-only
        if len(s) == 10 and s[4] == "-":
            d = datetime.strptime(s, "%Y-%m-%d")
            return d   # already naive; treat as VN local midnight
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt   # assume VN local
        return dt.astimezone(_VN_TZ).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def _strip_namespaces(xml_bytes: bytes) -> str:
    """Strip xmlns declarations, namespaced attributes (xsi:*, xhtml:*, etc.)
    and namespaced tag prefixes (image:image → image) so ElementTree tags are
    plain 'url', 'loc', ... Otherwise sitemaps that embed schema.org / image /
    video / news extensions raise ``unbound prefix``.
    """
    text = xml_bytes.decode("utf-8", errors="replace")
    text = _NS_ATTR.sub("", text)
    text = _NS_TAG.sub(r"\1", text)
    return text


def _iter_child_locs(root: ET.Element, wrapper_tag: str) -> Iterable[ET.Element]:
    """Yield <loc> under each ``wrapper_tag`` (either 'sitemap' or 'url')."""
    for wrap in root.findall(wrapper_tag):
        yield wrap


def _looks_like_index(root: ET.Element) -> bool:
    return root.tag.endswith("sitemapindex") or root.find("sitemap") is not None


def discover_from_sitemap(
    sitemap_url: str,
    window_start: Optional[datetime] = None,
    window_end: Optional[datetime] = None,
    max_urls: Optional[int] = None,
    max_child_sitemaps: int = 50,
    url_filter=None,          # callable(url) -> bool
    verbose: bool = False,
    fetcher: Optional[FetcherFn] = None,
) -> SitemapDiscoveryResult:
    """Walk ``sitemap_url``; if it is an index, recurse into every child.

    Filters entries by lastmod against [window_start, window_end] (both
    optional). Entries without a parseable lastmod land in ``undated`` — the
    caller decides whether to include them.
    """
    result = SitemapDiscoveryResult()
    visited: set[str] = set()
    queue: list[str] = [sitemap_url]

    while queue and len(result.walked_sitemaps) < max_child_sitemaps:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)
        try:
            raw = _fetch_bytes(current, fetcher=fetcher)
        except SitemapFetchError as e:
            result.errors.append((current, str(e)))
            if verbose:
                print(f"[Sitemap] fetch failed: {current} — {e}")
            continue

        result.walked_sitemaps.append(current)
        cleaned = _strip_namespaces(raw)
        try:
            root = ET.fromstring(cleaned)
        except ET.ParseError as e:
            result.errors.append((current, f"parse: {e}"))
            if verbose:
                print(f"[Sitemap] parse failed: {current} — {e}")
            continue

        if _looks_like_index(root):
            child_count = 0
            skipped_count = 0
            for sm in _iter_child_locs(root, "sitemap"):
                loc_el = sm.find("loc")
                if loc_el is None or not (loc_el.text or "").strip():
                    continue
                child_url = loc_el.text.strip()
                if _should_skip_child_sitemap(child_url):
                    skipped_count += 1
                    if verbose:
                        print(f"[Sitemap] skip landing/hub child: {child_url}")
                    continue
                if child_url not in visited:
                    queue.append(child_url)
                    child_count += 1
            if verbose:
                print(f"[Sitemap] index {current}: enqueued {child_count} child sitemaps, skipped {skipped_count} landing/hub")
            continue

        page_urls = 0
        page_kept = 0
        page_out = 0
        page_undated = 0
        for url_el in root.findall("url"):
            loc_el = url_el.find("loc")
            if loc_el is None or not (loc_el.text or "").strip():
                continue
            url = loc_el.text.strip()
            result.total_urls += 1
            page_urls += 1

            if url_filter is not None and not url_filter(url):
                continue

            lastmod_el = url_el.find("lastmod")
            lastmod_raw = (lastmod_el.text or "").strip() if lastmod_el is not None else ""
            lastmod_vn = _parse_lastmod(lastmod_raw)
            entry = SitemapEntry(
                url=url,
                lastmod_iso=lastmod_raw,
                lastmod_vn=lastmod_vn,
                source_sitemap=current,
            )

            if lastmod_vn is None:
                result.undated.append(entry)
                page_undated += 1
                continue

            if window_start is not None and lastmod_vn < window_start:
                result.out_of_window += 1
                page_out += 1
                continue
            if window_end is not None and lastmod_vn > window_end:
                result.out_of_window += 1
                page_out += 1
                continue

            result.in_window.append(entry)
            page_kept += 1

            if max_urls is not None and len(result.in_window) >= max_urls:
                if verbose:
                    print(f"[Sitemap] max_urls={max_urls} reached — stopping walk.")
                queue.clear()
                break

        if verbose:
            print(
                f"[Sitemap] {current}: urls={page_urls} kept={page_kept} "
                f"out_of_window={page_out} undated={page_undated}"
            )

    return result


def discover_from_sitemaps(
    sitemap_urls: list[str],
    window_start: Optional[datetime] = None,
    window_end: Optional[datetime] = None,
    max_urls: Optional[int] = None,
    max_child_sitemaps: int = 50,
    url_filter=None,
    verbose: bool = False,
    fetcher: Optional[FetcherFn] = None,
) -> SitemapDiscoveryResult:
    """Walk multiple sitemap URLs and merge into one result.

    Useful when ``autodetect_sitemap_urls`` returned several candidates and
    the caller wants the union. URLs are deduped by ``.url`` across the merge
    so a sitemap index that happens to re-list children of another index
    doesn't inflate counts.
    """
    merged = SitemapDiscoveryResult()
    seen: set[str] = set()
    remaining = max_urls
    for sm in sitemap_urls:
        r = discover_from_sitemap(
            sm,
            window_start=window_start, window_end=window_end,
            max_urls=remaining, max_child_sitemaps=max_child_sitemaps,
            url_filter=url_filter, verbose=verbose, fetcher=fetcher,
        )
        merged.walked_sitemaps.extend(r.walked_sitemaps)
        merged.errors.extend(r.errors)
        merged.out_of_window += r.out_of_window
        merged.total_urls += r.total_urls
        for e in r.in_window:
            if e.url in seen:
                continue
            seen.add(e.url)
            merged.in_window.append(e)
            if max_urls is not None and len(merged.in_window) >= max_urls:
                return merged
        for e in r.undated:
            if e.url in seen:
                continue
            seen.add(e.url)
            merged.undated.append(e)
        if max_urls is not None:
            remaining = max_urls - len(merged.in_window)
            if remaining <= 0:
                break
    return merged
