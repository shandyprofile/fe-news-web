"""In-process crawling, article screening, and 5W1H summarization engine."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import time as _time
from typing import Any, Callable
from urllib.parse import urlparse as _urlparse

from app.ai.contracts import CrawlPipelineError, ProgressCallback
from app.infrastructure.crawling.article_classifier import (
    _downscale_b64,
    classify_articles_parallel,
)
from app.infrastructure.crawling.cost_tracker import get_cost_tracker
from app.infrastructure.crawling.listing_harvester import (
    NON_ARTICLE_PATH_HINTS,
    ListingHarvester,
)
from app.infrastructure.crawling.oai import run_oai_interleaved
from app.infrastructure.crawling.rss_reader import (
    download_image_as_b64,
    extract_description_content,
    fetch_rss_feed,
)
from app.infrastructure.crawling.seen_cache import SeenCache
from app.infrastructure.crawling.sitemap_harvester import (
    autodetect_sitemap_urls,
    discover_from_sitemaps,
)
from app.infrastructure.crawling.summarizer import SummaryManager
from app.infrastructure.crawling.summary_config import SummarizationConfig
from app.infrastructure.crawling.url_utils import normalize_url


def compute_window(hours: float = 24.0) -> tuple[datetime, datetime, str]:
    """Compute sliding Vietnam-timezone (UTC+7) window as naive datetimes."""
    vn_tz = timezone(timedelta(hours=7))
    now_vn = datetime.now(vn_tz).replace(tzinfo=None)
    end = now_vn
    start = now_vn - timedelta(hours=hours)
    desc = f"sliding {hours:g}h: {start:%Y-%m-%d %H:%M} -> {end:%Y-%m-%d %H:%M} VN"
    return start, end, desc


def extract_json(text: str) -> str:
    """Pull the first balanced JSON object out of a model response."""
    if not text:
        return "{}"
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?", "", stripped, flags=re.IGNORECASE).strip()
        stripped = stripped.rstrip("`").strip()
    start = stripped.find("{")
    if start == -1:
        return "{}"
    depth = 0
    for i, ch in enumerate(stripped[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return stripped[start : i + 1]
    return stripped[start:]


def _sitemap_url_filter(url: str) -> bool:
    if not url:
        return False
    lowered = url.lower()
    if any(bad in lowered for bad in NON_ARTICLE_PATH_HINTS):
        return False
    try:
        path = (_urlparse(url).path or "").strip("/")
    except ValueError:
        return False
    if not path:
        return False
    segs = path.split("/")
    if len(segs) == 1 and (len(segs[0]) < 15 or "-" not in segs[0]):
        return False
    return True


def _save_report(report_dir: Path, filename: str, payload: dict[str, Any]) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / filename).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _run_listing_source(
    *,
    listing_url: str,
    slug: str,
    window_start: datetime,
    window_end: datetime,
    window_desc: str,
    summarization_prompt: str,
    classification_prompt_path: str,
    pipeline_config: dict[str, Any],
    llm_model: str,
    api_key: str,
    harvester: ListingHarvester,
    summary_manager: SummaryManager,
    report_dir: Path,
    max_articles: int,
    max_pages: int,
    seen_cache: SeenCache | None,
    use_cache: bool,
    sitemap_urls: list[str] | None,
    pagination_pattern: str | None,
    article_path_hints: list[str] | None,
    root_slug_articles: bool | None,
    emit: Callable[[str, str | None, int | None], None],
) -> None:
    start = _time.time()
    verbose = bool(pipeline_config.get("verbose", False))
    unresolved_from_sitemap: list[Any] = []
    links: list[dict[str, Any]] = []
    used_sitemap = False

    def _browser_fetcher(url: str) -> bytes:
        return harvester.fetch_url_bytes(url)

    emit(f"Discovering links for {listing_url}", "discovery", 25)
    sm_list = list(sitemap_urls or [])
    if not sm_list:
        sm_list = autodetect_sitemap_urls(listing_url, fetcher=_browser_fetcher, verbose=verbose)
    if sm_list:
        sm_result = discover_from_sitemaps(
            sm_list,
            window_start=window_start,
            window_end=window_end,
            url_filter=_sitemap_url_filter,
            fetcher=_browser_fetcher,
            verbose=verbose,
        )
        unresolved_from_sitemap = list(sm_result.undated)
        links = [
            {
                "url": normalize_url(entry.url),
                "title": "",
                "dom_publish_dt_iso": (
                    entry.lastmod_vn.isoformat(timespec="seconds") if entry.lastmod_vn else ""
                ),
            }
            for entry in sm_result.in_window
        ]
        used_sitemap = bool(links or sm_result.walked_sitemaps)

    if not used_sitemap:
        raw_links = harvester.extract_links_paginated(
            listing_url,
            pagination_pattern=pagination_pattern,
            max_pages=max_pages,
            already_seen=set(),
            stop_check=lambda _all, _page: False,
            extra_hints=tuple(article_path_hints or ()),
            root_slug_articles=root_slug_articles,
        )
        norm_seen: set[str] = set()
        for item in raw_links:
            nu = normalize_url(item.get("url") or "")
            if not nu or nu in norm_seen:
                continue
            norm_seen.add(nu)
            links.append({"url": nu, "title": item.get("title", "")})

    if use_cache and seen_cache is not None and links:
        fresh_urls = set(seen_cache.filter_new(slug, [item["url"] for item in links]))
        links = [item for item in links if item["url"] in fresh_urls]

    if max_articles and len(links) > max_articles:
        links = links[:max_articles]

    if not links:
        emit(f"No new article links discovered for {slug}", "discovery", 35)
        return

    emit(f"Capturing screenshots for {len(links)} article(s) ({slug})", "capture", 40)
    shots = harvester.capture_all(links, slug=slug)
    if use_cache and seen_cache is not None:
        rows = [(shot.url, shot.dom_publish_dt_iso or "") for shot in shots if shot.ok]
        seen_cache.mark_many(slug, rows)

    emit(f"Screening {len(shots)} captured article(s)", "classification", 55)
    classifications = classify_articles_parallel(
        shots=shots,
        topic=None,
        window_start=window_start,
        window_end=window_end,
        prompt_path=classification_prompt_path,
        llm=llm_model,
        api_key=api_key,
        max_workers=harvester.max_tabs,
        max_tokens=300,
        verbose=verbose,
    )
    keep_indices = [idx for idx, item in enumerate(classifications) if item.keep]
    kept_urls = [classifications[idx].url for idx in keep_indices]
    kept_shots = [shots[idx] for idx in keep_indices]
    kept_classifications = [classifications[idx] for idx in keep_indices]

    if not keep_indices:
        emit(f"No articles matched time window for {slug}", "classification", 65)
        return

    images_per_article = int(pipeline_config.get("image_extraction", {}).get("images_per_article", 2))
    image_results = harvester.fetch_images(kept_urls, slug=slug, per_article=images_per_article)
    image_map = {res.url: res.paths for res in image_results}

    emit(f"Summarizing {len(kept_shots)} article(s)", "summarization", 70)
    sys_prompt = "You are a news summarizer. Return JSON with 'Title' and 'Body' fields."
    max_tokens_sum = int(pipeline_config.get("summarization", {}).get("max_tokens", 4096))
    articles_summaries: list[dict[str, Any]] = []

    for shot, cls in zip(kept_shots, kept_classifications):
        prompt_text = (
            f"Article URL: {shot.url}\n"
            f"Page title: {cls.title}\n\n"
            f"Task:\n{summarization_prompt}"
        )
        small_screenshot = _downscale_b64(shot.screenshot_b64, max_dim=1024, quality=70)
        img_paths = image_map.get(shot.url) or [shot.screenshot_path]
        try:
            response_text, _tokens = run_oai_interleaved(
                messages=[prompt_text, small_screenshot],
                system=sys_prompt,
                llm=llm_model,
                api_key=api_key,
                max_tokens=max_tokens_sum,
                temperature=0,
                verbose=verbose,
            )
            data = json.loads(extract_json(response_text))
            if not isinstance(data, dict):
                raise ValueError("Summary payload is not a JSON object")
            articles_summaries.append(
                {
                    "title": data.get("Title", cls.title),
                    "body": data.get("Body", data.get("Summary", "")),
                    "url": shot.url,
                    "images": img_paths,
                }
            )
        except Exception:
            articles_summaries.append(
                {
                    "title": cls.title,
                    "body": "Summary unavailable",
                    "url": shot.url,
                    "images": img_paths,
                }
            )

    summary_manager.save_multi_article_texts(
        articles_data=articles_summaries,
        metadata={
            "date": datetime.now().strftime("%B %d, %Y"),
            "target_url": listing_url,
            "listing_url": listing_url,
            "total_articles": len(articles_summaries),
        },
    )
    _save_report(
        report_dir,
        f"{slug}_classification.json",
        {
            "slug": slug,
            "listing_url": listing_url,
            "window": window_desc,
            "duration_sec": round(_time.time() - start, 1),
            "total_links": len(classifications),
            "kept": len(kept_urls),
            "unresolved_count": len(unresolved_from_sitemap),
        },
    )


def _run_rss_source(
    *,
    target_url: str,
    window_start: datetime,
    window_end: datetime,
    summarization_prompt: str,
    pipeline_config: dict[str, Any],
    llm_model: str,
    api_key: str,
    job_dir: Path,
    summary_manager: SummaryManager,
    rss_max_items: int,
    emit: Callable[[str, str | None, int | None], None],
) -> None:
    verbose = bool(pipeline_config.get("verbose", False))
    max_images = int(pipeline_config.get("image_extraction", {}).get("images_per_article", 2))
    emit(f"Fetching RSS feed {target_url}", "rss_fetch", 40)
    articles_meta = fetch_rss_feed(
        target_url,
        max_items=rss_max_items,
        window_start=window_start,
        window_end=window_end,
        verbose=verbose,
    )
    if not articles_meta:
        emit(f"No matching RSS articles for {target_url}", "rss_fetch", 50)
        return

    today_str = datetime.now().strftime("%Y-%m-%d")
    image_dir = job_dir / "tmp" / "outputs" / "images" / today_str
    image_dir.mkdir(parents=True, exist_ok=True)

    article_contents: list[dict[str, Any]] = []
    for idx, meta in enumerate(articles_meta, 1):
        content = extract_description_content(meta.get("description", ""))
        images_b64: list[tuple[str, str]] = []
        image_paths: list[str] = []
        for img_idx, img_url in enumerate(content["image_urls"][:max_images], 1):
            downloaded = download_image_as_b64(img_url)
            if not downloaded:
                continue
            b64, mime = downloaded
            images_b64.append((b64, mime))
            raw_ext = img_url.split("?")[0].rsplit(".", 1)[-1]
            ext = raw_ext[:5] if "/" not in raw_ext and len(raw_ext) <= 5 else "jpg"
            img_path = image_dir / f"article{idx:02d}_img{img_idx:02d}.{ext}"
            img_path.write_bytes(base64.b64decode(b64))
            image_paths.append(str(img_path))
        article_contents.append(
            {
                "title": meta["title"],
                "url": meta["url"],
                "text": content["text"],
                "images_b64": images_b64,
                "image_paths": image_paths,
            }
        )

    emit(f"Summarizing {len(article_contents)} RSS article(s)", "summarization", 65)
    sys_prompt = "You are a news summarizer. Return JSON with 'Title' and 'Body' fields."
    max_tokens = int(pipeline_config.get("summarization", {}).get("max_tokens", 4096))
    articles_summaries: list[dict[str, Any]] = []
    for article in article_contents:
        messages: list[Any] = [
            f"Article: {article['title']}\nURL: {article['url']}\n\n"
            f"Content:\n{article['text']}\n\nTask:\n{summarization_prompt}"
        ]
        for b64, mime in article["images_b64"]:
            messages.append(f"data:{mime};base64,{b64}")
        try:
            response_text, _tokens = run_oai_interleaved(
                messages=messages,
                system=sys_prompt,
                llm=llm_model,
                api_key=api_key,
                max_tokens=max_tokens,
                temperature=0,
                verbose=verbose,
            )
            data = json.loads(extract_json(response_text))
            articles_summaries.append(
                {
                    "title": data.get("Title", article["title"]),
                    "body": data.get("Body", data.get("Summary", "")),
                    "url": article["url"],
                    "images": article["image_paths"],
                }
            )
        except Exception:
            articles_summaries.append(
                {
                    "title": article["title"],
                    "body": "Summary unavailable",
                    "url": article["url"],
                    "images": article["image_paths"],
                }
            )

    summary_manager.save_multi_article_texts(
        articles_data=articles_summaries,
        metadata={
            "date": datetime.now().strftime("%B %d, %Y"),
            "target_url": target_url,
            "listing_url": target_url,
            "total_articles": len(articles_summaries),
        },
    )


def run_crawl_engine(
    *,
    sources: list[dict[str, Any]],
    job_dir: Path,
    config_dir: Path,
    seen_cache_path: Path,
    api_key: str,
    llm_model_override: str | None = None,
    hours: float = 24.0,
    max_tabs: int = 3,
    wait_sec: float = 4.0,
    max_pages: int = 10,
    use_cache: bool = False,
    progress_callback: ProgressCallback | None = None,
) -> Path:
    """Execute web and RSS crawling + AI screening/summarization in-process."""

    def _emit(msg: str, step: str | None = None, pct: int | None = None) -> None:
        if progress_callback is not None:
            progress_callback(msg, step, pct)

    pipeline_cfg_path = config_dir / "pipeline_config.json"
    cls_prompt_path = config_dir / "classification_prompt.txt"
    sum_prompt_path = config_dir / "summarization_prompt.txt"
    for req_path in (pipeline_cfg_path, cls_prompt_path, sum_prompt_path):
        if not req_path.is_file():
            raise CrawlPipelineError(
                f"Required pipeline configuration file is missing: {req_path.name}",
                code="PIPELINE_CONFIG_MISSING",
            )

    pipeline_config = json.loads(pipeline_cfg_path.read_text(encoding="utf-8"))
    summarization_prompt = sum_prompt_path.read_text(encoding="utf-8")
    llm_cfg = pipeline_config.get("llm", {})
    llm_model = (llm_model_override or llm_cfg.get("model") or "gpt-4o-mini").strip()

    max_articles = int(os.getenv("MAX_ARTICLES", "30"))
    rss_max_items = int(os.getenv("RSS_MAX_ITEMS", "10"))
    viewport_width = int(os.getenv("VIEWPORT_WIDTH", "1280"))
    viewport_height = int(os.getenv("VIEWPORT_HEIGHT", "800"))
    headless = os.getenv("HEADLESS", "true").lower() == "true"
    max_cost_raw = os.getenv("MAX_COST_USD", "2.00").strip()
    max_cost_usd = float(max_cost_raw) if max_cost_raw else None

    get_cost_tracker(
        log_path=str(job_dir / "tmp" / "outputs" / "cost_log.json"),
        max_cost_usd=max_cost_usd,
        model=llm_model,
    )

    seen_cache = SeenCache(seen_cache_path) if use_cache else None
    summaries_dir = job_dir / "tmp" / "outputs" / "summaries"
    summary_manager = SummaryManager(SummarizationConfig(output_dir=str(summaries_dir)))
    report_dir = job_dir / "tmp" / "outputs" / "reports" / datetime.now().strftime("%Y-%m-%d")
    window_start, window_end, window_desc = compute_window(hours)

    web_sources = [src for src in sources if src.get("type") == "web"]
    rss_sources = [src for src in sources if src.get("type") == "rss"]

    _emit(f"Initialized internal crawl engine ({len(web_sources)} web, {len(rss_sources)} RSS)", "init", 15)

    if web_sources:
        harvester = ListingHarvester(
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            headless=headless,
            max_tabs=max_tabs,
            wait_sec=wait_sec,
            screenshot_dir=str(job_dir / "tmp" / "outputs" / "screenshots"),
            image_dir=str(job_dir / "tmp" / "outputs" / "images"),
        )
        try:
            for idx, source in enumerate(web_sources, 1):
                slug = str(source.get("slug") or f"src_{idx:02d}")
                listing_url = str(source["url"])
                sm_urls = source.get("sitemap_urls") or (
                    [source["sitemap_url"]] if source.get("sitemap_url") else None
                )
                try:
                    _run_listing_source(
                        listing_url=listing_url,
                        slug=slug,
                        window_start=window_start,
                        window_end=window_end,
                        window_desc=window_desc,
                        summarization_prompt=summarization_prompt,
                        classification_prompt_path=str(cls_prompt_path),
                        pipeline_config=pipeline_config,
                        llm_model=llm_model,
                        api_key=api_key,
                        harvester=harvester,
                        summary_manager=summary_manager,
                        report_dir=report_dir,
                        max_articles=max_articles,
                        max_pages=int(source.get("max_pages", max_pages)),
                        seen_cache=seen_cache,
                        use_cache=use_cache,
                        sitemap_urls=sm_urls,
                        pagination_pattern=source.get("pagination_pattern"),
                        article_path_hints=source.get("article_path_hints"),
                        root_slug_articles=source.get("root_slug_articles"),
                        emit=_emit,
                    )
                except Exception as exc:
                    _emit(f"Web source {slug} failed: {exc}", "discovery", None)
        finally:
            harvester.close()

    for source in rss_sources:
        try:
            _run_rss_source(
                target_url=str(source["url"]),
                window_start=window_start,
                window_end=window_end,
                summarization_prompt=summarization_prompt,
                pipeline_config=pipeline_config,
                llm_model=llm_model,
                api_key=api_key,
                job_dir=job_dir,
                summary_manager=summary_manager,
                rss_max_items=rss_max_items,
                emit=_emit,
            )
        except Exception as exc:
            _emit(f"RSS source {source.get('url')} failed: {exc}", "rss_fetch", None)

    today_dir = summaries_dir / datetime.now().strftime("%Y-%m-%d")
    if not today_dir.exists() and summaries_dir.exists():
        candidates = sorted(summaries_dir.iterdir())
        if candidates:
            today_dir = candidates[-1]
    return today_dir
