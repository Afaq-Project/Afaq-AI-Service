# [OMA-W006-T009] Phase 1 Level 1 catalog crawl implementation

import asyncio
import inspect
import logging
import urllib.parse
from typing import Any

import httpx
from bs4 import BeautifulSoup

from src.modules.core.database.repositories.scraping_repository import (
    ScrapingRepository,
)
from src.modules.scraping.services.crawler_service import CrawlerService
from src.modules.scraping.services.pagination_service import (
    PaginationService,
    PaginationState,
)
from src.modules.scraping.services.template_engine_service import parse_html

logger = logging.getLogger(__name__)

CARD_VALIDATION_CONCURRENCY: int = 10


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True if callable accepts `kwarg` explicitly or via **kwargs."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kwarg in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


async def _validate_url_with_client(
    url: str,
    *,
    allow_redirects: bool = True,
    client: httpx.AsyncClient | None = None,
) -> Any:
    """Validate URL while reusing shared httpx.AsyncClient when supported."""
    from src.modules.security.services.link_validator_service import (
        LinkValidatorService,
    )

    if client is not None and _supports_kwarg(
        LinkValidatorService.validate_url, "client"
    ):
        return await LinkValidatorService.validate_url(
            url, allow_redirects=allow_redirects, client=client
        )
    return await LinkValidatorService.validate_url(url, allow_redirects=allow_redirects)


def _create_stateless_http_client(timeout: float = 10.0) -> httpx.AsyncClient:
    """Create a shared httpx.AsyncClient that strips and clears cookies on every request/response."""
    client: httpx.AsyncClient

    async def _strip_request_cookies(request: httpx.Request) -> None:
        request.headers.pop("cookie", None)
        cookies_obj = getattr(client, "cookies", None)
        if cookies_obj is not None and hasattr(cookies_obj, "clear"):
            cookies_obj.clear()

    async def _clear_response_cookies(_response: httpx.Response) -> None:
        cookies_obj = getattr(client, "cookies", None)
        if cookies_obj is not None and hasattr(cookies_obj, "clear"):
            cookies_obj.clear()

    client = httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        cookies=httpx.Cookies(),
        event_hooks={
            "request": [_strip_request_cookies],
            "response": [_clear_response_cookies],
        },
    )
    return client


def _sanitize_http_url(val: Any) -> str | None:
    """Allow only http/https URLs; return None for any other scheme or invalid value."""
    if not isinstance(val, str):
        return None
    stripped = val.strip()
    if not stripped:
        return None
    try:
        scheme = urllib.parse.urlsplit(stripped).scheme.lower()
    except ValueError:
        return None
    if scheme in ("http", "https"):
        return stripped
    return None


def extract_cards_from_html(
    html: str,
    current_url: str,
    soup: BeautifulSoup | None = None,
) -> list[dict[str, Any]]:
    """Extracts opportunity card links and previews from catalog HTML."""
    if not html:
        return []

    parsed_soup = soup if soup is not None else parse_html(html)
    cards: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    containers = parsed_soup.select(
        "article, .card, .post, .scholarship-item, .opportunity-card, .listing-item, [role='article']"
    )
    if not containers:
        containers = parsed_soup.find_all("a", href=True)

    for container in containers:
        anchor: Any = (
            container if container.name == "a" else container.find("a", href=True)
        )

        if not anchor:
            continue

        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue

        abs_url = urllib.parse.urljoin(current_url, href)
        clean_url = urllib.parse.urldefrag(abs_url).url

        if clean_url in seen_urls:
            continue

        title = ""
        heading = (
            container.find(["h1", "h2", "h3", "h4"]) if container.name != "a" else None
        )
        if heading:
            title = heading.get_text(strip=True)
        elif anchor.get_text(strip=True):
            title = anchor.get_text(strip=True)

        snippet = ""
        p_tag = container.find("p") if container.name != "a" else None
        if p_tag:
            snippet = p_tag.get_text(strip=True)

        img_url = None
        img_tag = container.find("img") if container.name != "a" else None
        if img_tag and img_tag.get("src"):
            img_url = _sanitize_http_url(
                urllib.parse.urljoin(current_url, str(img_tag.get("src")))
            )

        seen_urls.add(clean_url)
        cards.append(
            {
                "url": clean_url,
                "title": title[:200] if title else None,
                "snippet": snippet[:500] if snippet else None,
                "image_url": img_url,
            }
        )

    return cards


async def crawl_catalog_phase(
    crawler_service: CrawlerService,
    pagination_service: PaginationService,
    repository: ScrapingRepository,
    operation_id: str,
    source: Any,
    config: Any,
    operation_token: asyncio.Event | None,
    source_token: asyncio.Event | None,
    template_engine: Any = None,
) -> int:
    """Crawls Level 1 catalog pages and persists discovered listings into raw_listings."""
    start_url = getattr(source, "url", "")
    if not start_url:
        return 0

    nav: dict[str, Any] = {}
    if config is not None:
        pc = getattr(config, "pagination_config", None)
        if isinstance(pc, dict):
            nav = pc.get("catalog_navigation", {}) or {}
        if not isinstance(nav, dict):
            nav = {}

    if nav.get("type") == "tab":
        selector = nav.get("selector")
        if (
            not isinstance(selector, str)
            or not selector.strip()
            or ";" in selector
            or "javascript:" in selector.lower()
        ):
            logger.warning("Invalid catalog tab selector: %s", selector)
            return 0

    max_pages = (
        getattr(config, "max_pages_per_run", 10)
        if config and config.max_pages_per_run
        else 10
    )
    pagination_type = getattr(config, "pagination_type", "none") if config else "none"
    pagination_config = getattr(config, "pagination_config", {}) if config else {}
    supports_rate_limit_delay = _supports_kwarg(
        crawler_service.crawl_page, "rate_limit_delay_sec"
    )
    rate_limit_delay_sec = (
        getattr(config, "rate_limit_delay_sec", None) if config else None
    )

    total_discovered = 0
    card_val_sem = asyncio.Semaphore(CARD_VALIDATION_CONCURRENCY)

    async with _create_stateless_http_client(timeout=10.0) as shared_client:
        if nav.get("type") == "url" and nav.get("href"):
            try:
                resolved = urllib.parse.urljoin(start_url, str(nav["href"]).strip())
                validated = await _validate_url_with_client(
                    resolved, allow_redirects=True, client=shared_client
                )
                start_url = validated.canonical_url
            except Exception as exc:
                logger.warning("Catalog navigation validation failed: %s", exc)
                return 0

        state = PaginationState(initial_url=start_url)
        current_url = start_url
        page_num = 1

        while page_num <= max_pages:
            # Safe cancellation token check
            if (operation_token and operation_token.is_set()) or (
                source_token is not None and source_token.is_set()
            ):
                raise asyncio.CancelledError(f"Catalog crawl halted at page {page_num}")

            logger.info(
                "Crawling catalog page %d: %s (source: %s)",
                page_num,
                current_url,
                source.id,
            )

            crawl_kwargs: dict[str, Any] = {
                "url": current_url,
                "wait_for_selector": (
                    getattr(config, "wait_for_selector", None) if config else None
                ),
                "page_timeout_sec": (
                    getattr(config, "page_timeout_sec", None) if config else None
                ),
            }
            if supports_rate_limit_delay:
                crawl_kwargs["rate_limit_delay_sec"] = rate_limit_delay_sec

            crawl_res = await crawler_service.crawl_page(**crawl_kwargs)

            discovered_cards = None
            matched_template = None
            if template_engine is not None:
                try:
                    page_soup = (
                        parse_html(crawl_res.html)
                        if crawl_res.html and crawl_res.html.strip()
                        else None
                    )
                    layout_signature = f"{getattr(source, 'url', '')}_catalog"
                    synth_kwargs: dict[str, Any] = {
                        "source_id": source.id,
                        "level": 1,
                        "html": crawl_res.html,
                        "layout_signature": layout_signature,
                    }
                    if page_soup is not None and _supports_kwarg(
                        template_engine.get_or_synthesize_template, "soup"
                    ):
                        synth_kwargs["soup"] = page_soup

                    matched_template = await template_engine.get_or_synthesize_template(
                        **synth_kwargs
                    )
                    if matched_template is not None:
                        if page_soup is not None and _supports_kwarg(
                            template_engine.extract_with_template, "soup"
                        ):
                            res = template_engine.extract_with_template(
                                crawl_res.html, matched_template, soup=page_soup
                            )
                        else:
                            res = template_engine.extract_with_template(
                                crawl_res.html, matched_template
                            )
                        data = getattr(res, "data", None) or {}
                        discovered_cards = (
                            data.get("cards") if isinstance(data, dict) else None
                        )
                except Exception as exc:
                    logger.warning("Template extraction failed: %s", exc)
            if not discovered_cards:
                # No successful template extraction; do not mark as silent success
                discovered_cards = []

            if discovered_cards:
                card_candidates: list[tuple[dict[str, Any], str]] = []
                for card in discovered_cards:
                    raw_link = card.get("discovered_url") or card.get("url")
                    if not raw_link:
                        continue
                    resolved = urllib.parse.urljoin(current_url, str(raw_link).strip())
                    clean_url = urllib.parse.urldefrag(resolved).url
                    card_candidates.append((card, clean_url))

                async def _validate_card(
                    card: dict[str, Any],
                    clean_url: str,
                    *,
                    page_url: str = current_url,
                    page_number: int = page_num,
                ) -> dict[str, Any] | None:
                    async with card_val_sem:
                        try:
                            validated = await _validate_url_with_client(
                                clean_url, allow_redirects=True, client=shared_client
                            )
                            canonical_url = validated.canonical_url
                        except Exception as exc:
                            logger.warning("Card detail URL validation failed: %s", exc)
                            return None
                    return {
                        "operation_id": operation_id,
                        "source_id": source.id,
                        "discovered_url": canonical_url,
                        "listing_page_url": page_url,
                        "card_title_preview": (
                            card.get("card_title_preview") or card.get("title")
                        ),
                        "card_snippet_preview": (
                            card.get("card_snippet_preview") or card.get("snippet")
                        ),
                        "card_image_url": _sanitize_http_url(
                            card.get("card_image_url") or card.get("image_url")
                        ),
                        "page_number": page_number,
                        "status": "pending_detail_crawl",
                    }

                validated_items = await asyncio.gather(
                    *(
                        _validate_card(card, clean_url)
                        for card, clean_url in card_candidates
                    )
                )
                batch_payload = [item for item in validated_items if item is not None]
                saved_count = (
                    await repository.create_listings_batch(
                        batch_payload, skip_duplicates=True
                    )
                    if batch_payload
                    else 0
                )
                total_discovered += saved_count

            card_identifiers = [
                ident
                for c in discovered_cards
                if (
                    ident := (
                        c.get("card_title_preview")
                        or c.get("title")
                        or c.get("discovered_url")
                        or c.get("url")
                    )
                )
            ]
            step_result = pagination_service.evaluate_step(
                state=state,
                html=crawl_res.html,
                current_url=current_url,
                status_code=crawl_res.status_code,
                card_identifiers=card_identifiers,
                pagination_type=pagination_type,
                pagination_config=pagination_config,
                next_button_selector=None,
                incremental_cutoff_enabled=(
                    getattr(config, "incremental_cutoff_enabled", True)
                    if config
                    else True
                ),
            )

            if step_result.is_terminated or not step_result.next_url:
                logger.info(
                    "Catalog pagination terminated at page %d (signal: %s)",
                    page_num,
                    step_result.termination_signal,
                )
                break

            current_url = step_result.next_url
            page_num += 1

    return total_discovered
