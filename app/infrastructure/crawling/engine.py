"""In-process crawling, article screening, and 5W1H summarization engine."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time as _time
from typing import Any, Callable
from urllib.parse import urlparse as _urlparse

from app.ai.contracts import CrawlPipelineError, ProgressCallback
from app.ai.crawl_errors import (
    CrawlCancelledError,
    OpenAICallError,
    classify_web_exception,
    format_crawl_log,
)
from app.infrastructure.crawling.article_classifier import (
    _downscale_b64,
    classify_articles_parallel,
)
from app.infrastructure.crawling.cost_tracker import BudgetExceeded, CostTracker
from app.infrastructure.crawling.listing_harvester import (
    NON_ARTICLE_PATH_HINTS,
    ListingHarvester,
)
from app.infrastructure.crawling.oai import run_oai_interleaved
from app.infrastructure.crawling.rss_reader import (
    RSSFetchError,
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


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():  
        raise CrawlCancelledError()


def _parse_validated_summary_json(
    response_text: str,
    *,
    fallback_title: str,
) -> tuple[str, str]:
    """Validate OpenAI summary JSON strictly; raise non-fatal ``OpenAICallError`` on bad output."""
    raw = (response_text or "").strip()
    if "{" not in raw:
        raise OpenAICallError(
            "AI summarization output is not valid JSON.",
            code="OUT-001",
            fatal=False,
        )
    try:
        data = json.loads(extract_json(raw))
    except json.JSONDecodeError as exc:
        raise OpenAICallError(
            f"AI summarization JSON parse error: {exc.msg}",
            code="OUT-001",
            fatal=False,
        ) from exc

    if not isinstance(data, dict):
        raise OpenAICallError(
            "AI summarization payload is not a JSON object.",
            code="OUT-002",
            fatal=False,
        )
    if "Title" not in data and "Body" not in data and "Summary" not in data:
        raise OpenAICallError(
            "AI summarization JSON missing required Title/Body fields.",
            code="OUT-002",
            fatal=False,
        )

    title = str(data.get("Title") or fallback_title or "").strip()
    raw_body = data.get("Body") if data.get("Body") is not None else data.get("Summary")
    body = str(raw_body or "").strip()
    if not title or not body or body.lower() == "summary unavailable":
        raise OpenAICallError(
            "AI summarization returned empty Title or Body.",
            code="OUT-003",
            fatal=False,
        )
    return title, body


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
    cost_tracker: CostTracker | None,
    log_event: Callable[..., None],
    cancel_event: threading.Event | None,
) -> None:
    _check_cancelled(cancel_event)
    start = _time.time()
    verbose = bool(pipeline_config.get("verbose", False))
    unresolved_from_sitemap: list[Any] = []
    links: list[dict[str, Any]] = []
    used_sitemap = False

    def _browser_fetcher(url: str) -> bytes:
        _check_cancelled(cancel_event)
        return harvester.fetch_url_bytes(url)

    log_event(
        "INFO",
        "JOB-INFO",
        "Discovering article links for web source",
        step="discovery",
        pct=25,
        site=slug,
        url=listing_url,
    )
    sm_list = list(sitemap_urls or [])
    if not sm_list:
        try:
            sm_list = autodetect_sitemap_urls(listing_url, fetcher=_browser_fetcher, verbose=verbose)
        except CrawlCancelledError:
            raise
        except Exception as exc:
            web_code, reason = classify_web_exception(exc)
            log_event(
                "WARN",
                web_code,
                "Sitemap autodetect failed, falling back to listing extraction",
                step="discovery",
                site=slug,
                url=listing_url,
                reason=reason,
            )
            sm_list = []

    if sm_list:
        try:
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
        except CrawlCancelledError:
            raise
        except Exception as exc:
            web_code, reason = classify_web_exception(exc)
            log_event(
                "WARN",
                web_code,
                "Sitemap discovery failed, falling back to listing pagination",
                step="discovery",
                site=slug,
                reason=reason,
            )
            used_sitemap = False

    if not used_sitemap:
        _check_cancelled(cancel_event)
        raw_links = harvester.extract_links_paginated(
            listing_url,
            pagination_pattern=pagination_pattern,
            max_pages=max_pages,
            already_seen=set(),
            stop_check=lambda _all, _page: bool(cancel_event is not None and cancel_event.is_set()),
            extra_hints=tuple(article_path_hints or ()),
            root_slug_articles=root_slug_articles,
        )
        _check_cancelled(cancel_event)
        norm_seen: set[str] = set()
        for item in raw_links:
            nu = normalize_url(item.get("url") or "")
            if not nu or nu in norm_seen:
                continue
            norm_seen.add(nu)
            links.append({"url": nu, "title": item.get("title", "")})

    if use_cache and seen_cache is not None and links:
        before_count = len(links)
        fresh_urls = set(seen_cache.filter_new(slug, [item["url"] for item in links]))
        links = [item for item in links if item["url"] in fresh_urls]
        skipped_seen = before_count - len(links)
        if skipped_seen > 0:
            log_event(
                "INFO",
                "BIZ-002",
                "Skipped previously seen article URLs",
                step="discovery",
                site=slug,
                skipped=skipped_seen,
                remaining=len(links),
            )

    if max_articles and len(links) > max_articles:
        links = links[:max_articles]

    if not links:
        log_event(
            "INFO",
            "BIZ-003",
            "No new article links discovered for web source",
            step="discovery",
            pct=35,
            site=slug,
        )
        return

    _check_cancelled(cancel_event)
    log_event(
        "INFO",
        "JOB-INFO",
        f"Capturing screenshots for {len(links)} article(s)",
        step="capture",
        pct=40,
        site=slug,
    )
    shots = harvester.capture_all(links, slug=slug)
    _check_cancelled(cancel_event)
    if use_cache and seen_cache is not None:
        rows = [(shot.url, shot.dom_publish_dt_iso or "") for shot in shots if shot.ok]
        seen_cache.mark_many(slug, rows)

    log_event(
        "INFO",
        "JOB-INFO",
        f"Screening {len(shots)} captured article(s) with Vision AI",
        step="classification",
        pct=55,
        site=slug,
        model=llm_model,
    )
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
        cost_tracker=cost_tracker,
        cost_source=slug,
        event_logger=lambda lvl, code, msg, **ctx: log_event(lvl, code, msg, step="classification", **ctx),
        cancel_event=cancel_event,
    )
    keep_indices = [idx for idx, item in enumerate(classifications) if item.keep]
    filtered_count = len(classifications) - len(keep_indices)
    if filtered_count > 0:
        log_event(
            "INFO",
            "BIZ-003",
            "Filtered non-article or out-of-window pages",
            step="classification",
            site=slug,
            kept=len(keep_indices),
            filtered=filtered_count,
        )
    kept_urls = [classifications[idx].url for idx in keep_indices]
    kept_shots = [shots[idx] for idx in keep_indices]
    kept_classifications = [classifications[idx] for idx in keep_indices]

    if not keep_indices:
        log_event(
            "INFO",
            "BIZ-003",
            "No articles matched time window after screening",
            step="classification",
            pct=65,
            site=slug,
        )
        return

    _check_cancelled(cancel_event)
    images_per_article = int(pipeline_config.get("image_extraction", {}).get("images_per_article", 2))
    image_results = harvester.fetch_images(kept_urls, slug=slug, per_article=images_per_article)
    for res in image_results:
        if getattr(res, "error", ""):
            log_event(
                "WARN",
                "WEB-005",
                "Failed to extract article images, falling back to screenshot",
                step="capture",
                site=slug,
                url=res.url,
                reason=res.error,
            )
    image_map = {res.url: res.paths for res in image_results}

    log_event(
        "INFO",
        "JOB-INFO",
        f"Summarizing {len(kept_shots)} article(s) with OpenAI",
        step="summarization",
        pct=70,
        site=slug,
        model=llm_model,
    )
    sys_prompt = "You are a news summarizer. Return JSON with 'Title' and 'Body' fields."
    max_tokens_sum = int(pipeline_config.get("summarization", {}).get("max_tokens", 4096))
    articles_summaries: list[dict[str, Any]] = []

    for shot, cls in zip(kept_shots, kept_classifications):
        _check_cancelled(cancel_event)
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
                cost_tracker=cost_tracker,
                cost_source=slug,
                cost_action=f"sum:{shot.url[:60]}",
                event_logger=lambda lvl, code, msg, **ctx: log_event(lvl, code, msg, step="summarization", **ctx),
                cancel_event=cancel_event,
            )
            title, body = _parse_validated_summary_json(
                response_text,
                fallback_title=cls.title,
            )
            articles_summaries.append(
                {
                    "title": title,
                    "body": body,
                    "url": shot.url,
                    "images": img_paths,
                }
            )
        except (CrawlCancelledError, BudgetExceeded):
            raise
        except OpenAICallError as exc:
            if exc.fatal:
                raise
            log_event(
                "WARN",
                exc.code,
                f"Skipping article summarization: {exc}",
                step="summarization",
                site=slug,
                url=shot.url,
                model=llm_model,
            )
        except Exception as exc:
            log_event(
                "WARN",
                "OAI-005",
                f"Unexpected summarization failure, skipping article: {exc}",
                step="summarization",
                site=slug,
                url=shot.url,
            )

    if articles_summaries:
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
            "summarized": len(articles_summaries),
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
    cost_tracker: CostTracker | None,
    log_event: Callable[..., None],
    cancel_event: threading.Event | None,
) -> None:
    _check_cancelled(cancel_event)
    verbose = bool(pipeline_config.get("verbose", False))
    max_images = int(pipeline_config.get("image_extraction", {}).get("images_per_article", 2))
    source_host = _urlparse(target_url).netloc.lower() or "rss"
    log_event(
        "INFO",
        "JOB-INFO",
        "Fetching RSS feed",
        step="rss_fetch",
        pct=40,
        site=source_host,
        url=target_url,
    )
    articles_meta = fetch_rss_feed(
        target_url,
        max_items=rss_max_items,
        window_start=window_start,
        window_end=window_end,
        verbose=verbose,
    )
    if not articles_meta:
        log_event(
            "INFO",
            "BIZ-003",
            "No matching RSS articles within active time window",
            step="rss_fetch",
            pct=50,
            site=source_host,
            url=target_url,
        )
        return

    today_str = datetime.now().strftime("%Y-%m-%d")
    image_dir = job_dir / "tmp" / "outputs" / "images" / today_str
    image_dir.mkdir(parents=True, exist_ok=True)

    article_contents: list[dict[str, Any]] = []
    for idx, meta in enumerate(articles_meta, 1):
        _check_cancelled(cancel_event)
        content = extract_description_content(meta.get("description", ""))
        images_b64: list[tuple[str, str]] = []
        image_paths: list[str] = []
        for img_idx, img_url in enumerate(content["image_urls"][:max_images], 1):
            downloaded = download_image_as_b64(img_url)
            if not downloaded:
                log_event(
                    "WARN",
                    "WEB-005",
                    "RSS image download failed, skipping thumbnail",
                    step="rss_fetch",
                    site=source_host,
                    url=img_url,
                )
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

    log_event(
        "INFO",
        "JOB-INFO",
        f"Summarizing {len(article_contents)} RSS article(s) with OpenAI",
        step="summarization",
        pct=65,
        site=source_host,
        model=llm_model,
    )
    sys_prompt = "You are a news summarizer. Return JSON with 'Title' and 'Body' fields."
    max_tokens = int(pipeline_config.get("summarization", {}).get("max_tokens", 4096))
    articles_summaries: list[dict[str, Any]] = []
    for article in article_contents:
        _check_cancelled(cancel_event)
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
                cost_tracker=cost_tracker,
                cost_source=source_host,
                cost_action=f"rss_sum:{article['url'][:60]}",
                event_logger=lambda lvl, code, msg, **ctx: log_event(lvl, code, msg, step="summarization", **ctx),
                cancel_event=cancel_event,
            )
            title, body = _parse_validated_summary_json(
                response_text,
                fallback_title=article["title"],
            )
            articles_summaries.append(
                {
                    "title": title,
                    "body": body,
                    "url": article["url"],
                    "images": article["image_paths"],
                }
            )
        except (CrawlCancelledError, BudgetExceeded):
            raise
        except OpenAICallError as exc:
            if exc.fatal:
                raise
            log_event(
                "WARN",
                exc.code,
                f"Skipping RSS article summarization: {exc}",
                step="summarization",
                site=source_host,
                url=article["url"],
                model=llm_model,
            )
        except Exception as exc:
            log_event(
                "WARN",
                "OAI-005",
                f"Unexpected RSS summarization failure, skipping article: {exc}",
                step="summarization",
                site=source_host,
                url=article["url"],
            )

    if articles_summaries:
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
    trigger: str = "MANUAL",
    cancel_event: threading.Event | None = None,
) -> Path:
    """Execute web and RSS crawling + AI screening/summarization in-process."""

    def _emit(msg: str, step: str | None = None, pct: int | None = None) -> None:
        if progress_callback is not None:
            progress_callback(msg, step, pct)

    def _log_event(
        level: str,
        code: str,
        message: str,
        *,
        step: str | None = None,
        pct: int | None = None,
        **context: object,
    ) -> None:
        _emit(
            format_crawl_log(
                level=level,
                trigger=trigger,
                code=code,
                message=message,
                **context,
            ),
            step,
            pct,
        )

    _check_cancelled(cancel_event)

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

    cost_tracker = CostTracker(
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

    _log_event(
        "INFO",
        "JOB-INFO",
        f"Initialized internal crawl engine ({len(web_sources)} web, {len(rss_sources)} RSS)",
        step="init",
        pct=15,
        model=llm_model,
        hours=hours,
    )

    if web_sources:
        harvester: ListingHarvester | None = None
        try:
            harvester = ListingHarvester(
                viewport_width=viewport_width,
                viewport_height=viewport_height,
                headless=headless,
                max_tabs=max_tabs,
                wait_sec=wait_sec,
                screenshot_dir=str(job_dir / "tmp" / "outputs" / "screenshots"),
                image_dir=str(job_dir / "tmp" / "outputs" / "images"),
                cancel_event=cancel_event,
            )
        except CrawlCancelledError:
            raise
        except Exception as exc:
            web_code, reason = classify_web_exception(exc)
            _log_event(
                "ERROR",
                web_code,
                "Headless browser initialization failed, skipping web sources",
                step="init",
                reason=reason,
            )
            harvester = None

        if harvester is not None:
            try:
                for idx, source in enumerate(web_sources, 1):
                    _check_cancelled(cancel_event)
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
                            cost_tracker=cost_tracker,
                            log_event=_log_event,
                            cancel_event=cancel_event,
                        )
                    except CrawlCancelledError:
                        raise
                    except BudgetExceeded as exc:
                        _log_event("ERROR", "SEC-001", str(exc), step="summarization", site=slug)
                        raise CrawlPipelineError(str(exc), code="SEC-001") from exc
                    except OpenAICallError as exc:
                        if exc.fatal:
                            _log_event("ERROR", exc.code, str(exc), step="summarization", site=slug, model=llm_model)
                            raise
                        _log_event("WARN", exc.code, str(exc), step="summarization", site=slug)
                    except CrawlPipelineError:
                        raise
                    except Exception as exc:
                        web_code, reason = classify_web_exception(exc)
                        _log_event(
                            "ERROR",
                            web_code,
                            "Web source collection failed",
                            step="discovery",
                            site=slug,
                            url=listing_url,
                            reason=reason,
                        )
            finally:
                harvester.close()

    for source in rss_sources:
        _check_cancelled(cancel_event)
        rss_url = str(source.get("url") or "")
        rss_host = _urlparse(rss_url).netloc.lower() or "rss"
        try:
            _run_rss_source(
                target_url=rss_url,
                window_start=window_start,
                window_end=window_end,
                summarization_prompt=summarization_prompt,
                pipeline_config=pipeline_config,
                llm_model=llm_model,
                api_key=api_key,
                job_dir=job_dir,
                summary_manager=summary_manager,
                rss_max_items=rss_max_items,
                cost_tracker=cost_tracker,
                log_event=_log_event,
                cancel_event=cancel_event,
            )
        except CrawlCancelledError:
            raise
        except BudgetExceeded as exc:
            _log_event("ERROR", "SEC-001", str(exc), step="summarization", site=rss_host)
            raise CrawlPipelineError(str(exc), code="SEC-001") from exc
        except OpenAICallError as exc:
            if exc.fatal:
                _log_event("ERROR", exc.code, str(exc), step="summarization", site=rss_host, model=llm_model)
                raise
            _log_event("WARN", exc.code, str(exc), step="summarization", site=rss_host)
        except CrawlPipelineError:
            raise
        except RSSFetchError as exc:
            raw_err = str(exc)
            if "parse rss feed" in raw_err.lower():
                rss_code, reason = "WEB-006", raw_err[:180]
            else:
                rss_code, reason = classify_web_exception(exc)
            _log_event(
                "ERROR",
                rss_code,
                "RSS feed collection failed",
                step="rss_fetch",
                site=rss_host,
                url=rss_url,
                reason=reason,
            )
        except Exception as exc:
            web_code, reason = classify_web_exception(exc)
            _log_event(
                "ERROR",
                web_code,
                "RSS source processing failed",
                step="rss_fetch",
                site=rss_host,
                url=rss_url,
                reason=reason,
            )

    totals = cost_tracker.totals_snapshot()
    _log_event(
        "INFO",
        "COST-OK",
        "OpenAI token and cost summary for crawl run",
        step="done",
        model=llm_model,
        calls=totals.get("calls", 0),
        in_tok=totals.get("input_tokens", 0),
        out_tok=totals.get("output_tokens", 0),
        cost=f"${float(totals.get('cost_usd', 0.0)):.4f}",
    )

    today_dir = summaries_dir / datetime.now().strftime("%Y-%m-%d")
    if not today_dir.exists() and summaries_dir.exists():
        candidates = sorted(summaries_dir.iterdir())
        if candidates:
            today_dir = candidates[-1]
    return today_dir
