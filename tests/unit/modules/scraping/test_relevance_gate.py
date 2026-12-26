# Focused tests for Level 0 page_role explicitness (relevance_gate).

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from src.modules.scraping.services.discovery_service.onboarding import DiscoveryService
from src.modules.scraping.services.discovery_service.relevance_gate import (
    DetailTemplateDiscoveryOutput,
    PlatformDiscoveryOutput,
)


def _base(**overrides):
    data = {
        "is_opportunity_portal": True,
        "site_name": "Example",
        "domain": "example.edu",
    }
    data.update(overrides)
    return data


def test_legacy_catalog_true_infers_catalog() -> None:
    out = PlatformDiscoveryOutput.model_validate(_base(is_catalog_page=True))
    assert out.page_role == "catalog"
    assert out.is_catalog_page is True


def test_legacy_catalog_false_requires_explicit_role() -> None:
    with pytest.raises(ValidationError) as exc:
        PlatformDiscoveryOutput.model_validate(_base(is_catalog_page=False))
    assert "page_role is required" in str(exc.value)


def test_missing_catalog_and_role_requires_explicit_role() -> None:
    with pytest.raises(ValidationError) as exc:
        PlatformDiscoveryOutput.model_validate(_base())
    assert "page_role is required" in str(exc.value)


def test_explicit_homepage_not_guessed() -> None:
    out = PlatformDiscoveryOutput.model_validate(
        _base(page_role="homepage", is_catalog_page=False)
    )
    assert out.page_role == "homepage"
    assert out.is_catalog_page is False


def test_explicit_detail_not_guessed() -> None:
    out = PlatformDiscoveryOutput.model_validate(
        _base(page_role="detail", is_catalog_page=False)
    )
    assert out.page_role == "detail"
    assert out.is_catalog_page is False


def test_explicit_catalog_overrides_legacy_false() -> None:
    out = PlatformDiscoveryOutput.model_validate(
        _base(page_role="catalog", is_catalog_page=False)
    )
    assert out.page_role == "catalog"
    assert out.is_catalog_page is True


def test_role_aliases_normalize() -> None:
    cases = {
        "home": "homepage",
        "landing": "homepage",
        "listing": "catalog",
        "detail_page": "detail",
    }
    for raw, expected in cases.items():
        out = PlatformDiscoveryOutput.model_validate(_base(page_role=raw))
        assert out.page_role == expected


def test_invalid_role_rejected() -> None:
    with pytest.raises(ValidationError):
        PlatformDiscoveryOutput.model_validate(_base(page_role="unknown_role"))


def test_validation_alias_entry_page_type() -> None:
    out = PlatformDiscoveryOutput.model_validate(_base(entry_page_type="catalog"))
    assert out.page_role == "catalog"


_V1_1_DETAIL_SELECTOR_FIELDS = (
    "min_gpa_selector",
    "age_requirement_selector",
    "gender_requirement_selector",
    "country_scope_selector",
    "requires_completed_degree_selector",
    "experience_requirement_selector",
    "required_languages_selector",
    "required_tests_selector",
    "funding_type_selector",
    "benefits_selector",
)


def test_detail_template_discovery_optional_selectors_default_none() -> None:
    out = DetailTemplateDiscoveryOutput()
    for field_name in _V1_1_DETAIL_SELECTOR_FIELDS:
        assert getattr(out, field_name) is None


def test_detail_template_discovery_accepts_css_selectors() -> None:
    selectors = {field: f".{field}" for field in _V1_1_DETAIL_SELECTOR_FIELDS}
    out = DetailTemplateDiscoveryOutput(
        title_selector="h1.title",
        content_selector="article.body",
        deadline_selector=".deadline",
        application_link_selector="a.apply",
        **selectors,
    )
    for field_name, expected in selectors.items():
        assert getattr(out, field_name) == expected


@pytest.mark.asyncio
async def test_persist_templates_marks_core_required_and_optional_selectors_not_required() -> (
    None
):
    repo = MagicMock()
    repo.create_template = AsyncMock()
    service = DiscoveryService(repository=repo, crawler=MagicMock())

    discovery = PlatformDiscoveryOutput.model_validate(_base(page_role="detail"))
    detail = DetailTemplateDiscoveryOutput(
        title_selector="h1.title",
        content_selector="article.body",
        deadline_selector=".deadline",
        min_gpa_selector=".gpa",
        required_languages_selector=".langs li",
        benefits_selector=".benefits li",
    )

    await service._persist_templates(
        source_id="src-1",
        effective_domain="example.edu",
        discovery=discovery,
        detail_discovery=detail,
    )

    repo.create_template.assert_awaited_once()
    kwargs = repo.create_template.call_args.kwargs
    assert kwargs["level"] == 2
    schema = kwargs["template_schema"]
    assert "fields" in schema
    assert "selectors" not in schema
    assert schema["fields"] == {
        "title": {"selector": "h1.title", "required": True},
        "description": {"selector": "article.body", "required": True},
        "deadline_raw": {"selector": ".deadline", "required": False},
        "min_gpa_raw": {"selector": ".gpa", "required": False},
        "required_languages_raw": {"selector": ".langs li", "required": False},
        "benefits_raw": {"selector": ".benefits li", "required": False},
    }
