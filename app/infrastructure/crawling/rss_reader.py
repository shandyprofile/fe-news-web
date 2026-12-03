"""
RSS Feed reader for the pipeline.
Fetches and parses RSS/Atom feeds, returning article metadata.
"""
import base64
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Optional

import feedparser

_VN_TZ = timezone(timedelta(hours=7))

# Skip patterns for Facebook URLs that can't be opened in browser automation
_FB_SKIP_PATTERNS = [
    "facebook.com/reel/",
    "facebook.com/watch/",
    "facebook.com/photo/",
]

_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}


def _fetch_raw(url: str, timeout: int = 15) -> bytes:
    """Fetch URL bytes with a browser-like User-Agent."""
    req = urllib.request.Request(url, headers=_FETCH_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _is_skippable(url: str) -> bool:
    """Return True if the URL should be skipped (Reels, Videos, Photos)."""
    lowered = url.lower()
    return any(pattern in lowered for pattern in _FB_SKIP_PATTERNS)


def _parse_date(entry) -> Optional[date]:
    """Try to extract a date from an RSS entry. Returns None if not parseable."""
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if parsed:
        try:
            return date(parsed.tm_year, parsed.tm_mon, parsed.tm_mday)
        except Exception:
            pass
    return None


def _parse_datetime_vn(entry) -> Optional[datetime]:
    """Extract naive VN-TZ datetime from a feed entry. None if not parseable.

    ``published_parsed`` and ``updated_parsed`` from feedparser are always in
    UTC (a struct_time in UTC). We shift into VN (UTC+7) and return naive so
    it can be compared with the pipeline's naive VN-TZ window.
    """
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if not parsed:
        return None
    try:
        utc_dt = datetime(
            parsed.tm_year, parsed.tm_mon, parsed.tm_mday,
            parsed.tm_hour, parsed.tm_min, parsed.tm_sec,
            tzinfo=timezone.utc,
        )
        return utc_dt.astimezone(_VN_TZ).replace(tzinfo=None)
    except (ValueError, AttributeError):
        return None


class _DescriptionParser(HTMLParser):
    """Minimal HTML parser that strips tags and collects <img src> URLs."""

    def __init__(self):
        super().__init__()
        self.text_parts: list[str] = []
        self.image_urls: list[str] = []

    def handle_data(self, data: str):
        stripped = data.strip()
        if stripped:
            self.text_parts.append(stripped)

    def handle_starttag(self, tag: str, attrs):
        if tag == "img":
            for name, value in attrs:
                if name == "src" and value:
                    self.image_urls.append(value)


def extract_description_content(html: str) -> dict:
    """Parse RSS description HTML into plain text and image URLs.

    Args:
        html: Raw HTML string from RSS <description> or <summary> field.

    Returns:
        dict with keys:
            "text"       – plain text with tags stripped
            "image_urls" – list of <img src="..."> values found
    """
    parser = _DescriptionParser()
    try:
        parser.feed(html or "")
    except Exception:
        pass
    return {
        "text": " ".join(parser.text_parts),
        "image_urls": parser.image_urls,
    }


_EXT_TO_MIME: dict[str, str] = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "svg": "image/svg+xml",
    "bmp": "image/bmp",
}


def download_image_as_b64(url: str, timeout: int = 10) -> Optional[tuple[str, str]]:
    """Download an image URL and return (base64 string, mime_type), or None on failure.

    Args:
        url: The image URL to download.
        timeout: Request timeout in seconds.

    Returns:
        Tuple of (base64-encoded image bytes as str, MIME type), or None if download fails.
    """
    try:
        req = urllib.request.Request(url, headers=_FETCH_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "") or ""
            raw = resp.read()
        # Normalize MIME type (strip charset/boundary suffix)
        mime = content_type.split(";")[0].strip().lower()
        if not mime.startswith("image/"):
            # Fallback: guess from URL extension
            ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
            mime = _EXT_TO_MIME.get(ext, "image/jpeg")
        return base64.b64encode(raw).decode("utf-8"), mime
    except Exception as e:
        print(f"[RSS] Image download failed ({url[:80]}): {e}")
        return None


class RSSFetchError(ValueError):
    """Raised when an RSS feed cannot be downloaded or parsed."""


def fetch_rss_feed(
    url: str,
    max_items: int = 20,
    window_start: Optional[datetime] = None,
    window_end: Optional[datetime] = None,
    *,
    today_only: bool = False,
    keep_undated: bool = True,
    verbose: bool = True,
) -> list[dict]:
    """
    Fetch and parse an RSS/Atom feed URL.

    Args:
        url: The RSS/Atom feed URL to fetch.
        max_items: Maximum number of articles to return (after filtering).
        window_start: Inclusive lower bound for entry publish datetime (VN TZ,
            naive). If None → no lower bound.
        window_end: Inclusive upper bound (VN TZ, naive). If None → no upper
            bound.
        today_only: Legacy — if True, restrict to today (VN local). Ignored
            when ``window_start`` or ``window_end`` is provided.
        keep_undated: If True, entries without a parseable pub date are kept
            (RSS feeds often omit dates). If False, they are dropped.
        verbose: Print per-feed diagnostics (fetched/skipped/out-of-window).

    Returns:
        List of dicts with keys: title, url, description, pub_date, pub_dt_iso.

    Raises:
        RSSFetchError: HTTP failure, unreachable host, non-XML content that
            feedparser cannot recover from.
    """
    try:
        raw_content = _fetch_raw(url)
    except urllib.error.HTTPError as e:
        raise RSSFetchError(
            f"HTTP {e.code} while downloading RSS feed: {url} — {e.reason}"
        ) from e
    except urllib.error.URLError as e:
        raise RSSFetchError(
            f"Network error while downloading RSS feed: {url} — {e.reason}"
        ) from e
    except Exception as e:
        raise RSSFetchError(f"Failed to download RSS feed: {url} — {e}") from e

    feed = feedparser.parse(raw_content)

    if feed.bozo and not feed.entries:
        raise RSSFetchError(
            f"Failed to parse RSS feed content from: {url} — {feed.bozo_exception}"
        )

    if feed.bozo and verbose:
        print(
            f"[RSS] Warning: minor XML issues but {len(feed.entries)} entries "
            f"parsed ({feed.bozo_exception})"
        )

    total = len(feed.entries)
    skipped_fb = 0
    skipped_window = 0
    skipped_undated = 0
    articles = []

    for entry in feed.entries:
        entry_url = getattr(entry, "link", None) or ""
        entry_title = getattr(entry, "title", entry_url)
        entry_summary = getattr(entry, "summary", "")
        entry_dt = _parse_datetime_vn(entry)
        entry_date = _parse_date(entry)
        pub_date_str = str(entry_date) if entry_date else ""
        pub_dt_iso = entry_dt.isoformat(timespec="seconds") if entry_dt else ""

        if _is_skippable(entry_url):
            skipped_fb += 1
            continue

        window_active = window_start is not None or window_end is not None
        if window_active:
            if entry_dt is None:
                if not keep_undated:
                    skipped_undated += 1
                    continue
            else:
                if window_start is not None and entry_dt < window_start:
                    skipped_window += 1
                    continue
                if window_end is not None and entry_dt > window_end:
                    skipped_window += 1
                    continue
        elif today_only:
            today = datetime.now(_VN_TZ).date()
            if entry_date is None:
                if not keep_undated:
                    skipped_undated += 1
                    continue
            elif entry_date != today:
                skipped_window += 1
                continue

        articles.append({
            "title": entry_title,
            "url": entry_url,
            "description": entry_summary,
            "pub_date": pub_date_str,
            "pub_dt_iso": pub_dt_iso,
        })

        if len(articles) >= max_items:
            break

    if verbose:
        print(
            f"[RSS] {url[:80]} — total={total} kept={len(articles)} "
            f"skipped_fb_media={skipped_fb} skipped_out_of_window={skipped_window} "
            f"skipped_undated={skipped_undated}"
        )

    return articles
