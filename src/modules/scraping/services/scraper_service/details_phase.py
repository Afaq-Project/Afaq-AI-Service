# [OMA-W006-T009] Phase 2 Level 2 detail crawl implementation with DTO persistence

import asyncio
import logging
import re
import urllib.parse
import uuid
from typing import Any

from bs4 import BeautifulSoup

from src.modules.core.database.repositories.scraping_repository import (
    GrantDetailCreateInput,
    ScrapingRepository,
)
from src.modules.scraping.services.crawler_service import CrawlerService
from src.modules.scraping.services.document_ingestion_service import (
    DocumentIngestionService,
)
from src.modules.scraping.services.language_classifier_service import (
    LanguageClassifierService,
)
from src.modules.security.exceptions import (
    RateLimitedCooldownError,
    SecurityValidationError,
)

logger = logging.getLogger(__name__)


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


# [OMA-W007-T003] Prefix unused parameters to satisfy Sonar S1172 while keeping caller compatibility
async def resolve_opportunity_group_id(
    repository: ScrapingRepository,
    source_id: str,
    source_url: str,
    _title: str = "",
    _detected_language: str = "",
    alternate_links: list[str] | None = None,
    **_kwargs: Any,
) -> str:
    """Finds or creates a shared opportunity_group_id UUID for bilingual counterparts."""
    if alternate_links:
        for alt_url in alternate_links:
            existing = await repository.get_grant_detail_by_source_url(
                source_id=source_id, source_url=alt_url
            )
            if existing:
                if existing.opportunity_group_id:
                    return str(existing.opportunity_group_id)
                new_group_id = str(uuid.uuid4())
                await repository.link_opportunity_group(existing.id, new_group_id)
                return new_group_id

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
        existing = await repository.get_grant_detail_by_source_url(
            source_id=source_id, source_url=counterpart_url
        )
        if existing:
            if existing.opportunity_group_id:
                return str(existing.opportunity_group_id)
            new_group_id = str(uuid.uuid4())
            await repository.link_opportunity_group(existing.id, new_group_id)
            return new_group_id

    return str(uuid.uuid4())


def extract_details_from_html(html: str, source_url: str) -> dict[str, Any]:
    """Extracts structured and rich text details from scholarship HTML."""
    if not html:
        return {"url": source_url, "title": "", "body": ""}

    soup = BeautifulSoup(html, "html.parser")

    title = ""
    h1 = soup.find("h1")
    if h1:
        title = h1.get_text(strip=True)
    elif soup.title and soup.title.string:
        title = soup.title.string.strip()

    article = (
        soup.find("article")
        or soup.find("main")
        or soup.find(
            class_=re.compile(r"(entry-content|post-content|article-body|grant-detail)")
        )
        or soup.body
    )
    body_text = article.get_text(separator="\n", strip=True) if article else ""

    apply_url = None
    for a in soup.find_all("a", href=True):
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
    hero_img = soup.find(
        "img",
        class_=re.compile(r"(hero|featured|attachment|post-thumbnail)"),
    )
    if hero_img is not None and hasattr(hero_img, "get"):
        src_val = hero_img.get("src")
        if src_val:
            image_url = urllib.parse.urljoin(source_url, str(src_val))

    alternate_links: list[str] = []
    for link_tag in soup.find_all("link", rel=re.compile(r"alternate", re.I)):
        hreflang = str(link_tag.get("hreflang", "")).lower()
        if hreflang in ("ar", "en", "en-us", "ar-sa") and link_tag.get("href"):
            alternate_links.append(
                urllib.parse.urljoin(source_url, str(link_tag["href"]))
            )
    for a_tag in soup.find_all("a", href=True):
        cls_name = (
            " ".join(a_tag.get("class", []))
            if isinstance(a_tag.get("class"), list)
            else str(a_tag.get("class", ""))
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
    rate_limit_delay = (
        float(getattr(config, "rate_limit_delay_sec", 1.0) or 1.0) if config else 1.0
    )
    extracted_count = 0
    seen_ids: set[str] = set()

    while True:
        # Check cancellation tokens
        if (operation_token and operation_token.is_set()) or (
            source_token is not None and source_token.is_set()
        ):
            raise asyncio.CancelledError(f"Details crawl halted for source {source.id}")

        if hasattr(repository, "get_pending_raw_listings"):
            pending_listings = await repository.get_pending_raw_listings(
                source.id, limit=100
            )
        else:
            pending_listings = await repository.get_pending_listings_for_source(
                source.id, limit=100
            )

        new_listings = [item for item in pending_listings if item.id not in seen_ids]
        if not new_listings:
            break

        for listing in new_listings:
            seen_ids.add(listing.id)

            # Re-check cancellation tokens inside inner loop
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

            try:
                crawl_res = await crawler_service.crawl_page(
                    url=listing.discovered_url,
                    unhide_tabs=(
                        getattr(config, "has_multi_tab_details", False)
                        if config
                        else False
                    ),
                    has_multi_page=(
                        getattr(config, "has_multi_page_details", False)
                        if config
                        else False
                    ),
                    subpage_selector=(
                        getattr(config, "subpage_pagination_selector", None)
                        if config
                        else None
                    ),
                    wait_for_selector=(
                        getattr(config, "wait_for_selector", None) if config else None
                    ),
                    page_timeout_sec=(
                        getattr(config, "page_timeout_sec", None) if config else None
                    ),
                    root_listing_id=listing.id,
                )

                extracted_data = None
                template_id = None
                template_version = None
                if template_engine is not None:
                    try:
                        matched = await template_engine.get_or_synthesize_template(
                            source_id=source.id,
                            level=2,
                            html=crawl_res.html,
                            layout_signature=f"{getattr(source, 'url', '')}_detail",
                        )
                        if matched is not None:
                            res = template_engine.extract_with_template(
                                crawl_res.html, matched
                            )
                            data = getattr(res, "data", None) or {}
                            if isinstance(data, dict):
                                extracted_data = data
                                template_id = getattr(matched, "id", None)
                                template_version = getattr(matched, "version", None)
                    except Exception as exc:
                        logger.warning("Template extraction failed, falling back: %s", exc)
                if not extracted_data:
                    extracted_data = extract_details_from_html(
                        crawl_res.html, listing.discovered_url
                    )

                # Validate against extraction contract
                from src.modules.scraping.extraction_contract import (
                    RAW_OPPORTUNITY_PAYLOAD_VERSION,
                    RawOpportunityPayload,
                )

                extracted_data.setdefault("source_url", listing.discovered_url)
                if "body" in extracted_data and "description" not in extracted_data:
                    extracted_data["description"] = extracted_data.pop("body")
                if "content" in extracted_data and "description" not in extracted_data:
                    extracted_data["description"] = extracted_data.pop("content")
                if "application_url" in extracted_data and "application_url_candidate" not in extracted_data:
                    extracted_data["application_url_candidate"] = extracted_data.pop("application_url")
                if "application_link" in extracted_data and "application_url_candidate" not in extracted_data:
                    extracted_data["application_url_candidate"] = extracted_data.pop("application_link")
                if "deadline" in extracted_data and "deadline_raw" not in extracted_data:
                    extracted_data["deadline_raw"] = extracted_data.pop("deadline")
                _image_url = extracted_data.get("image_url")
                _alternate_links = extracted_data.get("alternate_links", []) or []

                for _k in ("url", "image_url", "alternate_links", "body", "content", "application_url", "application_link", "field_results", "_field_results"):
                    extracted_data.pop(_k, None)
                extracted_data["schema_version"] = RAW_OPPORTUNITY_PAYLOAD_VERSION
                RawOpportunityPayload.model_validate(extracted_data)

                lang_res = language_classifier.classify_opportunity(
                    title=extracted_data.get("title"),
                    description=extracted_data.get("description"),
                )

                # [OMA-W007-T003]
                group_id = await resolve_opportunity_group_id(
                    repository=repository,
                    source_id=source.id,
                    source_url=listing.discovered_url,
                    _title=extracted_data.get("title", ""),
                    _detected_language=lang_res.overall_language,
                    alternate_links=_alternate_links,
                )

                attachment_s3_key: str | None = None
                attachment_metadata: dict[str, Any] | None = None
                has_attachment = False
                app_url = extracted_data.get("application_url_candidate") or extracted_data.get("application_url")
                validated_app_url = None
                link_verification_status = "unverified"
                if app_url:
                    try:
                        from src.modules.security.services.link_validator_service import (
                            LinkValidatorService,
                        )

                        val = await LinkValidatorService.validate_url(
                            app_url, allow_redirects=True
                        )
                        # Only a validated canonical URL may be published as final_application_url
                        canonical_url = val.canonical_url
                        if canonical_url:
                            validated_app_url = canonical_url
                            link_verification_status = "valid"
                        else:
                            validated_app_url = None
                            link_verification_status = "invalid"
                    except RateLimitedCooldownError:
                        # Rate limiting / cooldown: link could not be verified, not proven invalid
                        validated_app_url = None
                        link_verification_status = "unverified"
                    except SecurityValidationError:
                        # Explicit security / URL validation rejection
                        validated_app_url = None
                        link_verification_status = "invalid"
                    except Exception:
                        # Unexpected error: link could not be verified, not proven invalid
                        validated_app_url = None
                        link_verification_status = "unverified"
                if app_url and is_downloadable_document(app_url) and document_ingestion:
                    try:
                        doc_res = await document_ingestion.ingest_document(
                            attachment_url=app_url,
                            source_id=source.id,
                        )
                        attachment_s3_key = doc_res.s3_key
                        attachment_metadata = doc_res.to_dict()
                        has_attachment = True
                    except Exception as doc_exc:
                        logger.warning(
                            "Attachment ingestion failed for %s: %s",
                            app_url,
                            doc_exc,
                        )

                # Persist raw grant detail using GrantDetailCreateInput DTO
                detail_input = GrantDetailCreateInput(
                    operation_id=operation_id,
                    source_id=source.id,
                    source_url=listing.discovered_url,
                    raw_payload=extracted_data,
                    template_id=template_id,
                    template_version=template_version if template_version is not None else 1,
                    listing_id=listing.id,
                    opportunity_group_id=group_id,
                    image_url=_image_url,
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
                await repository.create_grant_detail(detail_input)

                await repository.mark_listing_extracted(listing.id)
                extracted_count += 1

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

            if rate_limit_delay > 0:
                await asyncio.sleep(rate_limit_delay)

    return extracted_count


# [OMA-W008-T003] Backward compatible alias
_crawl_details_phase = crawl_details_phase
