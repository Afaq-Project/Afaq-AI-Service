"""Unit tests for Phase 2 PayloadClassifierService (UT-01..UT-08)."""

from __future__ import annotations

import copy
import json
from typing import Any
from uuid import uuid4

import pytest

from src.modules.cleaning.exceptions import (
    ERR_CLEANING_CONTRACT_VERSION_MISSING,
    ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED,
    ERR_CLEANING_CORE_CONTENT_INVALID,
    ERR_CLEANING_MISSING_SOURCE_URL,
    ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED,
    ERR_CLEANING_PAYLOAD_INVALID_JSON,
    ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED,
    ERR_CLEANING_TYPE_MISMATCH,
    ERR_CLEANING_UNKNOWN_FIELDS,
)
from src.modules.cleaning.models import InputClassification, RawRecordMetadata
from src.modules.cleaning.services.payload_classifier_service import (
    PayloadClassifierService,
)


def _make_metadata(
    *,
    final_application_url: str | None = "https://apply.example.edu/form",
    link_verification_status: str | None = "valid",
    source_url: str = "https://portal.example.org/grants/1",
) -> RawRecordMetadata:
    return RawRecordMetadata(
        raw_grant_detail_id=uuid4(),
        operation_id=uuid4(),
        source_id=uuid4(),
        source_url=source_url,
        final_application_url=final_application_url,
        link_verification_status=link_verification_status,
        title_language="en",
        body_language="en",
    )


def _make_valid_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "title": "Afaq Graduate Fellowship",
        "description": "Full graduate fellowship covering tuition and living stipend.",
        "provider_institution_name": "King Abdullah University",
        "opportunity_type_raw": "Scholarship",
        "eligibility_text": "Open to STEM graduates.",
        "application_url_candidate": "https://candidate.example.edu/apply",
        "source_url": "https://portal.example.org/grants/1",
        "funding_amount_raw": "25000 USD",
        "funding_currency_raw": "USD",
        "funding_description": "Annual stipend plus tuition waiver",
        "deadline_raw": "2027-06-30T23:59:59+00:00",
        "is_remote": False,
        "eligible_countries": ["Saudi Arabia", "Egypt"],
        "study_locations": ["Thuwal"],
        "education_levels": ["Master"],
        "majors": ["Computer Science"],
        "special_statuses": ["Merit"],
    }
    payload.update(overrides)
    return payload


class TestPayloadClassifierService:
    """Deterministic in-memory tests for PayloadClassifierService (UT-01..UT-08)."""

    def setup_method(self) -> None:
        self.service = PayloadClassifierService()

    def test_ut01_valid_v1_payload_and_verified_url_is_complete_without_mutation(
        self,
    ) -> None:
        raw_payload = _make_valid_payload()
        snapshot = copy.deepcopy(raw_payload)
        metadata = _make_metadata(
            final_application_url="  https://apply.example.edu/verified  ",
            link_verification_status="valid",
        )

        assessment = self.service.classify_and_map(raw_payload, metadata)

        assert assessment.classification == InputClassification.COMPLETE
        assert assessment.missing_fields == []
        assert assessment.error_code is None
        assert assessment.diagnostics == []
        assert assessment.parsed_payload is not None
        assert assessment.parsed_payload["title"] == "Afaq Graduate Fellowship"
        assert assessment.parsed_payload["source_url"] == (
            "https://portal.example.org/grants/1"
        )
        assert assessment.application_url_decision is not None
        assert assessment.application_url_decision.is_valid is True
        assert (
            assessment.application_url_decision.application_url
            == "https://apply.example.edu/verified"
        )
        assert raw_payload == snapshot

    def test_ut01_accepts_serialized_json_object_string(self) -> None:
        raw_json = json.dumps(_make_valid_payload())
        metadata = _make_metadata()

        assessment = self.service.classify_and_map(raw_json, metadata)

        assert assessment.classification == InputClassification.COMPLETE
        assert assessment.missing_fields == []
        assert assessment.parsed_payload is not None

    def test_ut02_missing_or_unsupported_schema_version_is_invalid(self) -> None:
        metadata = _make_metadata()

        missing_version = _make_valid_payload()
        del missing_version["schema_version"]
        res_missing = self.service.classify_and_map(missing_version, metadata)

        assert res_missing.classification == InputClassification.INVALID
        assert res_missing.error_code == ERR_CLEANING_CONTRACT_VERSION_MISSING
        assert res_missing.parsed_payload is None

        for bad_version in ("2.0", "0.9", 1.0, None):
            unsupported = _make_valid_payload(schema_version=bad_version)
            res_bad = self.service.classify_and_map(unsupported, metadata)
            assert res_bad.classification == InputClassification.INVALID
            assert res_bad.error_code == ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED
            assert res_bad.parsed_payload is None

    def test_ut03_oversized_payload_exceeding_5mb_is_invalid(self) -> None:
        metadata = _make_metadata()
        oversized_text = "a" * 5_242_881
        res_str = self.service.classify_and_map(oversized_text, metadata)

        assert res_str.classification == InputClassification.INVALID
        assert res_str.error_code == ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED
        assert res_str.parsed_payload is None

        oversized_dict = _make_valid_payload(description="x" * 5_242_881)
        res_dict = self.service.classify_and_map(oversized_dict, metadata)

        assert res_dict.classification == InputClassification.INVALID
        assert res_dict.error_code == ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED

    def test_ut03_depth_exceeding_max_json_depth_is_invalid(self) -> None:
        metadata = _make_metadata()
        nested: dict[str, Any] = {"leaf": "value"}
        for _ in range(9):
            nested = {"child": nested}
        deep_payload = _make_valid_payload(extra_nested=nested)

        res = self.service.classify_and_map(deep_payload, metadata)

        assert res.classification == InputClassification.INVALID
        assert res.error_code == ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED
        assert res.parsed_payload is None

    @pytest.mark.parametrize(
        "bad_payload",
        [
            "{not valid json",
            "[1, 2, 3]",
            '"a plain string"',
            "123",
            None,
        ],
    )
    def test_ut03_invalid_json_or_non_object_is_invalid(self, bad_payload: Any) -> None:
        metadata = _make_metadata()

        res = self.service.classify_and_map(bad_payload, metadata)

        assert res.classification == InputClassification.INVALID
        assert res.error_code == ERR_CLEANING_PAYLOAD_INVALID_JSON
        assert res.parsed_payload is None

    @pytest.mark.parametrize("bad_value", [None, "", "   ", "ab", " x "])
    def test_ut04_missing_or_short_core_content_is_invalid(
        self,
        bad_value: str | None,
    ) -> None:
        metadata = _make_metadata()
        payload = _make_valid_payload(description=bad_value)

        res = self.service.classify_and_map(payload, metadata)

        assert res.classification == InputClassification.INVALID
        assert res.error_code == ERR_CLEANING_CORE_CONTENT_INVALID
        assert res.parsed_payload is None

    def test_ut04_omitted_core_fields_are_invalid(self) -> None:
        metadata = _make_metadata()
        payload = _make_valid_payload()
        del payload["description"]
        res = self.service.classify_and_map(payload, metadata)
        assert res.classification == InputClassification.INVALID
        assert res.error_code == ERR_CLEANING_CORE_CONTENT_INVALID

    @pytest.mark.parametrize("bad_value", [None, "", "   ", "ab", " x "])
    def test_ut04b_missing_or_short_provider_institution_is_incomplete(
        self,
        bad_value: str | None,
    ) -> None:
        metadata = _make_metadata()
        payload = _make_valid_payload(provider_institution_name=bad_value)

        res = self.service.classify_and_map(payload, metadata)

        assert res.classification == InputClassification.INCOMPLETE
        assert res.error_code is None
        assert "provider_institution_name" in res.missing_fields

    def test_ut04b_omitted_provider_institution_is_incomplete(self) -> None:
        metadata = _make_metadata()
        payload = _make_valid_payload()
        del payload["provider_institution_name"]

        res = self.service.classify_and_map(payload, metadata)

        assert res.classification == InputClassification.INCOMPLETE
        assert res.error_code is None
        assert "provider_institution_name" in res.missing_fields

    def test_ut05_missing_or_blank_source_url_is_invalid_even_with_metadata_url(
        self,
    ) -> None:
        metadata = _make_metadata(source_url="https://portal.example.org/fallback")

        omitted_payload = _make_valid_payload()
        del omitted_payload["source_url"]
        res_omitted = self.service.classify_and_map(omitted_payload, metadata)
        assert res_omitted.classification == InputClassification.INVALID
        assert res_omitted.error_code == ERR_CLEANING_MISSING_SOURCE_URL

        for blank_url in ("", "   \t\n "):
            blank_payload = _make_valid_payload(source_url=blank_url)
            res_blank = self.service.classify_and_map(blank_payload, metadata)
            assert res_blank.classification == InputClassification.INVALID
            assert res_blank.error_code == ERR_CLEANING_MISSING_SOURCE_URL

    @pytest.mark.parametrize("bad_title", [None, "", "   ", "ab", " ab "])
    def test_ut06_empty_or_short_title_is_incomplete_without_autogeneration(
        self,
        bad_title: str | None,
    ) -> None:
        metadata = _make_metadata()
        payload = _make_valid_payload(title=bad_title)

        res = self.service.classify_and_map(payload, metadata)

        assert res.classification == InputClassification.INCOMPLETE
        assert res.missing_fields == ["title"]
        assert res.error_code is None
        assert res.parsed_payload is not None
        assert res.parsed_payload["title"] == bad_title

    def test_ut07_unverified_application_url_marks_incomplete(self) -> None:
        payload = _make_valid_payload(
            application_url_candidate="https://candidate.example.edu/apply"
        )

        for status in ("broken", "pending", None):
            meta = _make_metadata(
                final_application_url="https://apply.example.edu/form",
                link_verification_status=status,
            )
            res = self.service.classify_and_map(payload, meta)
            assert res.classification == InputClassification.INCOMPLETE
            assert res.missing_fields == ["application_url"]
            assert res.application_url_decision is not None
            assert res.application_url_decision.is_valid is False
            assert res.application_url_decision.application_url is None

        meta_missing_final = _make_metadata(
            final_application_url=None,
            link_verification_status="valid",
        )
        res_missing_final = self.service.classify_and_map(payload, meta_missing_final)
        assert res_missing_final.classification == InputClassification.INCOMPLETE
        assert res_missing_final.missing_fields == ["application_url"]
        assert res_missing_final.application_url_decision is not None
        assert res_missing_final.application_url_decision.is_valid is False

    def test_ut08_unknown_extra_field_is_invalid_and_leaves_raw_payload_intact(
        self,
    ) -> None:
        raw_payload = _make_valid_payload(unexpected_extra_field="surprise")
        snapshot = copy.deepcopy(raw_payload)
        metadata = _make_metadata()

        res = self.service.classify_and_map(raw_payload, metadata)

        assert res.classification == InputClassification.INVALID
        assert res.error_code == ERR_CLEANING_UNKNOWN_FIELDS
        assert res.parsed_payload is None
        assert raw_payload == snapshot

    @pytest.mark.parametrize(
        ("field_name", "bad_value"),
        [
            ("is_remote", "yes"),
            ("eligible_countries", "Saudi Arabia"),
            ("title", 12345),
        ],
    )
    def test_ut08_type_mismatch_is_invalid(
        self,
        field_name: str,
        bad_value: Any,
    ) -> None:
        raw_payload = _make_valid_payload(**{field_name: bad_value})
        metadata = _make_metadata()

        res = self.service.classify_and_map(raw_payload, metadata)

        assert res.classification == InputClassification.INVALID
        assert res.error_code == ERR_CLEANING_TYPE_MISMATCH
        assert res.parsed_payload is None

    def test_exact_5mb_payload_accepted_at_boundary(self) -> None:
        metadata = _make_metadata()
        base_json = json.dumps(_make_valid_payload())
        padding_needed = 5_242_880 - len(base_json.encode("utf-8"))
        exact_payload = base_json + (" " * padding_needed)
        assert len(exact_payload.encode("utf-8")) == 5_242_880

        res = self.service.classify_and_map(exact_payload, metadata)

        assert res.classification == InputClassification.COMPLETE
        assert res.error_code is None

    def test_exact_depth_10_accepted_and_over_1000_depth_avoids_recursion_error(
        self,
    ) -> None:
        metadata = _make_metadata()
        depth_10: dict[str, Any] = {"leaf": "ok"}
        for _ in range(8):
            depth_10 = {"nested": depth_10}
        payload_depth_10 = _make_valid_payload(extra_nested=depth_10)
        assert self.service._measure_json_depth(payload_depth_10) == 10

        res_10 = self.service.classify_and_map(payload_depth_10, metadata)
        assert res_10.error_code != ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED
        assert res_10.error_code == ERR_CLEANING_UNKNOWN_FIELDS

        deep_str = '{"a":' * 1050 + "1" + "}" * 1050
        res_deep_str = self.service.classify_and_map(deep_str, metadata)
        assert res_deep_str.classification == InputClassification.INVALID
        assert res_deep_str.error_code == ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED

        deep_dict: dict[str, Any] = {"leaf": 1}
        for _ in range(1050):
            deep_dict = {"a": deep_dict}
        res_deep_dict = self.service.classify_and_map(deep_dict, metadata)
        assert res_deep_dict.classification == InputClassification.INVALID
        assert res_deep_dict.error_code == ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED

    @pytest.mark.parametrize(
        "bad_scheme_url",
        [
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "ftp://files.example.org/grant",
        ],
    )
    def test_non_http_url_schemes_rejected_for_source_and_final_application_url(
        self, bad_scheme_url: str
    ) -> None:
        res_source = self.service.classify_and_map(
            _make_valid_payload(source_url=bad_scheme_url),
            _make_metadata(),
        )
        assert res_source.classification == InputClassification.INVALID
        assert res_source.error_code == ERR_CLEANING_MISSING_SOURCE_URL

        res_app = self.service.classify_and_map(
            _make_valid_payload(),
            _make_metadata(final_application_url=bad_scheme_url),
        )
        assert res_app.classification == InputClassification.INCOMPLETE
        assert "application_url" in res_app.missing_fields
        assert res_app.application_url_decision is not None
        assert res_app.application_url_decision.is_valid is False

    def test_configurable_max_text_length_and_list_max_length_bounds(self) -> None:
        metadata = _make_metadata()
        long_desc = "A" * 200_001

        res_default = self.service.classify_and_map(
            _make_valid_payload(description=long_desc),
            metadata,
        )
        assert res_default.classification == InputClassification.INVALID
        assert res_default.error_code == ERR_CLEANING_PAYLOAD_INVALID_JSON

        custom_service = PayloadClassifierService(max_text_length=250_000)
        res_custom = custom_service.classify_and_map(
            _make_valid_payload(description=long_desc),
            metadata,
        )
        assert res_custom.classification == InputClassification.COMPLETE

        res_list_over_500 = self.service.classify_and_map(
            _make_valid_payload(eligible_countries=["Egypt"] * 501),
            metadata,
        )
        assert res_list_over_500.classification == InputClassification.INVALID
        assert res_list_over_500.error_code == ERR_CLEANING_PAYLOAD_INVALID_JSON

    def test_v1_1_payload_accepts_all_ten_new_fields_as_complete(self) -> None:
        metadata = _make_metadata()
        payload = _make_valid_payload(
            schema_version="1.1",
            min_gpa_raw="3.5/4.0",
            age_requirement_raw="18-30",
            gender_requirement_raw="female only",
            country_scope_raw="citizens only",
            requires_completed_degree_raw="yes",
            experience_requirement_raw="2 years",
            required_languages_raw=["English (Advanced)"],
            required_tests_raw=["IELTS 6.5 or TOEFL iBT 90"],
            funding_type_raw="fully funded",
            benefits_raw=["tuition", "stipend"],
        )

        assessment = self.service.classify_and_map(payload, metadata)

        assert assessment.classification == InputClassification.COMPLETE
        assert assessment.missing_fields == []
        assert assessment.error_code is None
        assert assessment.parsed_payload is not None
        assert assessment.parsed_payload["schema_version"] == "1.1"
        assert assessment.parsed_payload["min_gpa_raw"] == "3.5/4.0"
        assert assessment.parsed_payload["required_tests_raw"] == [
            "IELTS 6.5 or TOEFL iBT 90"
        ]
        assert assessment.parsed_payload["benefits_raw"] == ["tuition", "stipend"]

    def test_v1_1_missing_none_or_empty_new_fields_stay_complete(self) -> None:
        metadata = _make_metadata()

        res_omitted = self.service.classify_and_map(
            _make_valid_payload(schema_version="1.1"),
            metadata,
        )
        assert res_omitted.classification == InputClassification.COMPLETE
        assert res_omitted.missing_fields == []

        res_empty = self.service.classify_and_map(
            _make_valid_payload(
                schema_version="1.1",
                min_gpa_raw=None,
                age_requirement_raw="",
                gender_requirement_raw=None,
                country_scope_raw="",
                requires_completed_degree_raw=None,
                experience_requirement_raw="",
                required_languages_raw=[],
                required_tests_raw=[],
                funding_type_raw=None,
                benefits_raw=[],
            ),
            metadata,
        )
        assert res_empty.classification == InputClassification.COMPLETE
        assert res_empty.missing_fields == []

    def test_v1_1_rejects_unknown_extra_and_type_mismatches(self) -> None:
        metadata = _make_metadata()

        res_unknown = self.service.classify_and_map(
            _make_valid_payload(schema_version="1.1", unknown_v1_1_field="x"),
            metadata,
        )
        assert res_unknown.classification == InputClassification.INVALID
        assert res_unknown.error_code == ERR_CLEANING_UNKNOWN_FIELDS

        for bad_kwargs in (
            {"min_gpa_raw": 3.5},
            {"required_tests_raw": "IELTS 6.5"},
            {"required_languages_raw": None},
            {"benefits_raw": "tuition"},
        ):
            res_type = self.service.classify_and_map(
                _make_valid_payload(schema_version="1.1", **bad_kwargs),
                metadata,
            )
            assert res_type.classification == InputClassification.INVALID
            assert res_type.error_code == ERR_CLEANING_TYPE_MISMATCH

    @pytest.mark.parametrize(
        ("field_name", "value"),
        [
            ("min_gpa_raw", "3.5/4.0"),
            ("age_requirement_raw", "under 30"),
            ("gender_requirement_raw", "female only"),
            ("country_scope_raw", "nationality only"),
            ("requires_completed_degree_raw", "yes"),
            ("experience_requirement_raw", "2 years"),
            ("required_languages_raw", ["English"]),
            ("required_tests_raw", ["IELTS 6.5"]),
            ("funding_type_raw", "full"),
            ("benefits_raw", ["tuition"]),
        ],
    )
    def test_v1_0_rejects_v1_1_fields_as_unknown(
        self, field_name: str, value: Any
    ) -> None:
        res = self.service.classify_and_map(
            _make_valid_payload(schema_version="1.0", **{field_name: value}),
            _make_metadata(),
        )
        assert res.classification == InputClassification.INVALID
        assert res.error_code == ERR_CLEANING_UNKNOWN_FIELDS
