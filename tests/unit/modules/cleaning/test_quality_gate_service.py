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

        matched = MatchedOpportunityDraft(**normalized.model_dump())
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
