from typing import Literal

import pytest
from pydantic import ValidationError

from src.modules.scraping.extraction_contract import (
    LEVEL2_ALLOWED_FIELDS,
    MAX_TEXT_FIELD_LENGTH,
    RAW_OPPORTUNITY_PAYLOAD_VERSION,
    Level1TemplateContract,
    Level2TemplateContract,
    RawOpportunityPayload,
)


def test_raw_payload_defaults_and_forbid_unknown():
    assert RAW_OPPORTUNITY_PAYLOAD_VERSION == "1.1"
    payload = RawOpportunityPayload(
        source_url="https://example.com", schema_version="1.1"
    )
    assert payload.schema_version == "1.1"
    assert payload.title is None
    assert payload.eligible_countries == []
    assert payload.min_gpa_raw is None
    assert payload.age_requirement_raw is None
    assert payload.gender_requirement_raw is None
    assert payload.country_scope_raw is None
    assert payload.requires_completed_degree_raw is None
    assert payload.experience_requirement_raw is None
    assert payload.required_languages_raw == []
    assert payload.required_tests_raw == []
    assert payload.funding_type_raw is None
    assert payload.benefits_raw == []
    assert payload.source_url == "https://example.com"

    # extra="forbid" remains strict: unknown fields are rejected.
    assert RawOpportunityPayload.model_config.get("extra") == "forbid"
    with pytest.raises(ValidationError):
        RawOpportunityPayload(
            source_url="https://example.com",
            schema_version="1.0",
            unknown_field="x",
        )
    with pytest.raises(ValidationError):
        RawOpportunityPayload.model_validate(
            {
                "source_url": "https://example.com",
                "schema_version": "1.0",
                "unknown_field": "x",
            }
        )


def test_raw_payload_rejects_omitted_schema_version():
    with pytest.raises(ValidationError):
        RawOpportunityPayload(source_url="https://example.com")
    with pytest.raises(ValidationError):
        RawOpportunityPayload.model_validate({"source_url": "https://example.com"})


def test_raw_payload_schema_version_accepts_1_0_and_1_1_and_rejects_others():
    field = RawOpportunityPayload.model_fields["schema_version"]
    assert field.annotation == Literal["1.0", "1.1"]
    assert field.is_required()

    for supported in ("1.0", "1.1"):
        payload = RawOpportunityPayload(
            source_url="https://example.com", schema_version=supported
        )
        assert payload.schema_version == supported
        validated = RawOpportunityPayload.model_validate(
            {"source_url": "https://example.com", "schema_version": supported}
        )
        assert validated.schema_version == supported

    # Any unsupported schema version is rejected.
    for unsupported in (
        "2.0",
        "1.2",
        "0.9",
        "1",
        "1.0.0",
        "1.0 ",
        " 1.0",
        "1.1 ",
        "",
        "latest",
        None,
        1,
        1.0,
        1.1,
        True,
    ):
        with pytest.raises(ValidationError):
            RawOpportunityPayload(
                source_url="https://example.com", schema_version=unsupported
            )
        with pytest.raises(ValidationError):
            RawOpportunityPayload.model_validate(
                {"source_url": "https://example.com", "schema_version": unsupported}
            )


def test_level2_allowed_fields_matches_payload():
    payload_fields = set(RawOpportunityPayload.model_fields.keys())
    expected = payload_fields - {"schema_version"}

    # schema_version is never a Level 2 template field.
    assert "schema_version" not in LEVEL2_ALLOWED_FIELDS

    # LEVEL2_ALLOWED_FIELDS contains every RawOpportunityPayload field except schema_version.
    assert expected <= LEVEL2_ALLOWED_FIELDS
    for name in payload_fields:
        if name == "schema_version":
            assert name not in LEVEL2_ALLOWED_FIELDS
        else:
            assert name in LEVEL2_ALLOWED_FIELDS

    # No unknown fields are admitted.
    assert LEVEL2_ALLOWED_FIELDS == expected
    new_v1_1_fields = {
        "min_gpa_raw",
        "age_requirement_raw",
        "gender_requirement_raw",
        "country_scope_raw",
        "requires_completed_degree_raw",
        "experience_requirement_raw",
        "required_languages_raw",
        "required_tests_raw",
        "funding_type_raw",
        "benefits_raw",
    }
    assert new_v1_1_fields <= LEVEL2_ALLOWED_FIELDS


def test_level2_template_accepts_v1_1_fields_with_required_flags():
    tpl = Level2TemplateContract(
        fields={
            "title": {"selector": "h1", "extraction": "text", "required": True},
            "min_gpa_raw": {
                "selector": ".gpa",
                "extraction": "text",
                "required": False,
            },
            "required_languages_raw": {
                "selector": ".languages li",
                "extraction": "list",
                "required": False,
            },
            "benefits_raw": {
                "selector": ".benefits li",
                "extraction": "list",
                "required": False,
            },
        }
    )
    assert tpl.fields["title"].required is True
    assert tpl.fields["min_gpa_raw"].required is False


def test_level2_template_rejects_unknown_field():
    try:
        Level2TemplateContract(fields={"foo": {"selector": "h1", "extraction": "text"}})
        raised = False
    except Exception:
        raised = True
    assert raised


def test_level1_template_round_trip():
    tpl = Level1TemplateContract(
        container_selector=".card",
        title={"selector": "h2", "extraction": "text", "required": True},
        detail_url={"selector": "a", "extraction": "href", "required": True},
    )
    assert tpl.container_selector == ".card"
    assert tpl.title.required is True


_TEXTUAL_OPTIONAL_FIELDS = (
    "title",
    "description",
    "provider_institution_name",
    "opportunity_type_raw",
    "eligibility_text",
    "application_url_candidate",
    "funding_amount_raw",
    "funding_currency_raw",
    "funding_description",
    "deadline_raw",
    "min_gpa_raw",
    "age_requirement_raw",
    "gender_requirement_raw",
    "country_scope_raw",
    "requires_completed_degree_raw",
    "experience_requirement_raw",
    "funding_type_raw",
)

_TEXTUAL_LIST_FIELDS = (
    "eligible_countries",
    "study_locations",
    "education_levels",
    "majors",
    "special_statuses",
    "required_languages_raw",
    "required_tests_raw",
    "benefits_raw",
)


@pytest.mark.parametrize("field_name", _TEXTUAL_OPTIONAL_FIELDS)
def test_raw_payload_textual_fields_enforce_max_length(field_name: str) -> None:
    max_text = "x" * MAX_TEXT_FIELD_LENGTH
    payload = RawOpportunityPayload.model_validate(
        {
            "schema_version": "1.0",
            "source_url": "https://example.com",
            field_name: max_text,
        }
    )
    assert getattr(payload, field_name) == max_text

    with pytest.raises(ValidationError):
        RawOpportunityPayload.model_validate(
            {
                "schema_version": "1.0",
                "source_url": "https://example.com",
                field_name: "x" * (MAX_TEXT_FIELD_LENGTH + 1),
            }
        )


@pytest.mark.parametrize("field_name", _TEXTUAL_LIST_FIELDS)
def test_raw_payload_list_items_enforce_max_length(field_name: str) -> None:
    max_item = "y" * MAX_TEXT_FIELD_LENGTH
    payload = RawOpportunityPayload.model_validate(
        {
            "schema_version": "1.0",
            "source_url": "https://example.com",
            field_name: [max_item],
        }
    )
    assert getattr(payload, field_name) == [max_item]

    with pytest.raises(ValidationError):
        RawOpportunityPayload.model_validate(
            {
                "schema_version": "1.0",
                "source_url": "https://example.com",
                field_name: ["ok", "y" * (MAX_TEXT_FIELD_LENGTH + 1)],
            }
        )


@pytest.mark.parametrize(
    "valid_uri",
    [
        "https://example.com",
        "https://scholarships.example.org/programs/2026?track=stem#eligibility",
    ],
)
def test_raw_payload_accepts_and_preserves_valid_source_url(valid_uri: str) -> None:
    payload = RawOpportunityPayload(schema_version="1.0", source_url=valid_uri)
    assert isinstance(payload.source_url, str)
    assert payload.source_url == valid_uri


@pytest.mark.parametrize(
    "invalid_uri",
    [
        "",
        "   ",
        "not-a-uri",
        "/relative/path",
        "https://",
        " https://example.com",
        "https://example.com ",
        "http://ex ample.com/test",
        "https://example.com/" + ("a" * (MAX_TEXT_FIELD_LENGTH - 19)),
    ],
)
def test_raw_payload_rejects_empty_invalid_or_oversized_source_url(
    invalid_uri: str,
) -> None:
    with pytest.raises(ValidationError):
        RawOpportunityPayload(schema_version="1.0", source_url=invalid_uri)
    with pytest.raises(ValidationError):
        RawOpportunityPayload.model_validate(
            {"schema_version": "1.0", "source_url": invalid_uri}
        )


def test_raw_payload_json_schema_constraints_match_contract() -> None:
    schema = RawOpportunityPayload.model_json_schema()
    props = schema["properties"]

    assert set(schema["required"]) == {"schema_version", "source_url"}

    source_url_schema = props["source_url"]
    assert source_url_schema["minLength"] == 1
    assert source_url_schema["maxLength"] == MAX_TEXT_FIELD_LENGTH
    assert source_url_schema["format"] == "uri"

    for field_name in _TEXTUAL_OPTIONAL_FIELDS:
        string_branches = [
            branch
            for branch in props[field_name]["anyOf"]
            if branch.get("type") == "string"
        ]
        assert len(string_branches) == 1
        assert string_branches[0]["maxLength"] == MAX_TEXT_FIELD_LENGTH

    for field_name in _TEXTUAL_LIST_FIELDS:
        assert props[field_name]["items"]["maxLength"] == MAX_TEXT_FIELD_LENGTH
