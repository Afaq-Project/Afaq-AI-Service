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

import pytest

from src.modules.core.database.repositories.scraping_repository import (
    GrantDetailCreateInput,
)
from src.modules.scraping.extraction_contract import RAW_OPPORTUNITY_PAYLOAD_VERSION
from src.modules.scraping.services.crawler_service import CrawlResult
from src.modules.scraping.services.language_classifier_service import (
    OpportunityLanguageResult,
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


async def test_raw_payload_passed_to_create_grant_detail_includes_schema_version_1_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, extracted_count = await _run_crawl(
        monkeypatch, html=HTML_NO_APP_URL
    )

    assert extracted_count == 1
    assert repository.failures == []
    assert repository.marked_extracted == [LISTING_ID]
    assert len(repository.created_details) == 1

    raw_payload = repository.created_details[0].raw_payload
    assert raw_payload["schema_version"] == "1.0"
    assert raw_payload["schema_version"] == RAW_OPPORTUNITY_PAYLOAD_VERSION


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
