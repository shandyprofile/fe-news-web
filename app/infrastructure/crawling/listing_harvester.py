"""
Listing harvester: extract all article URLs from a listing page,
then open them in parallel tabs (one shared browser context) and
capture a screenshot of each.

Replaces the old GUI-agent flow that visually navigated a listing
one click at a time. Here we open every candidate article in one
shot and screenshot it; downstream classification (topic + date)
decides which articles survive into summarization.
"""

import asyncio
import base64
import concurrent.futures
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

from app.ai.crawl_errors import CrawlCancelledError


ARTICLE_PATH_HINTS = (
    '/tin-tuc-poly/', '/tin-sinh-vien/', '/tin-tuc/', '/tin-hot/',
    '/tuyen-dung/', '/news/', '/article/',
)

NON_ARTICLE_PATH_HINTS = (
    '/page/', '/category/', '/categories/', '/tag/', '/tags/',
    '/author/', '/lien-he', '/contact', '/search',
    '/feed', '/rss', '/sitemap',
)

# NOTE: there is deliberately NO hardcoded hub/static slug list here.
# URL filters are only a cheap generic pre-filter; the authoritative
# article-vs-listing/menu/static verdict comes from the vision LLM at
# classification time (``is_article`` in the classification JSON), which
# generalizes to any site. Junk that slips through costs one classification
# call ever (the seen-links cache absorbs repeats).


def is_article_url(href: str, extra_hints: tuple[str, ...] = ()) -> bool:
    """True if ``href`` looks like an individual article (not nav/category/etc.).

    ``extra_hints`` lets a source declare additional article path prefixes
    (e.g. ``/thong-bao/``) via ``article_path_hints`` in ``sources.json``.
    """
    if not href:
        return False
    lowered = href.lower()
    if any(bad in lowered for bad in NON_ARTICLE_PATH_HINTS):
        return False
    for hint in ARTICLE_PATH_HINTS + tuple(extra_hints):
        idx = lowered.find(hint)
        if idx == -1:
            continue
        tail = lowered[idx + len(hint):].strip('/').split('?')[0].split('#')[0]
        if not tail:
            continue
        return True
    return False


def is_fpt_root_slug_article(href: str, host_suffix: str = "fschool.fpt.edu.vn") -> bool:
    """Match FPT-School root-slug articles like
    ``https://fschool.fpt.edu.vn/some-long-slug/``.

    These live at the site root (no /news/ prefix) and are the actual news
    pieces on the fschool site. Heuristic: single-segment path, hyphenated,
    length >= 15 chars, not a known hub slug, host matches the suffix.
    """
    if not href:
        return False
    lowered = href.lower()
    if host_suffix not in lowered:
        return False
    if any(bad in lowered for bad in NON_ARTICLE_PATH_HINTS):
        return False
    from urllib.parse import urlparse
    try:
        p = urlparse(href)
    except ValueError:
        return False
    path = (p.path or "").strip("/")
    if not path or "/" in path:
        return False
    if len(path) < 15 or "-" not in path:
        return False
    return True


def _build_page_urls(
    listing_url: str,
    pagination_pattern: Optional[str],
    max_pages: int,
) -> list[str]:
    """Build ordered list of page URLs [page1, page2, ..., pageN].

    If pattern is None, default to WordPress-style ``<base>/page/{n}/``:
    page 1 = listing_url as-is, page 2+ = ``<listing_url>/page/{n}/``.
    Trailing slash preserved.
    """
    urls = [listing_url]
    if max_pages <= 1:
        return urls
    if pagination_pattern:
        # Explicit template — page 1 uses listing_url, page 2+ uses pattern
        for n in range(2, max_pages + 1):
            urls.append(pagination_pattern.format(n=n))
    else:
        # WordPress fallback
        base = listing_url.rstrip("/")
        for n in range(2, max_pages + 1):
            urls.append(f"{base}/page/{n}/")
    return urls


async def _extract_dom_datetime(page) -> str:
    """Best-effort ISO datetime from article DOM.

    Priority:
      1. <meta property="article:published_time" content="...">
      2. <meta itemprop="datePublished" content="...">
      3. <time datetime="..."> under article/main
      4. JSON-LD @type NewsArticle datePublished

    Returns ISO8601 string, or "" if nothing found.
    """
    js = """
    () => {
      const meta1 = document.querySelector('meta[property="article:published_time"]');
      if (meta1 && meta1.content) return meta1.content.trim();
      const meta2 = document.querySelector('meta[itemprop="datePublished"], meta[name="datePublished"], meta[name="pubdate"]');
      if (meta2 && meta2.content) return meta2.content.trim();
      const timeEl = document.querySelector('article time[datetime], main time[datetime], time[datetime][pubdate], time[datetime]');
      if (timeEl) {
        const dt = timeEl.getAttribute('datetime');
        if (dt) return dt.trim();
      }
      const scripts = document.querySelectorAll('script[type="application/ld+json"]');
      for (const s of scripts) {
        try {
          const parsed = JSON.parse(s.textContent);
          const arr = Array.isArray(parsed) ? parsed : [parsed];
          for (const obj of arr) {
            if (!obj) continue;
            const graph = obj['@graph'] || [obj];
            for (const g of graph) {
              if (g && (g.datePublished || g.dateCreated)) {
                return (g.datePublished || g.dateCreated).trim();
              }
            }
          }
        } catch (e) {}
      }
      return "";
    }
    """
    try:
        return (await page.evaluate(js)) or ""
    except Exception:
        return ""


@dataclass
class ArticleShot:
    url: str
    title: str             # link text from listing (best-effort label)
    screenshot_path: str
    screenshot_b64: str    # data URI for direct LLM consumption
    ok: bool
    error: str = ""
    dom_publish_dt_iso: str = ""   # ISO datetime pulled from <time datetime="..."> etc.


@dataclass
class ArticleImages:
    url: str
    paths: list[str] = field(default_factory=list)   # local file paths
    sources: list[str] = field(default_factory=list) # original image URLs
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.paths) and not self.error


# --- Image extraction helpers ---------------------------------------------

_IMG_EXT_RE = re.compile(r"\.(jpe?g|png|webp|gif|bmp|tiff?)(\?.*)?$", re.IGNORECASE)
_BAD_TOKENS = (
    "logo", "icon", "avatar", "emoji", "sprite", "favicon",
    "placeholder", "spinner", "pixel", "1x1", "spacer", "blank",
    "loading", "lazy", "dummy",
)
_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/pjpeg": ".jpg",
    "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
    "image/bmp": ".bmp", "image/tiff": ".tif", "image/svg+xml": ".svg",
}


def _looks_decorative(src: str) -> bool:
    """Heuristic: drop URLs whose path screams 'logo/icon/spacer'."""
    if not src:
        return True
    s = src.lower()
    return any(tok in s for tok in _BAD_TOKENS)


def _ext_from_src(src: str, content_type: str = "") -> str:
    """Pick a sane file extension. Prefer URL hint, fall back to content-type."""
    if content_type:
        ct = content_type.split(";", 1)[0].strip().lower()
        if ct in _CONTENT_TYPE_EXT:
            return _CONTENT_TYPE_EXT[ct]
    m = _IMG_EXT_RE.search(urlparse(src).path)
    if m:
        ext = "." + m.group(1).lower()
        return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


class ListingHarvester:
    """
    Single-browser-context harvester. Owns its own event loop in a worker
    thread so callers may invoke ``extract_links`` / ``capture_all`` from
    sync code or another running loop.

    Concurrency is bounded by ``max_tabs`` (default 5) via an asyncio
    semaphore — one shared Chromium context, N pages in flight at once.
    """

    def __init__(
        self,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        headless: bool = True,
        max_tabs: int = 5,
        wait_sec: float = 5.0,
        screenshot_dir: str = "./tmp/outputs/screenshots",
        capture_height: int = 1600,
        image_dir: str = "./tmp/outputs/images",
        images_per_article: int = 2,
        min_image_dim: int = 200,
        cancel_event: Optional[threading.Event] = None,
    ):
        self.viewport_width = viewport_width
        self.viewport_height = viewport_height
        self.image_dir = Path(image_dir)
        self.image_dir.mkdir(parents=True, exist_ok=True)
        self.images_per_article = images_per_article
        self.min_image_dim = min_image_dim
        # Use a taller capture viewport when screenshotting articles so the
        # publish date (typically ~600–1500px below the title) is visible in
        # the same frame as the headline. Listing-page extraction reuses the
        # narrow viewport — it only needs the link list, which the JS query
        # gathers from the entire document anyway.
        self.capture_height = max(capture_height, viewport_height)
        self.headless = headless
        self.max_tabs = max_tabs
        self.wait_sec = wait_sec
        self.screenshot_dir = Path(screenshot_dir)
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._browser = None
        self._context = None
        self._playwright = None
        self._cancel_event = cancel_event
        self._init_error: Optional[BaseException] = None
        self._closed = False
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

        deadline = time.monotonic() + 30.0
        while not self._ready.is_set():
            if self._cancel_event is not None and self._cancel_event.is_set():
                self.close()
                raise CrawlCancelledError()
            if not self._thread.is_alive() and not self._ready.is_set():
                break
            if time.monotonic() >= deadline:
                break
            self._ready.wait(timeout=0.25)

        if not self._ready.is_set():
            self.close()
            raise RuntimeError("Timed out initializing headless Chromium browser (30s).")
        if self._init_error is not None:
            err = self._init_error
            self.close()
            raise RuntimeError(f"Headless Chromium initialization failed: {err}") from err

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._init_browser())
        except BaseException as exc:
            self._init_error = exc
            self._ready.set()
            try:
                self._loop.close()
            except Exception:
                pass
            return
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    @staticmethod
    def _ensure_writable_runtime_home() -> None:
        """Guarantee writable HOME/XDG dirs for Node driver (`os.homedir()`) and Chromium on Linux containers."""
        raw_home = (os.environ.get("HOME") or "").strip()
        needs_fallback = not raw_home or raw_home == "/"
        if not needs_fallback:
            home_path = Path(raw_home)
            try:
                home_path.mkdir(parents=True, exist_ok=True)
                needs_fallback = not os.access(str(home_path), os.W_OK)
            except OSError:
                needs_fallback = True

        if needs_fallback:
            uid_suffix = str(os.getuid()) if hasattr(os, "getuid") else "user"
            fallback_root = Path("/tmp") / f"fe-news-pw-{uid_suffix}"
            home_dir = fallback_root / "home"
            cache_dir = fallback_root / "cache"
            config_dir = fallback_root / "config"
            for folder in (home_dir, cache_dir, config_dir):
                folder.mkdir(parents=True, exist_ok=True)
            os.environ["HOME"] = str(home_dir)
            os.environ.setdefault("XDG_CACHE_HOME", str(cache_dir))
            os.environ.setdefault("XDG_CONFIG_HOME", str(config_dir))
        else:
            for env_key, sub in (("XDG_CACHE_HOME", ".cache"), ("XDG_CONFIG_HOME", ".config")):
                val = (os.environ.get(env_key) or "").strip()
                if val:
                    try:
                        Path(val).mkdir(parents=True, exist_ok=True)
                    except OSError:
                        os.environ[env_key] = str(Path(os.environ["HOME"]) / sub)

    async def _init_browser(self):
        self._ensure_writable_runtime_home()
        launch_args = [
            '--disable-blink-features=AutomationControlled',
            '--disable-dev-shm-usage',
            '--disable-setuid-sandbox',
            '--disable-gpu',
            '--no-sandbox',
        ]
        if os.getenv("USE_PATCHRIGHT", "true").lower() in ("1", "true", "yes"):
            pw = None
            try:
                from patchright.async_api import async_playwright as _patch_ap

                pw = await _patch_ap().start()
                browser = await pw.chromium.launch(headless=self.headless, args=launch_args)
                context = await browser.new_context(
                    viewport={"width": self.viewport_width, "height": self.viewport_height},
                    locale="en-US",
                )
                self._playwright = pw
                self._browser = browser
                self._context = context
                return
            except Exception:
                if pw is not None:
                    try:
                        await pw.stop()
                    except Exception:
                        pass

        from playwright.async_api import async_playwright as _ap

        self._playwright = await _ap().start()
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
            args=launch_args,
        )
        self._context = await self._browser.new_context(
            viewport={"width": self.viewport_width, "height": self.viewport_height},
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            locale='en-US',
        )
        try:
            from playwright_stealth import Stealth
            await Stealth().apply_stealth_async(self._context)
        except Exception:
            pass

    def _abort_browser_async(self) -> None:
        """Schedule non-blocking browser teardown on the worker loop to interrupt in-flight navigations."""
        loop = self._loop
        if loop is None or not self._thread.is_alive():
            return

        async def _force_close():
            if self._context is not None:
                try:
                    await self._context.close()
                except Exception:
                    pass
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass

        try:
            asyncio.run_coroutine_threadsafe(_force_close(), loop)
        except Exception:
            pass

    def _submit(self, coro, *, timeout: float = 180.0):
        if self._cancel_event is not None and self._cancel_event.is_set():
            coro.close()
            raise CrawlCancelledError()
        if self._closed or self._loop is None or not self._thread.is_alive():
            coro.close()
            raise RuntimeError("Headless browser worker loop is not running.")

        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except Exception:
            coro.close()
            raise

        deadline = time.monotonic() + timeout if timeout > 0 else None
        while True:
            if self._cancel_event is not None and self._cancel_event.is_set():
                fut.cancel()
                self._abort_browser_async()
                raise CrawlCancelledError()
            if not self._thread.is_alive() and not fut.done():
                fut.cancel()
                raise RuntimeError("Headless browser worker loop terminated unexpectedly.")
            try:
                return fut.result(timeout=0.25)
            except concurrent.futures.TimeoutError:
                if deadline is not None and time.monotonic() >= deadline:
                    fut.cancel()
                    raise TimeoutError(f"Browser operation timed out after {timeout:.0f}s.")
                continue

    def close(self):
        self._closed = True
        loop = self._loop
        if loop is None or loop.is_closed() or not self._thread.is_alive():
            return

        async def _shutdown():
            if self._context is not None:
                try:
                    await self._context.close()
                except Exception:
                    pass
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
            if self._playwright is not None:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass

        shutdown_coro = _shutdown()
        try:
            fut = asyncio.run_coroutine_threadsafe(shutdown_coro, loop)
        except Exception:
            shutdown_coro.close()
        else:
            try:
                fut.result(timeout=2.0)
            except Exception:
                pass
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:
            pass
        self._thread.join(timeout=1.0)

    _primed_hosts: set = None   # set[str] — hosts we've solved Cloudflare on

    def fetch_url_bytes(self, url: str, timeout_ms: int = 45000) -> bytes:
        """Browser-backed GET that bypasses Cloudflare / anti-bot walls.

        Strategy:
          1. If host isn't primed yet: navigate homepage first with the real
             Page (patchright/stealth solves the JS challenge, cookies land
             in the context). Cache the host so subsequent fetches skip it.
          2. Try ``context.request.get`` — pure HTTP w/ session cookies.
             Works after the challenge is solved.
          3. On non-XML response (Cloudflare interstitial slipped through)
             OR HTTP failure, do a full ``page.goto`` on the target URL,
             wait for the challenge to auto-complete (up to 15s), and read
             the rendered XML out of ``<pre>``.
        """
        from urllib.parse import urlsplit

        if self._primed_hosts is None:
            self.__class__._primed_hosts = set()

        async def _prime_host(host: str):
            if host in self._primed_hosts:
                return
            page = await self._context.new_page()
            try:
                await page.goto(f"https://{host}/", wait_until="domcontentloaded", timeout=timeout_ms)
                # Wait up to 15s for CF challenge to auto-complete + redirect away
                # from the "Just a moment..." interstitial.
                for _ in range(15):
                    title = (await page.title()).lower() if await page.title() else ""
                    if "just a moment" not in title and "cloudflare" not in title:
                        break
                    await asyncio.sleep(1.0)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
            except Exception:
                pass
            finally:
                try:
                    await page.close()
                except Exception:
                    pass
            self._primed_hosts.add(host)

        def _looks_like_challenge(body: bytes) -> bool:
            head = body[:2000].lower()
            return (b"just a moment" in head
                    or b"cf-browser-verification" in head
                    or b"cf-chl" in head
                    or b"__cf_chl" in head)

        async def _read_xml_from_page(url_: str) -> bytes:
            page = await self._context.new_page()
            try:
                await page.goto(url_, wait_until="domcontentloaded", timeout=timeout_ms)
                # Wait for challenge to clear
                for _ in range(15):
                    title = (await page.title()).lower() if await page.title() else ""
                    if "just a moment" not in title and "cloudflare" not in title:
                        break
                    await asyncio.sleep(1.0)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                text = await page.evaluate(
                    """() => {
                        const pre = document.querySelector(
                            'pre#webkit-xml-viewer-source-xml, pre'
                        );
                        if (pre && pre.textContent && pre.textContent.trim()) {
                            return pre.textContent;
                        }
                        return document.documentElement ? document.documentElement.outerHTML : '';
                    }"""
                ) or ""
                return text.encode("utf-8", errors="replace")
            finally:
                try:
                    await page.close()
                except Exception:
                    pass

        async def _do():
            host = (urlsplit(url).hostname or "").lower()
            if host:
                await _prime_host(host)
            # Attempt 1 — cheap HTTP w/ primed cookies.
            try:
                resp = await self._context.request.get(url, timeout=timeout_ms)
                if 200 <= resp.status < 300:
                    body = await resp.body()
                    if not _looks_like_challenge(body):
                        return body
            except Exception:
                pass
            # Attempt 2 — real page nav (JS-solved challenge).
            body = await _read_xml_from_page(url)
            if not body.strip() or _looks_like_challenge(body):
                raise RuntimeError(f"cloudflare/anti-bot could not be bypassed for {url}")
            return body

        return self._submit(_do())

    def extract_links(
        self,
        listing_url: str,
        extra_hints: tuple[str, ...] = (),
        root_slug_articles: Optional[bool] = None,
    ) -> list[dict]:
        """Open ``listing_url`` once and return article-path link descriptors.

        Returns: list of ``{"url": str, "title": str}`` deduped by URL,
        filtered through :func:`is_article_url`.
        """
        return self._submit(self._extract_links(
            listing_url, extra_hints=extra_hints, root_slug_articles=root_slug_articles,
        ))

    def extract_links_paginated(
        self,
        listing_url: str,
        pagination_pattern: Optional[str] = None,
        max_pages: int = 20,
        already_seen: Optional[set[str]] = None,
        stop_check: Optional[callable] = None,
        extra_hints: tuple[str, ...] = (),
        root_slug_articles: Optional[bool] = None,
    ) -> list[dict]:
        """Walk paginated listing until ``stop_check`` says stop or ``max_pages`` reached.

        Args:
            listing_url: page 1 URL.
            pagination_pattern: template with ``{n}`` (e.g. ``".../page/{n}"``).
                If None, tries auto-detect (WordPress ``/page/{n}/`` first).
            max_pages: safety cap.
            already_seen: URLs to skip immediately.
            stop_check: called after each page with the full accumulated
                links list; if returns True, stop walking. Used to stop
                once all links on a page are older than the window.
            extra_hints: per-source additional article path prefixes
                (``article_path_hints`` in sources.json).
            root_slug_articles: per-source override for the bare root-slug
                article heuristic. True = root-slug URLs on the listing host
                are articles; False = never; None = auto (fschool only).

        Returns: dedup'd link list across all walked pages.
        """
        return self._submit(self._extract_links_paginated(
            listing_url, pagination_pattern, max_pages, already_seen, stop_check,
            extra_hints, root_slug_articles,
        ))

    async def _extract_links_paginated(
        self,
        listing_url: str,
        pagination_pattern: Optional[str],
        max_pages: int,
        already_seen: Optional[set[str]],
        stop_check: Optional[callable],
        extra_hints: tuple[str, ...] = (),
        root_slug_articles: Optional[bool] = None,
    ) -> list[dict]:
        already_seen = already_seen or set()
        aggregate: dict[str, dict] = {}
        page_urls = _build_page_urls(listing_url, pagination_pattern, max_pages)

        for page_num, url in enumerate(page_urls, 1):
            try:
                links = await self._extract_links(
                    url, extra_hints=extra_hints, root_slug_articles=root_slug_articles,
                )
            except Exception as exc:
                print(f"      [Paginate] page {page_num} ({url}) fetch error: {exc}")
                break
            if not links and page_num == 1:
                # Anti-bot challenges (Cloudflare) intermittently serve an
                # empty page; one retry recovers most of these flakes.
                print(f"      [Paginate] page 1 returned no links — retrying once...")
                await asyncio.sleep(3.0)
                try:
                    links = await self._extract_links(
                        url, extra_hints=extra_hints, root_slug_articles=root_slug_articles,
                    )
                except Exception as exc:
                    print(f"      [Paginate] page 1 retry fetch error: {exc}")
                    links = []
            if not links:
                print(f"      [Paginate] page {page_num} returned no links — stopping.")
                break
            new_this_page = 0
            for link in links:
                if link["url"] in aggregate or link["url"] in already_seen:
                    continue
                aggregate[link["url"]] = link
                new_this_page += 1
            print(f"      [Paginate] page {page_num}: {len(links)} links, "
                  f"{new_this_page} new. Total aggregated: {len(aggregate)}.")
            if new_this_page == 0 and page_num > 1:
                # Same page repeating (site ignored /page/N) OR pagination exhausted.
                print(f"      [Paginate] no new links — stopping.")
                break
            if stop_check and stop_check(list(aggregate.values()), page_num):
                print(f"      [Paginate] stop_check triggered on page {page_num}.")
                break
        return list(aggregate.values())

    async def _extract_links(
        self,
        listing_url: str,
        extra_hints: tuple[str, ...] = (),
        root_slug_articles: Optional[bool] = None,
    ) -> list[dict]:
        page = await self._context.new_page()
        try:
            await page.goto(listing_url, wait_until="domcontentloaded", timeout=30000)
            # Wait for networkidle if it arrives quickly, but never let a stubborn
            # listing block us — fall through to the DOM regardless.
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            # Even after domcontentloaded, ad/tracker scripts can leave the
            # article list pre-hydration. Wait briefly for at least one
            # article-shaped anchor to appear before scraping.
            try:
                hint_alt = "|".join(
                    re.escape(h.strip("/"))
                    for h in ARTICLE_PATH_HINTS + tuple(extra_hints)
                )
                await page.wait_for_function(
                    "() => Array.from(document.querySelectorAll('a[href]'))"
                    f".some(a => /\\/(?:{hint_alt})\\/[^/]+/i.test(a.href))",
                    timeout=10000,
                )
            except Exception:
                pass
            raw = await page.evaluate(
                """() => Array.from(document.querySelectorAll('a[href]')).map(a => ({
                    href: a.href,
                    text: (a.textContent || '').trim(),
                    title: (a.getAttribute('title') || '').trim(),
                    aria: (a.getAttribute('aria-label') || '').trim()
                }))"""
            )
        finally:
            await page.close()

        seen: dict[str, dict] = {}
        listing_host = ""
        try:
            from urllib.parse import urlparse as _up
            listing_host = _up(listing_url).netloc.lower()
        except Exception:
            pass
        # The bare root-slug heuristic (e.g. `/some-long-slug/`) only applies
        # to sites where root URLs ARE the news pieces (fschool). On most
        # WordPress sites (caodang, daihoc, ...) root-slug URLs are static
        # menu/landing pages ("Giới thiệu", "Đăng ký trực tuyến", ...) and
        # real news lives under a path hint, which `is_article_url` handles.
        # Sources opt in/out via `root_slug_articles` in sources.json;
        # unset falls back to the known fschool quirk so single-URL runs
        # keep working without config.
        if root_slug_articles is None:
            allow_root_slug = listing_host.endswith("fschool.fpt.edu.vn")
        else:
            allow_root_slug = bool(root_slug_articles)
        for link in raw or []:
            href = (link.get("href") or "").split("#")[0]
            if not href:
                continue
            if not (is_article_url(href, extra_hints)
                    or (allow_root_slug and is_fpt_root_slug_article(href, listing_host))):
                continue
            # Pick the most informative label across text/title/aria
            label = max(
                (link.get("text", ""), link.get("title", ""), link.get("aria", "")),
                key=lambda s: len(s or ""),
            ).strip()
            if href not in seen or len(label) > len(seen[href]["title"]):
                seen[href] = {"url": href, "title": label}
        return list(seen.values())

    def capture_all(self, links: list[dict], slug: str = "article") -> list[ArticleShot]:
        """Open every link in ``links`` in parallel (capped at ``max_tabs``)
        and screenshot the rendered page after ``wait_sec`` seconds.

        Returns one :class:`ArticleShot` per input link, in input order.
        Failures surface as ``ok=False`` shots rather than raising.
        """
        return self._submit(self._capture_all(links, slug))

    async def _capture_all(self, links: list[dict], slug: str) -> list[ArticleShot]:
        sem = asyncio.Semaphore(self.max_tabs)

        async def _one(idx: int, link: dict) -> ArticleShot:
            url = link["url"]
            title = link.get("title", "")
            shot_path = self.screenshot_dir / f"{slug}_{idx:02d}.png"
            async with sem:
                page = await self._context.new_page()
                # Tall viewport just for article pages so the publish date,
                # which sits a few hundred px under the title, is captured.
                try:
                    await page.set_viewport_size(
                        {"width": self.viewport_width, "height": self.capture_height}
                    )
                except Exception:
                    pass
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        pass
                    await asyncio.sleep(self.wait_sec)
                    dom_dt = await _extract_dom_datetime(page)
                    png_bytes = await page.screenshot(full_page=False)
                except Exception as exc:
                    try:
                        await page.close()
                    except Exception:
                        pass
                    return ArticleShot(
                        url=url, title=title, screenshot_path="", screenshot_b64="",
                        ok=False, error=str(exc),
                    )
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            shot_path.write_bytes(png_bytes)
            b64 = base64.b64encode(png_bytes).decode("utf-8")
            return ArticleShot(
                url=url, title=title,
                screenshot_path=str(shot_path),
                screenshot_b64=f"data:image/png;base64,{b64}",
                ok=True,
                dom_publish_dt_iso=dom_dt or "",
            )

        tasks = [_one(i, link) for i, link in enumerate(links, 1)]
        return await asyncio.gather(*tasks)

    # --- Image extraction --------------------------------------------------

    def fetch_images(
        self,
        urls: list[str],
        slug: str = "article",
        per_article: Optional[int] = None,
    ) -> list[ArticleImages]:
        """Fetch up to ``per_article`` images from each URL. Generic across
        sites: tries OG/Twitter meta first, then large content imgs."""
        return self._submit(
            self._fetch_images(urls, slug, per_article or self.images_per_article)
        )

    async def _fetch_images(
        self, urls: list[str], slug: str, per_article: int
    ) -> list[ArticleImages]:
        sem = asyncio.Semaphore(self.max_tabs)

        async def _one(idx: int, url: str) -> ArticleImages:
            async with sem:
                page = await self._context.new_page()
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        pass
                    # Trigger lazy-loaded imgs by scrolling once.
                    try:
                        await page.evaluate(
                            "() => window.scrollTo(0, document.body.scrollHeight)"
                        )
                        await asyncio.sleep(1.0)
                        await page.evaluate("() => window.scrollTo(0, 0)")
                        await asyncio.sleep(0.3)
                    except Exception:
                        pass
                    candidates = await self._collect_image_candidates(page)
                    # If nothing showed up, the page is probably still
                    # hydrating its body imgs. Give it one more pass after a
                    # short wait — cheap insurance against lazy-load timing.
                    if not candidates:
                        await asyncio.sleep(3.0)
                        try:
                            await page.evaluate(
                                "() => window.scrollTo(0, document.body.scrollHeight)"
                            )
                            await asyncio.sleep(1.0)
                        except Exception:
                            pass
                        candidates = await self._collect_image_candidates(page)
                except Exception as exc:
                    try:
                        await page.close()
                    except Exception:
                        pass
                    return ArticleImages(url=url, error=str(exc))
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass

            picked = self._rank_and_dedup(candidates, url, per_article)
            if not picked:
                return ArticleImages(url=url, error="no images matched")

            out_dir = self.image_dir / f"{slug}_{idx:02d}"
            out_dir.mkdir(parents=True, exist_ok=True)
            paths: list[str] = []
            sources: list[str] = []
            for j, src in enumerate(picked, 1):
                local = await self._download_image(src, url, out_dir, j)
                if local:
                    paths.append(str(local))
                    sources.append(src)
            if not paths:
                return ArticleImages(url=url, error="download failed for all candidates")
            return ArticleImages(url=url, paths=paths, sources=sources)

        tasks = [_one(i, u) for i, u in enumerate(urls, 1)]
        return await asyncio.gather(*tasks)

    async def _collect_image_candidates(self, page) -> list[dict]:
        """Return raw image candidates with `src`, `width`, `height`, `score`.

        Uses tiered scoring so featured article images (e.g. `.entry-image`)
        and OG/Twitter/JSON-LD metadata outrank arbitrary body images, while
        excluding sidebar/related/navigation containers such as `.post-sidebar`.
        """
        js = r"""
        () => {
          const out = [];
          const seen = new Set();
          const push = (src, w, h, score, alt) => {
            if (!src) return;
            try { src = new URL(src, document.baseURI).href; } catch(e) {}
            if (!/^https?:/i.test(src)) return;
            if (seen.has(src)) return;
            seen.add(src);
            out.push({src, width: w|0, height: h|0, score, alt: alt||''});
          };
          const excludeSel = [
            'aside',
            '.post-sidebar', '.sidebar', '[class*="sidebar"]',
            '.related-posts', '.related-articles', '.popular-posts',
            '.widget', '.post-navigation', '.nav-links',
            'header', 'footer', 'nav',
          ].join(', ');
          const readImgSrc = (img) => (
            img.currentSrc
            || img.src
            || img.getAttribute('data-src')
            || img.getAttribute('data-lazy-src')
            || img.getAttribute('data-original')
            || img.getAttribute('data-srcset')?.split(',')[0]?.trim().split(' ')[0]
            || img.getAttribute('srcset')?.split(',').pop()?.trim().split(' ')[0]
            || ''
          );
          const readImgDims = (img) => ([
            img.naturalWidth || img.width || parseInt(img.getAttribute('width') || '0', 10) || 0,
            img.naturalHeight || img.height || parseInt(img.getAttribute('height') || '0', 10) || 0,
          ]);

          // 1A. Explicit featured/hero article image containers (highest priority).
          const featuredSel = [
            '.entry-image img',
            '.post-thumbnail img',
            '.featured-image img',
            '.single-featured-image img',
            '.article-thumb img',
            'figure.wp-block-post-featured-image img',
          ];
          featuredSel.forEach((sel, sIdx) => {
            document.querySelectorAll(sel).forEach((img, i) => {
              if (img.closest(excludeSel)) return;
              const src = readImgSrc(img);
              const [w, h] = readImgDims(img);
              const bonus = Math.min((w * h) || 0, 500000) / 1000;
              push(src, w, h, 10000000 - (sIdx * 100 + i) + bonus, img.alt || '');
            });
          });

          // 1B. OG / Twitter / schema.org meta.
          const metaSel = [
            'meta[property="og:image:secure_url"]',
            'meta[property="og:image:url"]',
            'meta[property="og:image"]',
            'meta[name="og:image"]',
            'meta[name="twitter:image:src"]',
            'meta[name="twitter:image"]',
            'meta[property="twitter:image"]',
            'link[rel="image_src"]',
            'meta[itemprop="image"]',
          ];
          metaSel.forEach((sel, i) => {
            document.querySelectorAll(sel).forEach(el => {
              const v = el.getAttribute('content') || el.getAttribute('href');
              if (v) push(v, 0, 0, 9000000 - i, '');
            });
          });

          // 2. JSON-LD `image` (NewsArticle / Article).
          document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
            try {
              const d = JSON.parse(s.textContent || 'null');
              const walk = (obj) => {
                if (!obj) return;
                if (Array.isArray(obj)) { obj.forEach(walk); return; }
                if (typeof obj !== 'object') return;
                if (obj.image) {
                  const imgs = Array.isArray(obj.image) ? obj.image : [obj.image];
                  imgs.forEach(im => {
                    if (typeof im === 'string') push(im, 0, 0, 8000000, '');
                    else if (im && im.url) push(im.url, im.width|0, im.height|0, 8000000, '');
                  });
                }
                Object.values(obj).forEach(walk);
              };
              walk(d);
            } catch(e) {}
          });

          // 3. Body imgs. Prefer narrow article-body scopes before <article>/<main>.
          const scopes = [
            '[itemprop="articleBody"]',
            '.entry-content', '.post-content', '.article-content',
            '.content-detail', '.detail-content', '.news-detail',
            '.single-content', '.story-body',
            'article',
            'main',
          ];
          let scopeEl = null;
          for (const s of scopes) {
            const el = document.querySelector(s);
            if (el) { scopeEl = el; break; }
          }
          const root = scopeEl || document.body;
          const imgs = Array.from(root.querySelectorAll('img'));
          imgs.forEach((img, i) => {
            if (img.closest(excludeSel)) return;
            const src = readImgSrc(img);
            const [w, h] = readImgDims(img);
            // Bounded area score so body imgs never outrank featured/OG tiers.
            const areaScore = Math.min((w * h) || 1, 500000);
            push(src, w, h, 1000000 + areaScore - i, img.alt || '');
          });

          // 4. <picture> sources — fallback outside excluded containers.
          document.querySelectorAll('picture source[srcset]').forEach((s, i) => {
            if (s.closest(excludeSel)) return;
            const cand = s.getAttribute('srcset').split(',').pop().trim().split(' ')[0];
            push(cand, 0, 0, 500000 - i, '');
          });
          return out;
        }
        """
        try:
            return await page.evaluate(js) or []
        except Exception:
            return []

    def _rank_and_dedup(
        self, candidates: list[dict], page_url: str, per_article: int
    ) -> list[str]:
        """Filter + rank: drop decorative, drop too-small (if dim known),
        prefer same-host or CDN-style absolute URLs, return at most
        ``per_article`` distinct sources."""
        if not candidates:
            return []
        page_host = urlparse(page_url).hostname or ""

        def _norm(src: str) -> str:
            # Strip fragments + obvious resize query params (?w=...&h=...).
            try:
                p = urlparse(src)
                return f"{p.scheme}://{p.netloc}{p.path}"
            except Exception:
                return src

        kept: list[tuple[float, str]] = []
        seen_norm: set[str] = set()
        for c in candidates:
            src = (c.get("src") or "").strip()
            if not src or src.startswith("data:"):
                continue
            if _looks_decorative(src):
                continue
            w, h = int(c.get("width") or 0), int(c.get("height") or 0)
            # If dims known, enforce min; if unknown (OG meta), trust it.
            if w and h and (w < self.min_image_dim or h < self.min_image_dim):
                continue
            n = _norm(src)
            if n in seen_norm:
                continue
            seen_norm.add(n)
            score = float(c.get("score") or 0)
            host = urlparse(src).hostname or ""
            if host and page_host and (host == page_host or host.endswith("." + page_host)):
                score += 50  # slight boost for first-party images
            kept.append((score, src))

        kept.sort(key=lambda t: t[0], reverse=True)
        return [s for _, s in kept[:per_article]]

    async def _download_image(
        self, src: str, referer: str, out_dir: Path, idx: int
    ) -> Optional[Path]:
        """Download via the browser context's request session — inherits the
        cookies/UA used to render the page, so CDNs that hotlink-block aiohttp
        usually serve it."""
        try:
            resp = await self._context.request.get(
                src,
                headers={"Referer": referer},
                timeout=20000,
            )
            if not resp.ok:
                return None
            body = await resp.body()
            if not body or len(body) < 2048:  # smaller than 2KB = almost certainly tracking pixel / svg icon
                return None
            ext = _ext_from_src(src, resp.headers.get("content-type", ""))
            path = out_dir / f"img_{idx:02d}{ext}"
            path.write_bytes(body)
            return path
        except Exception:
            return None
