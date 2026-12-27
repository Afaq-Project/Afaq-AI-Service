# [OMA-W006-T009] Phase 2 Level 2 detail crawl implementation with DTO persistence

import asyncio
import inspect
import logging
import re
import urllib.parse
import uuid
from typing import Any

import httpx
from bs4 import BeautifulSoup

from src.modules.core.database.repositories.scraping_repository import (
    GrantDetailCreateInput,
    ScrapingRepository,
)
from src.modules.scraping.exceptions import (
    RateLimitedCooldownError as ScrapingRateLimitedCooldownError,
)
from src.modules.scraping.services.crawler_service import CrawlerService
from src.modules.scraping.services.document_ingestion_service import (
    DocumentIngestionService,
)
from src.modules.scraping.services.language_classifier_service import (
    LanguageClassifierService,
)
from src.modules.scraping.services.template_engine_service import parse_html
from src.modules.security.exceptions import (
    RateLimitedCooldownError,
    SecurityValidationError,
)

from .catalog_phase import _create_stateless_http_client, _sanitize_http_url

logger = logging.getLogger(__name__)

DETAIL_BATCH_SIZE: int = 25
DETAIL_QUEUE_MAXSIZE: int = 32
URL_VALIDATION_CONCURRENCY: int = 10
_DONE = object()
_CANCELLED = object()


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


def is_downloadable_document(url: str) -> bool:
    """Checks if URL path points to a downloadable document (PDF, DOCX, ZIP)."""
    clean = url.split("?")[0].lower()
    return any(
        clean.endswith(ext)
        for ext in (".pdf", ".docx", ".doc", ".xlsx", ".pptx", ".zip")
    )


# [OMA-W007-T005] Query parameter markers for language pairing heuristic
PARAM_LANG_AR: str = "lang=ar"
PARAM_LANG_EN: str = "lang=en"


def _derive_counterpart_url(source_url: str) -> str | None:
    """Derive a bilingual counterpart URL using path or query-param heuristics."""
    counterpart_url: str | None = None
    if "/ar/" in source_url:
        counterpart_url = source_url.replace("/ar/", "/en/")
    elif "/en/" in source_url:
        counterpart_url = source_url.replace("/en/", "/ar/")
    # [OMA-W007-T005]
    elif PARAM_LANG_AR in source_url:
        counterpart_url = source_url.replace(PARAM_LANG_AR, PARAM_LANG_EN)
    elif PARAM_LANG_EN in source_url:
        counterpart_url = source_url.replace(PARAM_LANG_EN, PARAM_LANG_AR)

    if counterpart_url and counterpart_url != source_url:
        return counterpart_url
    return None


def _collect_group_candidates(
    source_url: str, alternate_links: list[str] | None
) -> list[str]:
    """Return deduplicated candidate counterpart URLs in lookup priority order."""
    candidates: list[str] = []
    seen: set[str] = {source_url}
    if alternate_links:
        for alt_url in alternate_links:
            if alt_url and alt_url not in seen:
                seen.add(alt_url)
                candidates.append(alt_url)
    counterpart = _derive_counterpart_url(source_url)
    if counterpart and counterpart not in seen:
        candidates.append(counterpart)
    return candidates


# [OMA-W007-T003] Prefix unused parameters to satisfy Sonar S1172 while keeping caller compatibility
async def resolve_opportunity_group_id(
    repository: ScrapingRepository,
    source_id: str,
    source_url: str,
    _title: str = "",
    _detected_language: str = "",
    alternate_links: list[str] | None = None,
    group_map: dict[str, str] | None = None,
    existing_by_url: dict[str, Any] | None = None,
    **_kwargs: Any,
) -> str:
    """Finds or creates a shared opportunity_group_id UUID for bilingual counterparts."""
    candidates = _collect_group_candidates(source_url, alternate_links)

    if group_map is not None:
        if source_url in group_map:
            return group_map[source_url]
        for cand in candidates:
            if cand in group_map:
                group_id = group_map[cand]
                group_map[source_url] = group_id
                return group_id

    for cand in candidates:
        if existing_by_url is not None:
            existing = existing_by_url.get(cand)
        else:
            existing = await repository.get_grant_detail_by_source_url(
                source_id=source_id, source_url=cand
            )
        if existing:
            if existing.opportunity_group_id:
                group_id = str(existing.opportunity_group_id)
            else:
                group_id = str(uuid.uuid4())
                await repository.link_opportunity_group(existing.id, group_id)
            if group_map is not None:
                group_map[source_url] = group_id
                group_map[cand] = group_id
            return group_id

    new_group_id = str(uuid.uuid4())
    if group_map is not None:
        group_map[source_url] = new_group_id
        for cand in candidates:
            group_map.setdefault(cand, new_group_id)
    return new_group_id


def extract_details_from_html(
    html: str,
    source_url: str,
    soup: BeautifulSoup | None = None,
) -> dict[str, Any]:
    """Extracts structured and rich text details from scholarship HTML."""
    if not html:
        return {"url": source_url, "title": "", "body": ""}

    parsed_soup = soup if soup is not None else parse_html(html)

    title = ""
    h1 = parsed_soup.find("h1")
    if h1:
        title = h1.get_text(strip=True)
    elif parsed_soup.title and parsed_soup.title.string:
        title = parsed_soup.title.string.strip()

    article = (
        parsed_soup.find("article")
        or parsed_soup.find("main")
        or parsed_soup.find(
            class_=re.compile(r"(entry-content|post-content|article-body|grant-detail)")
        )
        or parsed_soup.body
    )
    body_text = article.get_text(separator="\n", strip=True) if article else ""

    apply_url = None
    for a in parsed_soup.find_all("a", href=True):
        text = a.get_text(strip=True).lower()
        if any(
            keyword in text
            for keyword in (
                "apply",
                "application",
                "official",
                "portal",
                "register",
                "تقديم",
                "سجل",
                "رابط",
            )
        ):
            apply_url = urllib.parse.urljoin(source_url, str(a.get("href")))
            break

    # Safe dereference of hero_img
    image_url = None
    hero_img = parsed_soup.find(
        "img",
        class_=re.compile(r"(hero|featured|attachment|post-thumbnail)"),
    )
    if hero_img is not None and hasattr(hero_img, "get"):
        src_val = hero_img.get("src")
        if src_val:
            image_url = _sanitize_http_url(
                urllib.parse.urljoin(source_url, str(src_val))
            )

    alternate_links: list[str] = []
    for link_tag in parsed_soup.find_all("link", rel=re.compile(r"alternate", re.I)):
        hreflang = str(link_tag.get("hreflang", "")).lower()
        if hreflang in ("ar", "en", "en-us", "ar-sa") and link_tag.get("href"):
            alternate_links.append(
                urllib.parse.urljoin(source_url, str(link_tag["href"]))
            )
    for a_tag in parsed_soup.find_all("a", href=True):
        raw_cls = a_tag.get("class")
        cls_name = (
            " ".join(str(c) for c in raw_cls)
            if isinstance(raw_cls, list)
            else str(raw_cls or "")
        )
        text = a_tag.get_text(strip=True).lower()
        if "lang" in cls_name.lower() or text in (
            "english",
            "العربية",
            "ar",
            "en",
        ):
            alternate_links.append(urllib.parse.urljoin(source_url, str(a_tag["href"])))

    return {
        "url": source_url,
        "title": title,
        "body": body_text[:20000],
        "application_url": apply_url,
        "image_url": image_url,
        "alternate_links": list(set(alternate_links)),
    }


async def _extract_single_listing_payload(
    *,
    listing: Any,
    crawl_res: Any,
    source: Any,
    template_engine: Any,
    language_classifier: LanguageClassifierService,
) -> dict[str, Any]:
    """Parse HTML once, extract structured payload, validate contract, and classify language."""
    from src.modules.scraping.extraction_contract import (
        RAW_OPPORTUNITY_PAYLOAD_VERSION,
        RawOpportunityPayload,
    )

    html = getattr(crawl_res, "html", "") or ""
    page_soup = parse_html(html) if html.strip() else None

    extracted_data = None
    template_id = None
    template_version = None
    if template_engine is not None:
        try:
            synth_kwargs: dict[str, Any] = {
                "source_id": source.id,
                "level": 2,
                "html": html,
                "layout_signature": f"{getattr(source, 'url', '')}_detail",
            }
            if page_soup is not None and _supports_kwarg(
                template_engine.get_or_synthesize_template, "soup"
            ):
                synth_kwargs["soup"] = page_soup

            matched = await template_engine.get_or_synthesize_template(**synth_kwargs)
            if matched is not None:
                if page_soup is not None and _supports_kwarg(
                    template_engine.extract_with_template, "soup"
                ):
                    res = template_engine.extract_with_template(
                        html, matched, soup=page_soup
                    )
                else:
                    res = template_engine.extract_with_template(html, matched)
                data = getattr(res, "data", None) or {}
                if isinstance(data, dict):
                    extracted_data = data
                    template_id = getattr(matched, "id", None)
                    template_version = getattr(matched, "version", None)
        except Exception as exc:
            logger.warning("Template extraction failed, falling back: %s", exc)

    if not extracted_data:
        extracted_data = extract_details_from_html(
            html, listing.discovered_url, soup=page_soup
        )

    extracted_data.setdefault("source_url", listing.discovered_url)
    if "body" in extracted_data and "description" not in extracted_data:
        extracted_data["description"] = extracted_data.pop("body")
    if "content" in extracted_data and "description" not in extracted_data:
        extracted_data["description"] = extracted_data.pop("content")
    if (
        "application_url" in extracted_data
        and "application_url_candidate" not in extracted_data
    ):
        extracted_data["application_url_candidate"] = extracted_data.pop(
            "application_url"
        )
    if (
        "application_link" in extracted_data
        and "application_url_candidate" not in extracted_data
    ):
        extracted_data["application_url_candidate"] = extracted_data.pop(
            "application_link"
        )
    if "deadline" in extracted_data and "deadline_raw" not in extracted_data:
        extracted_data["deadline_raw"] = extracted_data.pop("deadline")

    image_url = _sanitize_http_url(extracted_data.get("image_url"))
    alternate_links = extracted_data.get("alternate_links", []) or []

    for _k in (
        "url",
        "image_url",
        "alternate_links",
        "body",
        "content",
        "application_url",
        "application_link",
        "field_results",
        "_field_results",
    ):
        extracted_data.pop(_k, None)
    extracted_data["schema_version"] = RAW_OPPORTUNITY_PAYLOAD_VERSION
    extracted_data = RawOpportunityPayload.model_validate(extracted_data).model_dump()

    lang_res = language_classifier.classify_opportunity(
        title=extracted_data.get("title"),
        description=extracted_data.get("description"),
    )
    app_url = extracted_data.get("application_url_candidate") or extracted_data.get(
        "application_url"
    )

    return {
        "listing": listing,
        "extracted_data": extracted_data,
        "template_id": template_id,
        "template_version": template_version,
        "image_url": image_url,
        "alternate_links": alternate_links,
        "lang_res": lang_res,
        "app_url": app_url,
    }


async def _validate_app_url(
    app_url: str | None,
    *,
    shared_client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> tuple[str | None, str]:
    """Validate candidate application URL using shared client and bounded semaphore."""
    if not app_url:
        return None, "unverified"

    async with semaphore:
        try:
            val = await _validate_url_with_client(
                app_url, allow_redirects=True, client=shared_client
            )
            canonical_url = val.canonical_url
            if canonical_url:
                return canonical_url, "valid"
            return None, "invalid"
        except RateLimitedCooldownError:
            # Rate limiting / cooldown: link could not be verified, not proven invalid
            return None, "unverified"
        except SecurityValidationError:
            # Explicit security / URL validation rejection
            return None, "invalid"
        except Exception:
            # Unexpected error: link could not be verified, not proven invalid
            return None, "unverified"


async def _persist_details_batch(
    *,
    repository: ScrapingRepository,
    detail_inputs: list[GrantDetailCreateInput],
    listing_ids: list[str],
) -> int:
    """Persist GrantDetailCreateInput rows and mark listings extracted with mock fallbacks."""
    if not detail_inputs:
        return 0

    if hasattr(repository, "persist_grant_details_batch"):
        try:
            await repository.persist_grant_details_batch(detail_inputs, listing_ids)
            return len(detail_inputs)
        except asyncio.CancelledError:
            raise
        except Exception as batch_exc:
            logger.warning(
                "Atomic batch detail persistence failed (rolled back), falling back to per-item persistence: %s",
                batch_exc,
            )
    elif hasattr(repository, "create_grant_details_batch"):
        try:
            await repository.create_grant_details_batch(detail_inputs)
        except asyncio.CancelledError:
            raise
        except Exception as batch_exc:
            logger.warning(
                "Batch detail insert failed, falling back to per-item persistence: %s",
                batch_exc,
            )
        else:
            if hasattr(repository, "mark_listings_extracted_batch"):
                try:
                    await repository.mark_listings_extracted_batch(listing_ids)
                    return len(detail_inputs)
                except asyncio.CancelledError:
                    raise
                except Exception as mark_exc:
                    logger.warning(
                        "Batch listing mark failed after insert, falling back to per-item mark: %s",
                        mark_exc,
                    )
            for lid in listing_ids:
                try:
                    await repository.mark_listing_extracted(lid)
                except asyncio.CancelledError:
                    raise
                except Exception as mark_item_exc:
                    logger.warning(
                        "Could not mark listing %s as extracted: %s",
                        lid,
                        mark_item_exc,
                    )
            return len(detail_inputs)

    persisted = 0
    for detail_input, lid in zip(detail_inputs, listing_ids, strict=True):
        try:
            await repository.create_grant_detail(detail_input)
            await repository.mark_listing_extracted(lid)
            persisted += 1
        except asyncio.CancelledError:
            raise
        except Exception as item_exc:
            logger.warning(
                "Extraction failed for listing %s (%s): %s",
                lid,
                detail_input.source_url,
                item_exc,
            )
            err_code = getattr(item_exc, "code", "ERR_DETAIL_EXTRACTION_FAILED")
            await repository.record_listing_failure(
                listing_id=lid,
                error_message=str(item_exc),
                error_code=err_code,
                max_retries=3,
            )
    return persisted


async def _flush_details_chunk(
    *,
    chunk: list[dict[str, Any]],
    repository: ScrapingRepository,
    document_ingestion: DocumentIngestionService | None,
    operation_id: str,
    source: Any,
    group_map: dict[str, str],
    shared_client: httpx.AsyncClient,
    url_val_sem: asyncio.Semaphore,
) -> int:
    """Resolve opportunity groups, validate links, ingest attachments, and batch-persist chunk."""
    if not chunk:
        return 0

    existing_by_url: dict[str, Any] | None = None
    if hasattr(repository, "get_grant_details_by_source_urls"):
        lookup_urls: list[str] = []
        seen_lookup: set[str] = set()
        for item in chunk:
            src_url = item["listing"].discovered_url
            for cand in _collect_group_candidates(src_url, item["alternate_links"]):
                if cand not in group_map and cand not in seen_lookup:
                    seen_lookup.add(cand)
                    lookup_urls.append(cand)
        if lookup_urls:
            existing_records = await repository.get_grant_details_by_source_urls(
                source_id=source.id, source_urls=lookup_urls
            )
            existing_by_url = {rec.source_url: rec for rec in existing_records}
        else:
            existing_by_url = {}

    url_validations = await asyncio.gather(
        *(
            _validate_app_url(
                item["app_url"], shared_client=shared_client, semaphore=url_val_sem
            )
            for item in chunk
        )
    )

    detail_inputs: list[GrantDetailCreateInput] = []
    listing_ids: list[str] = []

    for item, (validated_app_url, link_verification_status) in zip(
        chunk, url_validations, strict=True
    ):
        listing = item["listing"]
        extracted_data = item["extracted_data"]
        lang_res = item["lang_res"]

        # [OMA-W007-T003]
        group_id = await resolve_opportunity_group_id(
            repository=repository,
            source_id=source.id,
            source_url=listing.discovered_url,
            _title=extracted_data.get("title", ""),
            _detected_language=lang_res.overall_language,
            alternate_links=item["alternate_links"],
            group_map=group_map,
            existing_by_url=existing_by_url,
        )

        attachment_s3_key: str | None = None
        attachment_metadata: dict[str, Any] | None = None
        has_attachment = False
        if (
            link_verification_status == "valid"
            and validated_app_url
            and is_downloadable_document(validated_app_url)
            and document_ingestion
        ):
            try:
                doc_res = await document_ingestion.ingest_document(
                    attachment_url=validated_app_url,
                    source_id=source.id,
                )
                attachment_s3_key = doc_res.s3_key
                attachment_metadata = doc_res.to_dict()
                has_attachment = True
            except Exception as doc_exc:
                logger.warning(
                    "Attachment ingestion failed for %s: %s",
                    validated_app_url,
                    doc_exc,
                )

        detail_inputs.append(
            GrantDetailCreateInput(
                operation_id=operation_id,
                source_id=source.id,
                source_url=listing.discovered_url,
                raw_payload=extracted_data,
                template_id=item["template_id"],
                template_version=(
                    item["template_version"]
                    if item["template_version"] is not None
                    else 1
                ),
                listing_id=listing.id,
                opportunity_group_id=group_id,
                image_url=_sanitize_http_url(item["image_url"]),
                title_language=lang_res.title_language,
                body_language=lang_res.body_language,
                language_confidence=lang_res.overall_confidence,
                link_verification_status=link_verification_status,
                final_application_url=validated_app_url,
                has_attachment=has_attachment,
                attachment_s3_key=attachment_s3_key,
                attachment_metadata=attachment_metadata,
                status="pending",
            )
        )
        listing_ids.append(listing.id)

    return await _persist_details_batch(
        repository=repository,
        detail_inputs=detail_inputs,
        listing_ids=listing_ids,
    )


# [OMA-W008-T003] Crawl Level 2 detail pages with batch pagination drainage loop
async def crawl_details_phase(
    crawler_service: CrawlerService,
    language_classifier: LanguageClassifierService,
    document_ingestion: DocumentIngestionService | None,
    repository: ScrapingRepository,
    operation_id: str,
    source: Any,
    config: Any,
    operation_token: asyncio.Event | None,
    source_token: asyncio.Event | None,
    template_engine: Any = None,
) -> int:
    """Crawls Level 2 detail pages for pending listings and stores raw_grant_details."""
    crawler_limit = getattr(crawler_service, "max_concurrent_crawls", None)
    if crawler_limit is None:
        crawler_limit = getattr(config, "max_concurrent_crawls", 8) if config else 8
    max_concurrent = max(1, int(crawler_limit or 8))
    supports_block_heavy_assets = _supports_kwarg(
        crawler_service.crawl_page, "block_heavy_assets"
    )
    supports_rate_limit_delay = _supports_kwarg(
        crawler_service.crawl_page, "rate_limit_delay_sec"
    )
    rate_limit_delay_sec = (
        getattr(config, "rate_limit_delay_sec", None) if config else None
    )

    extracted_count = 0
    seen_ids: set[str] = set()
    group_map: dict[str, str] = {}
    url_val_sem = asyncio.Semaphore(URL_VALIDATION_CONCURRENCY)

    async with _create_stateless_http_client(timeout=10.0) as shared_client:
        while True:
            # Check cancellation tokens
            if (operation_token and operation_token.is_set()) or (
                source_token is not None and source_token.is_set()
            ):
                raise asyncio.CancelledError(
                    f"Details crawl halted for source {source.id}"
                )

            if hasattr(repository, "get_pending_raw_listings"):
                pending_listings = await repository.get_pending_raw_listings(
                    source.id, limit=100
                )
            else:
                pending_listings = await repository.get_pending_listings_for_source(
                    source.id, limit=100
                )

            new_listings = [
                item for item in pending_listings if item.id not in seen_ids
            ]
            if not new_listings:
                break

            for item in new_listings:
                seen_ids.add(item.id)

            work_queue: asyncio.Queue[Any] = asyncio.Queue()
            for item in new_listings:
                work_queue.put_nowait(item)

            result_queue: asyncio.Queue[tuple[Any, Any, BaseException | None]] = (
                asyncio.Queue(maxsize=DETAIL_QUEUE_MAXSIZE)
            )
            consumer_exited_event = asyncio.Event()

            async def _fetch_worker(
                w_queue: asyncio.Queue[Any] = work_queue,
                r_queue: asyncio.Queue[
                    tuple[Any, Any, BaseException | None]
                ] = result_queue,
            ) -> None:
                while True:
                    try:
                        listing = w_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return

                    if (operation_token and operation_token.is_set()) or (
                        source_token is not None and source_token.is_set()
                    ):
                        raise asyncio.CancelledError(
                            f"Details crawl halted for source {source.id}"
                        )

                    logger.info(
                        "Crawling detail page: %s (listing: %s)",
                        listing.discovered_url,
                        listing.id,
                    )

                    crawl_kwargs: dict[str, Any] = {
                        "url": listing.discovered_url,
                        "unhide_tabs": (
                            getattr(config, "has_multi_tab_details", False)
                            if config
                            else False
                        ),
                        "has_multi_page": (
                            getattr(config, "has_multi_page_details", False)
                            if config
                            else False
                        ),
                        "subpage_selector": (
                            getattr(config, "subpage_pagination_selector", None)
                            if config
                            else None
                        ),
                        "wait_for_selector": (
                            getattr(config, "wait_for_selector", None)
                            if config
                            else None
                        ),
                        "page_timeout_sec": (
                            getattr(config, "page_timeout_sec", None)
                            if config
                            else None
                        ),
                        "root_listing_id": listing.id,
                    }
                    if supports_block_heavy_assets:
                        crawl_kwargs["block_heavy_assets"] = True
                    if supports_rate_limit_delay:
                        crawl_kwargs["rate_limit_delay_sec"] = rate_limit_delay_sec

                    try:
                        crawl_res = await crawler_service.crawl_page(**crawl_kwargs)
                    except (
                        asyncio.CancelledError,
                        RateLimitedCooldownError,
                        ScrapingRateLimitedCooldownError,
                    ):
                        raise
                    except Exception as exc:
                        await r_queue.put((listing, None, exc))
                    else:
                        await r_queue.put((listing, crawl_res, None))

            async def _run_producers(
                w_queue: asyncio.Queue[Any] = work_queue,
                r_queue: asyncio.Queue[
                    tuple[Any, Any, BaseException | None]
                ] = result_queue,
                exited_event: asyncio.Event = consumer_exited_event,
            ) -> None:
                num_workers = min(max_concurrent, w_queue.qsize() or 1)
                worker_tasks = [
                    asyncio.create_task(_fetch_worker()) for _ in range(num_workers)
                ]
                try:
                    await asyncio.gather(*worker_tasks)
                except asyncio.CancelledError as cancel_err:
                    for wt in worker_tasks:
                        if not wt.done():
                            wt.cancel()
                    await asyncio.gather(*worker_tasks, return_exceptions=True)
                    if not exited_event.is_set():
                        await r_queue.put((_CANCELLED, None, cancel_err))
                    return
                except Exception as prod_err:
                    for wt in worker_tasks:
                        if not wt.done():
                            wt.cancel()
                    await asyncio.gather(*worker_tasks, return_exceptions=True)
                    if not exited_event.is_set():
                        await r_queue.put((_CANCELLED, None, prod_err))
                    return
                await r_queue.put((_DONE, None, None))

            producer_task = asyncio.create_task(_run_producers())
            pending_chunk: list[dict[str, Any]] = []

            async def _flush_pending_chunk(
                chunk_ref: list[dict[str, Any]] = pending_chunk,
            ) -> None:
                nonlocal extracted_count
                if not chunk_ref:
                    return
                chunk_to_flush = list(chunk_ref)
                chunk_ref.clear()
                extracted_count += await _flush_details_chunk(
                    chunk=chunk_to_flush,
                    repository=repository,
                    document_ingestion=document_ingestion,
                    operation_id=operation_id,
                    source=source,
                    group_map=group_map,
                    shared_client=shared_client,
                    url_val_sem=url_val_sem,
                )

            try:
                while True:
                    if (operation_token and operation_token.is_set()) or (
                        source_token is not None and source_token.is_set()
                    ):
                        await _flush_pending_chunk()
                        raise asyncio.CancelledError(
                            f"Details crawl halted for source {source.id}"
                        )

                    listing, crawl_res, fetch_exc = await result_queue.get()
                    if listing is _DONE:
                        break
                    if listing is _CANCELLED:
                        if fetch_exc is not None:
                            raise fetch_exc
                        raise asyncio.CancelledError(
                            f"Details crawl halted for source {source.id}"
                        )

                    if fetch_exc is not None:
                        if isinstance(
                            fetch_exc,
                            (
                                RateLimitedCooldownError,
                                ScrapingRateLimitedCooldownError,
                            ),
                        ):
                            raise fetch_exc
                        logger.warning(
                            "Extraction failed for listing %s (%s): %s",
                            listing.id,
                            listing.discovered_url,
                            fetch_exc,
                        )
                        err_code = getattr(
                            fetch_exc, "code", "ERR_DETAIL_EXTRACTION_FAILED"
                        )
                        await repository.record_listing_failure(
                            listing_id=listing.id,
                            error_message=str(fetch_exc),
                            error_code=err_code,
                            max_retries=3,
                        )
                        continue

                    try:
                        extracted_item = await _extract_single_listing_payload(
                            listing=listing,
                            crawl_res=crawl_res,
                            source=source,
                            template_engine=template_engine,
                            language_classifier=language_classifier,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "Extraction failed for listing %s (%s): %s",
                            listing.id,
                            listing.discovered_url,
                            exc,
                        )
                        err_code = getattr(exc, "code", "ERR_DETAIL_EXTRACTION_FAILED")
                        await repository.record_listing_failure(
                            listing_id=listing.id,
                            error_message=str(exc),
                            error_code=err_code,
                            max_retries=3,
                        )
                        continue

                    pending_chunk.append(extracted_item)
                    if len(pending_chunk) >= DETAIL_BATCH_SIZE:
                        await _flush_pending_chunk()

                if pending_chunk:
                    await _flush_pending_chunk()
            finally:
                consumer_exited_event.set()
                if not producer_task.done():
                    producer_task.cancel()
                await asyncio.gather(producer_task, return_exceptions=True)
                if pending_chunk:
                    try:
                        await _flush_pending_chunk()
                    except asyncio.CancelledError:
                        logger.warning(
                            "Cancelled while flushing pending detail chunk for source %s",
                            source.id,
                        )
                    except Exception as flush_exc:
                        logger.warning(
                            "Failed to flush pending detail chunk on exit for source %s: %s",
                            source.id,
                            flush_exc,
                        )

    return extracted_count


# [OMA-W008-T003] Backward compatible alias
_crawl_details_phase = crawl_details_phase
