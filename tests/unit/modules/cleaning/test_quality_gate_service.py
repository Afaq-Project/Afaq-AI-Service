"""Unit tests for Phase 4 QualityGateService (UT-13..UT-14)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from src.modules.cleaning.exceptions import ERR_CLEANING_CRITICAL_FIELD_DEGRADED
from src.modules.cleaning.models import (
    ApplicationUrlDecision,
    InputClassification,
    MatchedOpportunityDraft,
    OpportunityCleaningStatus,
    Phase2Assessment,
    RawRecordMetadata,
)
from src.modules.cleaning.services.content_normalizer_service import (
    ContentNormalizerService,
)
from src.modules.cleaning.services.quality_gate_service import QualityGateService


def _make_assessment(
    *,
    classification: InputClassification = InputClassification.COMPLETE,
    missing_fields: list[str] | None = None,
    title: str | None = "Afaq Fellowship",
    description: str | None = "Full fellowship description",
    provider_institution_name: str | None = "Afaq University",
    application_url: str | None = "https://apply.example.edu/form",
) -> Phase2Assessment:
    metadata = RawRecordMetadata(
        raw_grant_detail_id=uuid4(),
        operation_id=uuid4(),
        source_id=uuid4(),
        source_url="https://portal.example.org/grants/1",
        final_application_url=application_url,
        link_verification_status="valid" if application_url else "broken",
    )
    parsed_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "title": title,
        "description": description,
        "provider_institution_name": provider_institution_name,
        "source_url": "https://portal.example.org/grants/1",
        "eligible_countries": [],
        "study_locations": [],
        "education_levels": [],
        "majors": [],
        "special_statuses": [],
    }
    return Phase2Assessment(
        classification=classification,
        missing_fields=missing_fields or [],
        metadata=metadata,
        parsed_payload=parsed_payload,
        application_url_decision=ApplicationUrlDecision(
            application_url=application_url,
            is_valid=bool(application_url),
        ),
    )


def _make_matched_draft(**overrides: Any) -> MatchedOpportunityDraft:
    data: dict[str, Any] = {
        "title": "Afaq Fellowship",
        "description": "Full fellowship description",
        "application_url": "https://apply.example.edu/form",
        "source_url": "https://portal.example.org/grants/1",
        "provider_institution_name": "Afaq University",
        "eligible_countries": ["Egypt", "Saudi Arabia"],
        "study_locations": ["Riyadh"],
        "education_levels": ["Master"],
        "majors": ["Computer Science"],
        "special_statuses": ["Merit"],
    }
    data.update(overrides)
    return MatchedOpportunityDraft(**data)


class TestQualityGateService:
    """Deterministic in-memory tests for QualityGateService (UT-13..UT-14)."""

    def setup_method(self) -> None:
        self.quality_gate = QualityGateService()
        self.normalizer = ContentNormalizerService()

    def test_ut13_complete_record_with_title_degraded_to_empty_after_html_strip_downgrades(
        self,
    ) -> None:
        assessment = _make_assessment(
            classification=InputClassification.COMPLETE,
            title="<script>ignored</script><b>   </b>",
        )
        normalized = self.normalizer.normalize(assessment)
        assert normalized.title is None

        matched = MatchedOpportunityDraft(
            **normalized.model_dump(exclude={"parsed_languages", "parsed_tests"})
        )
        bundle = self.quality_gate.evaluate(matched, assessment)

        assert bundle.cleaning_status == OpportunityCleaningStatus.INCOMPLETE
        assert bundle.degraded_from_complete is True
        assert bundle.content_hash is not None
        assert any(
            d.field_name == "title"
            and d.status == "invalid"
            and d.error_code == ERR_CLEANING_CRITICAL_FIELD_DEGRADED
            for d in bundle.diagnostics
        )

    def test_ut13_already_incomplete_record_does_not_flag_degraded_from_complete(
        self,
    ) -> None:
        assessment = _make_assessment(
            classification=InputClassification.INCOMPLETE,
            missing_fields=["title"],
            title=None,
        )
        matched = _make_matched_draft(title=None)

        bundle = self.quality_gate.evaluate(matched, assessment)

        assert bundle.cleaning_status == OpportunityCleaningStatus.INCOMPLETE
        assert bundle.degraded_from_complete is False

    def test_ut14_invalid_optional_fields_excluded_without_downgrading_complete(
        self,
    ) -> None:
        assessment = _make_assessment(classification=InputClassification.COMPLETE)
        matched = _make_matched_draft(
            funding_amount=Decimal("-500.00"),
            funding_currency_code="us",
            deadline=datetime(2027, 6, 15, 12, 0, 0),
        )

        bundle = self.quality_gate.evaluate(matched, assessment)

        assert bundle.cleaning_status == OpportunityCleaningStatus.COMPLETE
        assert bundle.degraded_from_complete is False
        assert bundle.matched_draft.funding_amount is None
        assert bundle.matched_draft.funding_currency_code is None
        assert bundle.matched_draft.deadline is None

        excluded = {
            d.field_name for d in bundle.diagnostics if d.status == "invalid_excluded"
        }
        assert excluded == {"funding_amount", "funding_currency_code", "deadline"}

    def test_ut14_content_hash_is_deterministic_and_order_invariant_for_lists(
        self,
    ) -> None:
        assessment = _make_assessment(classification=InputClassification.COMPLETE)
        country_a, country_b = uuid4(), uuid4()
        matched_1 = _make_matched_draft(
            eligible_countries=["Saudi Arabia", "Egypt"],
            eligible_country_ids=[country_b, country_a],
        )
        matched_2 = _make_matched_draft(
            eligible_countries=["Egypt", "Saudi Arabia"],
            eligible_country_ids=[country_a, country_b],
        )
        matched_changed = _make_matched_draft(
            title="Different Title",
            eligible_countries=["Egypt", "Saudi Arabia"],
            eligible_country_ids=[country_a, country_b],
        )

        bundle_1 = self.quality_gate.evaluate(matched_1, assessment)
        bundle_2 = self.quality_gate.evaluate(matched_2, assessment)
        bundle_changed = self.quality_gate.evaluate(matched_changed, assessment)

        assert bundle_1.content_hash is not None
        assert len(bundle_1.content_hash) == 64
        assert bundle_1.content_hash == bundle_2.content_hash
        assert bundle_1.content_hash != bundle_changed.content_hash

    def test_funding_amount_over_numeric_18_2_limit_marked_invalid_excluded(
        self,
    ) -> None:
        assessment = _make_assessment()
        matched = MatchedOpportunityDraft(
            title="Afaq Fellowship",
            description="Full fellowship description",
            source_url="https://portal.example.org/grants/1",
            application_url="https://apply.example.edu/form",
            provider_institution_name="Afaq University",
            funding_amount=Decimal("10000000000000000.00"),
            funding_currency_code="USD",
        )

        bundle = self.quality_gate.evaluate(matched, assessment)

        assert bundle.matched_draft.funding_amount is None
        assert any(
            d.field_name == "funding_amount" and d.status == "invalid_excluded"
            for d in bundle.diagnostics
        )

    def test_non_utc_offset_aware_deadline_produces_identical_content_hash_to_utc(
        self,
    ) -> None:
        assessment = _make_assessment()
        utc_deadline = datetime(2027, 6, 15, 12, 0, 0, tzinfo=UTC)
        plus_three_tz = timezone(timedelta(hours=3))
        offset_deadline = datetime(2027, 6, 15, 15, 0, 0, tzinfo=plus_three_tz)

        matched_utc = MatchedOpportunityDraft(
            title="Afaq Fellowship",
            description="Full fellowship description",
            source_url="https://portal.example.org/grants/1",
            application_url="https://apply.example.edu/form",
            provider_institution_name="Afaq University",
            deadline=utc_deadline,
        )
        matched_offset = MatchedOpportunityDraft(
            title="Afaq Fellowship",
            description="Full fellowship description",
            source_url="https://portal.example.org/grants/1",
            application_url="https://apply.example.edu/form",
            provider_institution_name="Afaq University",
            deadline=offset_deadline,
        )

        bundle_utc = self.quality_gate.evaluate(matched_utc, assessment)
        bundle_offset = self.quality_gate.evaluate(matched_offset, assessment)

        assert bundle_utc.content_hash == bundle_offset.content_hash

    def test_v1_1_check_constraints_sanitize_without_downgrading_complete(
        self,
    ) -> None:
        assessment = _make_assessment(classification=InputClassification.COMPLETE)
        matched = _make_matched_draft(
            min_gpa_raw=Decimal("4.50"),
            min_gpa_scale="OUT_OF_4",
            min_gpa_normalized=Decimal("112.50"),
            min_age=35,
            max_age=20,
            min_experience_months=-6,
            allowed_gender="OTHER",
            country_scope_type="INVALID_SCOPE",
            funding_type="UNKNOWN_FUNDING",
            benefits=["TUITION", "BOGUS"],
        )

        bundle = self.quality_gate.evaluate(matched, assessment)

        assert bundle.cleaning_status == OpportunityCleaningStatus.COMPLETE
        assert bundle.degraded_from_complete is False
        d = bundle.matched_draft
        assert d.min_gpa_raw is None
        assert d.min_gpa_scale is None
        assert d.min_gpa_normalized is None
        assert d.min_age is None
        assert d.max_age is None
        assert d.min_experience_months is None
        assert d.allowed_gender is None
        assert d.country_scope_type == "EITHER"
        assert d.funding_type is None
        assert d.benefits == ["TUITION"]

        excluded_fields = {
            diag.field_name
            for diag in bundle.diagnostics
            if diag.status == "invalid_excluded"
        }
        assert excluded_fields == {
            "min_gpa",
            "age_bounds",
            "min_experience_months",
            "allowed_gender",
            "country_scope_type",
            "funding_type",
            "benefits",
        }

    def test_v1_1_incomplete_gpa_triplet_nulled_out(self) -> None:
        assessment = _make_assessment(classification=InputClassification.COMPLETE)
        matched = _make_matched_draft(
            min_gpa_raw=Decimal("3.50"),
            min_gpa_scale=None,
            min_gpa_normalized=Decimal("87.50"),
        )
        bundle = self.quality_gate.evaluate(matched, assessment)
        assert bundle.matched_draft.min_gpa_raw is None
        assert bundle.matched_draft.min_gpa_scale is None
        assert bundle.matched_draft.min_gpa_normalized is None
        assert any(
            d.field_name == "min_gpa" and d.status == "invalid_excluded"
            for d in bundle.diagnostics
        )

    def test_content_hash_order_invariant_on_benefits_and_sensitive_to_v1_1_fields(
        self,
    ) -> None:
        assessment = _make_assessment(classification=InputClassification.COMPLETE)
        test_a = {
            "test_id": str(uuid4()),
            "min_score": 6.5,
            "alternative_group": 1,
            "is_mandatory": True,
        }
        test_b = {
            "test_id": str(uuid4()),
            "min_score": 90.0,
            "alternative_group": 1,
            "is_mandatory": True,
        }

        base = _make_matched_draft(
            min_gpa_raw=Decimal("3.50"),
            min_gpa_scale="OUT_OF_4",
            min_gpa_normalized=Decimal("87.50"),
            benefits=["TRAVEL", "TUITION", "STIPEND"],
            required_tests=[test_b, test_a],
        )
        reordered = _make_matched_draft(
            min_gpa_raw=Decimal("3.50"),
            min_gpa_scale="OUT_OF_4",
            min_gpa_normalized=Decimal("87.50"),
            benefits=["STIPEND", "TRAVEL", "TUITION"],
            required_tests=[test_a, test_b],
        )
        changed_gpa = _make_matched_draft(
            min_gpa_raw=Decimal("3.70"),
            min_gpa_scale="OUT_OF_4",
            min_gpa_normalized=Decimal("92.50"),
            benefits=["STIPEND", "TRAVEL", "TUITION"],
            required_tests=[test_a, test_b],
        )
        changed_tests = _make_matched_draft(
            min_gpa_raw=Decimal("3.50"),
            min_gpa_scale="OUT_OF_4",
            min_gpa_normalized=Decimal("87.50"),
            benefits=["STIPEND", "TRAVEL", "TUITION"],
            required_tests=[{**test_a, "min_score": 7.0}, test_b],
        )

        h_base = self.quality_gate.evaluate(base, assessment).content_hash
        h_reordered = self.quality_gate.evaluate(reordered, assessment).content_hash
        h_gpa = self.quality_gate.evaluate(changed_gpa, assessment).content_hash
        h_tests = self.quality_gate.evaluate(changed_tests, assessment).content_hash

        assert h_base == h_reordered
        assert h_base != h_gpa
        assert h_base != h_tests
