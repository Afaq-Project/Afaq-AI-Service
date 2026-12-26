"""Deterministic unit tests for Feature 3 T-1.2 in crawl_details_phase.

Covers:
  - raw_payload passed to create_grant_detail always carries schema_version == "1.0";
  - no application URL -> link_verification_status == "unverified", final_application_url is None;
  - LinkValidatorService success -> only canonical URL persisted, status == "valid";
  - validator failure / empty canonical URL -> candidate not persisted, status == "invalid".

No network, no DB, no sleeps. LinkValidatorService.validate_url is mocked at the
class boundary; asyncio.sleep is stubbed.
"""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.modules.core.database.repositories.scraping_repository import (
    GrantDetailCreateInput,
)
from src.modules.scraping.extraction_contract import RAW_OPPORTUNITY_PAYLOAD_VERSION
from src.modules.scraping.services.crawler_service import CrawlResult
from src.modules.scraping.services.language_classifier_service import (
    OpportunityLanguageResult,
)
from src.modules.scraping.services.scraper_service import (
    details_phase as details_phase_module,
)
from src.modules.scraping.services.scraper_service.details_phase import (
    crawl_details_phase,
)
from src.modules.security.exceptions import InvalidUrlSyntaxError
from src.modules.security.models import ValidatedUrl
from src.modules.security.services.link_validator_service import LinkValidatorService

SOURCE_ID = "source-1"
SOURCE_URL = "https://example.com/scholarships/1"
LISTING_ID = "listing-1"
OPERATION_ID = "op-1"
APP_URL = "https://apply.example.org/form"
CANONICAL_URL = "https://apply.example.org/canonical-form"

HTML_NO_APP_URL = (
    "<html><head><title>Fallback Title</title></head>"
    "<body><h1>Test Scholarship</h1>"
    "<article>Fully funded research scholarship description.</article>"
    "</body></html>"
)

HTML_WITH_APP_URL = (
    "<html><head><title>Fallback Title</title></head>"
    "<body><h1>Test Scholarship</h1>"
    "<article>Fully funded research scholarship description.</article>"
    f'<a href="{APP_URL}">Apply now</a>'
    "</body></html>"
)


class _FakeCrawlerService:
    def __init__(self, html: str) -> None:
        self._html = html

    async def crawl_page(self, **_kwargs: Any) -> CrawlResult:
        return CrawlResult(
            url=SOURCE_URL,
            canonical_url=SOURCE_URL,
            status_code=200,
            html=self._html,
        )


class _FakeLanguageClassifier:
    def classify_opportunity(
        self, title: str | None, description: str | None
    ) -> OpportunityLanguageResult:
        return OpportunityLanguageResult(
            title_language="en",
            title_confidence=1.0,
            body_language="en",
            body_confidence=1.0,
            overall_language="en",
            overall_confidence=1.0,
            is_low_confidence=False,
        )


class _FakeRepository:
    def __init__(self) -> None:
        self._listing = SimpleNamespace(id=LISTING_ID, discovered_url=SOURCE_URL)
        self._served_pending = False
        self.created_details: list[GrantDetailCreateInput] = []
        self.marked_extracted: list[str] = []
        self.failures: list[dict[str, Any]] = []

    async def get_pending_raw_listings(
        self, source_id: str, limit: int = 100
    ) -> list[Any]:
        if self._served_pending:
            return []
        self._served_pending = True
        return [self._listing]

    async def get_grant_detail_by_source_url(
        self, source_id: str, source_url: str
    ) -> None:
        return None

    async def link_opportunity_group(self, listing_id: str, group_id: str) -> None:
        return None

    async def create_grant_detail(self, detail_input: GrantDetailCreateInput) -> None:
        self.created_details.append(detail_input)

    async def mark_listing_extracted(self, listing_id: str) -> None:
        self.marked_extracted.append(listing_id)

    async def record_listing_failure(
        self,
        listing_id: str,
        error_message: str,
        error_code: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.failures.append(
            {
                "listing_id": listing_id,
                "error_message": error_message,
                "error_code": error_code,
                "max_retries": max_retries,
            }
        )


async def _noop_sleep(_delay: float) -> None:
    return None


async def _run_crawl(
    monkeypatch: pytest.MonkeyPatch,
    *,
    html: str,
    validator: Any = None,
) -> tuple[_FakeRepository, int]:
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)
    if validator is not None:
        monkeypatch.setattr(LinkValidatorService, "validate_url", validator)

    repository = _FakeRepository()
    extracted_count = await crawl_details_phase(
        crawler_service=_FakeCrawlerService(html),
        language_classifier=_FakeLanguageClassifier(),
        document_ingestion=None,
        repository=repository,
        operation_id=OPERATION_ID,
        source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
        config=None,
        operation_token=None,
        source_token=None,
    )
    return repository, extracted_count


async def test_raw_payload_passed_to_create_grant_detail_includes_schema_version_1_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, extracted_count = await _run_crawl(monkeypatch, html=HTML_NO_APP_URL)

    assert extracted_count == 1
    assert repository.failures == []
    assert repository.marked_extracted == [LISTING_ID]
    assert len(repository.created_details) == 1

    raw_payload = repository.created_details[0].raw_payload
    assert raw_payload["schema_version"] == "1.1"
    assert raw_payload["schema_version"] == RAW_OPPORTUNITY_PAYLOAD_VERSION


async def test_crawl_details_phase_populates_v1_1_template_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Level 2 template v1.1 scalar and list fields validate and persist with schema_version 1.1."""
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    repository = _AtomicBatchFakeRepository(
        [SimpleNamespace(id=LISTING_ID, discovered_url=SOURCE_URL)]
    )

    class _V11TemplateEngine:
        async def get_or_synthesize_template(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(id="tpl-v11", version=2)

        def extract_with_template(self, _html: str, _tpl: Any) -> Any:
            return SimpleNamespace(
                data={
                    "title": "DAAD Masters Fellowship",
                    "description": "Full funding in Germany.",
                    "min_gpa_raw": "3.0/4.0",
                    "required_languages_raw": ["English", "German"],
                    "required_tests_raw": ["IELTS 6.5"],
                    "funding_type_raw": "Fully Funded",
                    "benefits_raw": ["Tuition waiver", "Monthly stipend"],
                    "field_results": {"title": True},
                    "_field_results": {"title": True},
                }
            )

    class _SimpleCrawler:
        max_concurrent_crawls = 1

        async def crawl_page(self, *, url: str, **_kwargs: Any) -> CrawlResult:
            return CrawlResult(
                url=url, canonical_url=url, status_code=200, html=HTML_NO_APP_URL
            )

    extracted = await crawl_details_phase(
        crawler_service=_SimpleCrawler(),  # type: ignore[arg-type]
        language_classifier=_FakeLanguageClassifier(),  # type: ignore[arg-type]
        document_ingestion=None,
        repository=repository,  # type: ignore[arg-type]
        operation_id=OPERATION_ID,
        source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
        config=None,
        operation_token=None,
        source_token=None,
        template_engine=_V11TemplateEngine(),
    )

    assert extracted == 1
    assert repository.failures == []
    raw_payload = repository.atomic_batches[0][0][0].raw_payload
    assert raw_payload["schema_version"] == "1.1"
    assert raw_payload["min_gpa_raw"] == "3.0/4.0"
    assert raw_payload["required_languages_raw"] == ["English", "German"]
    assert raw_payload["required_tests_raw"] == ["IELTS 6.5"]
    assert raw_payload["funding_type_raw"] == "Fully Funded"
    assert raw_payload["benefits_raw"] == ["Tuition waiver", "Monthly stipend"]
    assert raw_payload["age_requirement_raw"] is None


async def test_no_app_url_yields_unverified_and_no_final_application_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validator_calls: list[Any] = []

    async def spy_validate(*args: Any, **kwargs: Any) -> ValidatedUrl:
        validator_calls.append((args, kwargs))
        raise AssertionError("LinkValidatorService must not be called without app URL")

    repository, _ = await _run_crawl(
        monkeypatch, html=HTML_NO_APP_URL, validator=spy_validate
    )

    assert len(repository.created_details) == 1
    detail = repository.created_details[0]
    assert detail.link_verification_status == "unverified"
    assert detail.final_application_url is None
    assert validator_calls == []
    assert repository.failures == []


async def test_validator_success_persists_only_canonical_url_and_valid_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validator_calls: list[dict[str, Any]] = []

    async def fake_validate(
        raw_url: str, allow_redirects: bool = True, **kwargs: Any
    ) -> ValidatedUrl:
        validator_calls.append(
            {"raw_url": raw_url, "allow_redirects": allow_redirects, **kwargs}
        )
        return ValidatedUrl(
            original_url=raw_url,
            canonical_url=CANONICAL_URL,
            scheme="https",
            host="apply.example.org",
            port=443,
            resolved_ip="93.184.216.34",
            is_https=True,
            dns_pinned_rule="MAP apply.example.org 93.184.216.34",
        )

    repository, _ = await _run_crawl(
        monkeypatch, html=HTML_WITH_APP_URL, validator=fake_validate
    )

    assert len(repository.created_details) == 1
    detail = repository.created_details[0]
    assert detail.link_verification_status == "valid"
    assert detail.final_application_url == CANONICAL_URL
    assert detail.final_application_url != APP_URL
    # Raw candidate preserved verbatim in raw_payload; only canonical is persisted as final.
    assert detail.raw_payload["application_url_candidate"] == APP_URL
    assert len(validator_calls) == 1
    assert validator_calls[0]["raw_url"] == APP_URL
    assert validator_calls[0]["allow_redirects"] is True
    assert repository.failures == []


@pytest.mark.parametrize("failure_mode", ["exception", "empty_canonical"])
async def test_validator_failure_or_empty_canonical_does_not_persist_candidate(
    monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    async def failing_validate(
        raw_url: str, allow_redirects: bool = True, **kwargs: Any
    ) -> ValidatedUrl:
        if failure_mode == "exception":
            raise InvalidUrlSyntaxError(
                f"Failed to resolve host '{raw_url}'",
                error_code="ERR_INVALID_URL_SYNTAX",
            )
        return ValidatedUrl(
            original_url=raw_url,
            canonical_url="",
            scheme="https",
            host="apply.example.org",
            port=443,
            resolved_ip="93.184.216.34",
            is_https=True,
            dns_pinned_rule="MAP apply.example.org 93.184.216.34",
        )

    repository, _ = await _run_crawl(
        monkeypatch, html=HTML_WITH_APP_URL, validator=failing_validate
    )

    assert len(repository.created_details) == 1
    detail = repository.created_details[0]
    # Candidate app URL must not be persisted as final_application_url.
    assert detail.final_application_url is None
    assert detail.final_application_url != APP_URL
    # Current production mapping: exception -> "invalid", empty canonical -> "invalid".
    assert detail.link_verification_status == "invalid"
    assert detail.link_verification_status != "valid"
    assert repository.failures == []


class _BatchFakeRepository:
    def __init__(self, listings: list[Any]) -> None:
        self._listings = listings
        self._served = False
        self.batch_creates: list[list[GrantDetailCreateInput]] = []
        self.batch_marks: list[list[str]] = []
        self.batch_url_lookups: list[list[str]] = []
        self.failures: list[dict[str, Any]] = []

    async def get_pending_raw_listings(
        self, source_id: str, limit: int = 100
    ) -> list[Any]:
        if self._served:
            return []
        self._served = True
        return list(self._listings)

    async def get_grant_details_by_source_urls(
        self, source_id: str, source_urls: list[str]
    ) -> list[Any]:
        self.batch_url_lookups.append(list(source_urls))
        return []

    async def create_grant_details_batch(
        self, details: list[GrantDetailCreateInput]
    ) -> int:
        self.batch_creates.append(list(details))
        return len(details)

    async def mark_listings_extracted_batch(self, listing_ids: list[str]) -> int:
        self.batch_marks.append(list(listing_ids))
        return len(listing_ids)

    async def record_listing_failure(
        self,
        listing_id: str,
        error_message: str,
        error_code: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.failures.append(
            {
                "listing_id": listing_id,
                "error_message": error_message,
                "error_code": error_code,
                "max_retries": max_retries,
            }
        )


async def test_crawl_details_phase_async_queue_batch_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies producer/consumer queue flushes chunks via batch repository methods."""
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)
    monkeypatch.setattr(details_phase_module, "DETAIL_BATCH_SIZE", 2)

    listings = [
        SimpleNamespace(id="l-1", discovered_url="https://example.com/en/grants/1"),
        SimpleNamespace(id="l-2", discovered_url="https://example.com/en/grants/2"),
        SimpleNamespace(id="l-3", discovered_url="https://example.com/en/grants/3"),
    ]
    seen_block_heavy_assets: list[bool] = []

    class _BatchCrawler:
        max_concurrent_crawls = 2

        async def crawl_page(
            self, *, url: str, block_heavy_assets: bool = False, **_kwargs: Any
        ) -> CrawlResult:
            seen_block_heavy_assets.append(block_heavy_assets)
            return CrawlResult(
                url=url,
                canonical_url=url,
                status_code=200,
                html=HTML_NO_APP_URL,
            )

    repository = _BatchFakeRepository(listings)
    extracted_count = await crawl_details_phase(
        crawler_service=_BatchCrawler(),  # type: ignore[arg-type]
        language_classifier=_FakeLanguageClassifier(),  # type: ignore[arg-type]
        document_ingestion=None,
        repository=repository,  # type: ignore[arg-type]
        operation_id=OPERATION_ID,
        source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
        config=None,
        operation_token=None,
        source_token=None,
    )

    assert extracted_count == 3
    assert repository.failures == []
    assert seen_block_heavy_assets == [True, True, True]
    assert [len(batch) for batch in repository.batch_creates] == [2, 1]
    assert [len(ids) for ids in repository.batch_marks] == [2, 1]
    assert {lid for batch in repository.batch_marks for lid in batch} == {
        "l-1",
        "l-2",
        "l-3",
    }
    # Bilingual counterpart URLs derived from /en/ paths triggered batch URL lookup.
    assert len(repository.batch_url_lookups) == 2


async def test_crawl_details_phase_partial_failure_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies one failing listing is recorded in DLQ while sibling succeeds."""
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    listings = [
        SimpleNamespace(
            id="listing-ok", discovered_url="https://example.com/grants/ok"
        ),
        SimpleNamespace(
            id="listing-fail", discovered_url="https://example.com/grants/fail"
        ),
    ]

    class _PartialFailCrawler:
        max_concurrent_crawls = 2

        async def crawl_page(self, *, url: str, **_kwargs: Any) -> CrawlResult:
            if url.endswith("/fail"):
                raise RuntimeError("Simulated detail crawl failure")
            return CrawlResult(
                url=url,
                canonical_url=url,
                status_code=200,
                html=HTML_NO_APP_URL,
            )

    repository = _BatchFakeRepository(listings)
    extracted_count = await crawl_details_phase(
        crawler_service=_PartialFailCrawler(),  # type: ignore[arg-type]
        language_classifier=_FakeLanguageClassifier(),  # type: ignore[arg-type]
        document_ingestion=None,
        repository=repository,  # type: ignore[arg-type]
        operation_id=OPERATION_ID,
        source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
        config=None,
        operation_token=None,
        source_token=None,
    )

    assert extracted_count == 1
    assert len(repository.batch_creates) == 1
    assert len(repository.batch_creates[0]) == 1
    assert repository.batch_creates[0][0].listing_id == "listing-ok"
    assert repository.batch_marks == [["listing-ok"]]
    assert len(repository.failures) == 1
    assert repository.failures[0]["listing_id"] == "listing-fail"
    assert "Simulated detail crawl failure" in repository.failures[0]["error_message"]


class _AtomicBatchFakeRepository:
    def __init__(self, listings: list[Any]) -> None:
        self._listings = listings
        self._served = False
        self.atomic_batches: list[tuple[list[GrantDetailCreateInput], list[str]]] = []
        self.legacy_calls: list[str] = []
        self.failures: list[dict[str, Any]] = []

    async def get_pending_raw_listings(
        self, source_id: str, limit: int = 100
    ) -> list[Any]:
        if self._served:
            return []
        self._served = True
        return list(self._listings)

    async def get_grant_details_by_source_urls(
        self, source_id: str, source_urls: list[str]
    ) -> list[Any]:
        return []

    async def persist_grant_details_batch(
        self, details: list[GrantDetailCreateInput], listing_ids: list[str]
    ) -> int:
        self.atomic_batches.append((list(details), list(listing_ids)))
        return len(details)

    async def create_grant_details_batch(
        self, details: list[GrantDetailCreateInput]
    ) -> int:
        self.legacy_calls.append("create_grant_details_batch")
        return len(details)

    async def mark_listings_extracted_batch(self, listing_ids: list[str]) -> int:
        self.legacy_calls.append("mark_listings_extracted_batch")
        return len(listing_ids)

    async def create_grant_detail(self, detail_input: GrantDetailCreateInput) -> None:
        self.legacy_calls.append("create_grant_detail")

    async def mark_listing_extracted(self, listing_id: str) -> None:
        self.legacy_calls.append("mark_listing_extracted")

    async def record_listing_failure(
        self,
        listing_id: str,
        error_message: str,
        error_code: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.failures.append(
            {
                "listing_id": listing_id,
                "error_message": error_message,
                "error_code": error_code,
            }
        )


async def test_crawl_details_phase_uses_atomic_persist_without_duplicate_inserts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uses persist_grant_details_batch exclusively without falling back to duplicate inserts."""
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    listings = [
        SimpleNamespace(id="l-1", discovered_url="https://example.com/grants/1"),
        SimpleNamespace(id="l-2", discovered_url="https://example.com/grants/2"),
    ]
    repository = _AtomicBatchFakeRepository(listings)

    class _SimpleCrawler:
        max_concurrent_crawls = 2

        async def crawl_page(self, *, url: str, **_kwargs: Any) -> CrawlResult:
            return CrawlResult(
                url=url, canonical_url=url, status_code=200, html=HTML_NO_APP_URL
            )

    extracted_count = await crawl_details_phase(
        crawler_service=_SimpleCrawler(),  # type: ignore[arg-type]
        language_classifier=_FakeLanguageClassifier(),  # type: ignore[arg-type]
        document_ingestion=None,
        repository=repository,  # type: ignore[arg-type]
        operation_id=OPERATION_ID,
        source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
        config=None,
        operation_token=None,
        source_token=None,
    )

    assert extracted_count == 2
    assert repository.legacy_calls == []
    assert len(repository.atomic_batches) == 1
    details, listing_ids = repository.atomic_batches[0]
    assert [d.listing_id for d in details] == ["l-1", "l-2"]
    assert listing_ids == ["l-1", "l-2"]
    assert repository.failures == []


async def test_crawl_details_phase_flushes_pending_chunk_on_token_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flushes already-extracted items in pending_chunk when source_token triggers cancellation."""
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)
    monkeypatch.setattr(details_phase_module, "DETAIL_BATCH_SIZE", 10)

    listings = [
        SimpleNamespace(id="l-1", discovered_url="https://example.com/grants/1"),
        SimpleNamespace(id="l-2", discovered_url="https://example.com/grants/2"),
    ]
    repository = _AtomicBatchFakeRepository(listings)
    source_token = asyncio.Event()
    l1_queued_in_chunk = asyncio.Event()

    class _SignalClassifier(_FakeLanguageClassifier):
        def classify_opportunity(
            self, title: str | None, description: str | None
        ) -> OpportunityLanguageResult:
            l1_queued_in_chunk.set()
            return super().classify_opportunity(title, description)

    class _CancelOnSecondCrawler:
        max_concurrent_crawls = 1

        async def crawl_page(self, *, url: str, **_kwargs: Any) -> CrawlResult:
            if url.endswith("/2"):
                await l1_queued_in_chunk.wait()
                source_token.set()
                raise asyncio.CancelledError("Source halted")
            return CrawlResult(
                url=url, canonical_url=url, status_code=200, html=HTML_NO_APP_URL
            )

    with pytest.raises(asyncio.CancelledError):
        await crawl_details_phase(
            crawler_service=_CancelOnSecondCrawler(),  # type: ignore[arg-type]
            language_classifier=_SignalClassifier(),  # type: ignore[arg-type]
            document_ingestion=None,
            repository=repository,  # type: ignore[arg-type]
            operation_id=OPERATION_ID,
            source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
            config=None,
            operation_token=None,
            source_token=source_token,
        )

    assert len(repository.atomic_batches) == 1
    flushed_details, flushed_ids = repository.atomic_batches[0]
    assert [d.listing_id for d in flushed_details] == ["l-1"]
    assert flushed_ids == ["l-1"]


async def test_crawl_details_phase_sanitizes_non_http_image_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strips javascript: and other non-HTTP image_url schemes to None while keeping https URLs."""
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    listings = [
        SimpleNamespace(id="l-js", discovered_url="https://example.com/grants/js"),
        SimpleNamespace(id="l-ok", discovered_url="https://example.com/grants/ok"),
    ]
    repository = _AtomicBatchFakeRepository(listings)

    class _ImageCrawler:
        max_concurrent_crawls = 2

        async def crawl_page(self, *, url: str, **_kwargs: Any) -> CrawlResult:
            img_src = (
                "javascript:alert(1)"
                if url.endswith("/js")
                else "https://cdn.example.org/hero.png"
            )
            html = (
                "<html><body><h1>Scholarship</h1>"
                f'<img class="hero" src="{img_src}" />'
                "<article>Description text.</article></body></html>"
            )
            return CrawlResult(url=url, canonical_url=url, status_code=200, html=html)

    class _JsImageTemplateEngine:
        async def get_or_synthesize_template(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(id="tpl-1", version=1)

        def extract_with_template(self, html: str, _tpl: Any) -> Any:
            if "javascript:alert(1)" in html:
                return SimpleNamespace(
                    data={
                        "title": "Scholarship",
                        "description": "Description text.",
                        "image_url": "javascript:alert(1)",
                    }
                )
            return SimpleNamespace(
                data={
                    "title": "Scholarship",
                    "description": "Description text.",
                    "image_url": "https://cdn.example.org/hero.png",
                }
            )

    extracted = await crawl_details_phase(
        crawler_service=_ImageCrawler(),  # type: ignore[arg-type]
        language_classifier=_FakeLanguageClassifier(),  # type: ignore[arg-type]
        document_ingestion=None,
        repository=repository,  # type: ignore[arg-type]
        operation_id=OPERATION_ID,
        source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
        config=None,
        operation_token=None,
        source_token=None,
        template_engine=_JsImageTemplateEngine(),
    )

    assert extracted == 2
    details_by_id = {d.listing_id: d for d in repository.atomic_batches[0][0]}
    assert details_by_id["l-js"].image_url is None
    assert details_by_id["l-ok"].image_url == "https://cdn.example.org/hero.png"


async def test_crawl_details_phase_skips_document_ingestion_when_link_not_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skips ingest_document when link_verification_status != 'valid' even for PDF URLs."""
    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    pdf_app_url = "https://apply.example.org/guidelines.pdf"
    html_pdf = (
        "<html><body><h1>PDF Grant</h1>"
        "<article>Full grant description.</article>"
        f'<a href="{pdf_app_url}">Apply PDF</a>'
        "</body></html>"
    )

    async def _invalid_validate(
        raw_url: str, allow_redirects: bool = True, **kwargs: Any
    ) -> ValidatedUrl:
        raise InvalidUrlSyntaxError(
            f"Rejected PDF host '{raw_url}'",
            error_code="ERR_INVALID_URL_SYNTAX",
        )

    monkeypatch.setattr(LinkValidatorService, "validate_url", _invalid_validate)

    mock_doc_ingestion = MagicMock()
    mock_doc_ingestion.ingest_document = AsyncMock()

    repository = _AtomicBatchFakeRepository(
        [SimpleNamespace(id=LISTING_ID, discovered_url=SOURCE_URL)]
    )

    class _PdfCrawler:
        max_concurrent_crawls = 1

        async def crawl_page(self, *, url: str, **_kwargs: Any) -> CrawlResult:
            return CrawlResult(
                url=url, canonical_url=url, status_code=200, html=html_pdf
            )

    extracted = await crawl_details_phase(
        crawler_service=_PdfCrawler(),  # type: ignore[arg-type]
        language_classifier=_FakeLanguageClassifier(),  # type: ignore[arg-type]
        document_ingestion=mock_doc_ingestion,
        repository=repository,  # type: ignore[arg-type]
        operation_id=OPERATION_ID,
        source=SimpleNamespace(id=SOURCE_ID, url="https://example.com"),
        config=None,
        operation_token=None,
        source_token=None,
    )

    assert extracted == 1
    mock_doc_ingestion.ingest_document.assert_not_awaited()
    persisted_detail = repository.atomic_batches[0][0][0]
    assert persisted_detail.link_verification_status == "invalid"
    assert persisted_detail.final_application_url is None
    assert persisted_detail.has_attachment is False
