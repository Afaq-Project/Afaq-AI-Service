"""Unit tests for Phase 3a ContentNormalizerService (UT-09..UT-11)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from src.modules.cleaning.models import (
    ApplicationUrlDecision,
    InputClassification,
    Phase2Assessment,
    RawRecordMetadata,
)
from src.modules.cleaning.services.content_normalizer_service import (
    ContentNormalizerService,
)


def _make_assessment(**payload_overrides: Any) -> Phase2Assessment:
    metadata = RawRecordMetadata(
        raw_grant_detail_id=uuid4(),
        operation_id=uuid4(),
        source_id=uuid4(),
        source_url="https://portal.example.org/grants/1",
        final_application_url="https://apply.example.edu/form",
        link_verification_status="valid",
        title_language="en",
        body_language="ar",
    )
    parsed_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "title": "Afaq Grant",
        "description": "Valid grant description",
        "provider_institution_name": "Afaq University",
        "source_url": "https://portal.example.org/grants/1",
        "eligible_countries": [],
        "study_locations": [],
        "education_levels": [],
        "majors": [],
        "special_statuses": [],
    }
    parsed_payload.update(payload_overrides)
    return Phase2Assessment(
        classification=InputClassification.COMPLETE,
        missing_fields=[],
        metadata=metadata,
        parsed_payload=parsed_payload,
        application_url_decision=ApplicationUrlDecision(
            application_url="https://apply.example.edu/form",
            is_valid=True,
        ),
    )


class TestContentNormalizerService:
    """Deterministic in-memory tests for ContentNormalizerService (UT-09..UT-11)."""

    def setup_method(self) -> None:
        self.service = ContentNormalizerService()

    def test_ut09_strips_html_scripts_styles_entities_and_control_chars_preserving_rtl(
        self,
    ) -> None:
        dirty_html = (
            "<style>.banner { color: red; }</style>"
            "<script>alert('xss');</script>"
            '<div dir="rtl"><p>منحة <strong>Afaq &amp; Partners</strong>'
            "\x00\x07 للدراسة\tفي\r\n   الجامعة؛ للتخصصات: AI &lt;ML&gt;.</p></div>"
        )

        result = self.service.normalize_plain_text(dirty_html)

        assert result.normalized_text is not None
        assert result.was_modified is True
        assert "stripped_html" in result.diagnostics
        assert "alert" not in result.normalized_text
        assert "color: red" not in result.normalized_text
        assert "\x00" not in result.normalized_text
        assert "\x07" not in result.normalized_text
        assert result.normalized_text == (
            "منحة Afaq & Partners للدراسة في\nالجامعة؛ للتخصصات: AI ."
        )

        plain_entities = self.service.normalize_plain_text("Afaq &amp; Partners")
        assert plain_entities.normalized_text == "Afaq & Partners"
        assert "unescaped_entities" in plain_entities.diagnostics

    def test_ut09_normalize_draft_cleans_text_and_lists(self) -> None:
        assessment = _make_assessment(
            title="<b>منحة   Afaq &amp; Tech</b>",
            description="<p>Details <script>bad()</script>here.</p>",
            eligibility_text="<i>Open to all</i>\x1f students.",
            eligible_countries=["  Egypt  ", "<p>Saudi Arabia</p>", "   "],
        )

        draft = self.service.normalize(assessment)

        assert draft.title == "منحة Afaq & Tech"
        assert draft.description == "Details here."
        assert draft.eligibility_text == "Open to all students."
        assert draft.eligible_countries == ["Egypt", "Saudi Arabia"]
        assert draft.language_code == "ar"
        assert draft.application_url == "https://apply.example.edu/form"
        assert any(
            d.field_name == "title" and d.status == "normalized"
            for d in draft.diagnostics
        )

    def test_ut10_timezone_aware_iso_deadline_converts_to_utc(self) -> None:
        res_offset = self.service.parse_iso_deadline("2027-06-15T14:30:00+03:00")
        assert res_offset.status == "normalized"
        assert res_offset.normalized_date == datetime(
            2027, 6, 15, 11, 30, 0, tzinfo=UTC
        )

        res_z = self.service.parse_iso_deadline("2027-06-15T14:30:00Z")
        assert res_z.status == "normalized"
        assert res_z.normalized_date == datetime(2027, 6, 15, 14, 30, 0, tzinfo=UTC)

    def test_ut10_ambiguous_hijri_or_naive_deadline_returns_none_with_diagnostic(
        self,
    ) -> None:
        for ambiguous in (
            "03/04/2027",
            "1448-09-15T12:00:00+03:00",
            "2027-04-03T12:00:00",
            "2027-04-03",
        ):
            res = self.service.parse_iso_deadline(ambiguous)
            assert res.normalized_date is None
            assert res.status == "unchanged_ambiguous"

            draft = self.service.normalize(_make_assessment(deadline_raw=ambiguous))
            assert draft.deadline is None
            assert any(
                d.field_name == "deadline" and d.status == "unchanged_ambiguous"
                for d in draft.diagnostics
            )

        missing_res = self.service.parse_iso_deadline("   ")
        assert missing_res.normalized_date is None
        assert missing_res.status == "missing"

    def test_ut11_clear_funding_extracts_decimal_and_iso_currency(self) -> None:
        res_inline = self.service.parse_funding(
            raw_amount="25000 USD",
            raw_currency=None,
            raw_desc="Annual tuition and stipend",
        )
        assert res_inline.status == "normalized"
        assert res_inline.amount == Decimal("25000.00")
        assert res_inline.currency_code == "USD"
        assert res_inline.description == "Annual tuition and stipend"

        res_decimal = self.service.parse_funding(
            raw_amount=Decimal("25000"),
            raw_currency="usd",
            raw_desc=None,
        )
        assert res_decimal.status == "normalized"
        assert res_decimal.amount == Decimal("25000.00")
        assert res_decimal.currency_code == "USD"

    def test_ut11_ambiguous_funding_preserves_description_and_leaves_structured_none(
        self,
    ) -> None:
        res_fully_funded = self.service.parse_funding(
            raw_amount=None,
            raw_currency=None,
            raw_desc="<p>Fully funded &amp; travel covered</p>",
        )
        assert res_fully_funded.status == "unchanged_ambiguous"
        assert res_fully_funded.amount is None
        assert res_fully_funded.currency_code is None
        assert res_fully_funded.description == "Fully funded & travel covered"

        res_bad_currency = self.service.parse_funding(
            raw_amount="25000",
            raw_currency="dollars",
            raw_desc="25k dollars",
        )
        assert res_bad_currency.status == "unchanged_ambiguous"
        assert res_bad_currency.amount is None
        assert res_bad_currency.currency_code is None
        assert res_bad_currency.description == "25k dollars"

        draft = self.service.normalize(
            _make_assessment(
                funding_amount_raw=None,
                funding_currency_raw=None,
                funding_description="fully funded",
            )
        )
        assert draft.funding_amount is None
        assert draft.funding_currency_code is None
        assert draft.funding_description == "fully funded"
        assert any(
            d.field_name == "funding" and d.status == "unchanged_ambiguous"
            for d in draft.diagnostics
        )

    def test_body_language_und_falls_back_to_title_language(self) -> None:
        metadata = RawRecordMetadata(
            raw_grant_detail_id=uuid4(),
            operation_id=uuid4(),
            source_id=uuid4(),
            source_url="https://portal.example.org/grants/1",
            final_application_url="https://apply.example.edu/form",
            link_verification_status="valid",
            title_language="fr",
            body_language="und",
        )
        assessment = Phase2Assessment(
            classification=InputClassification.COMPLETE,
            missing_fields=[],
            metadata=metadata,
            parsed_payload={
                "schema_version": "1.0",
                "title": "Bourse d'excellence",
                "description": "Description de la bourse",
                "provider_institution_name": "Université Test",
                "source_url": "https://portal.example.org/grants/1",
            },
            application_url_decision=ApplicationUrlDecision(
                is_valid=True,
                application_url="https://apply.example.edu/form",
            ),
        )
        draft = self.service.normalize(assessment)
        assert draft.language_code == "fr"

    def test_entity_encoded_html_and_nfkc_normalization(self) -> None:
        cleaned = self.service.normalize_plain_text(
            "&lt;p&gt;Hello&lt;/p&gt; Ｆｕｌｌ 100"
        )
        assert cleaned.normalized_text == "Hello Full 100"
        assert "stripped_html" in cleaned.diagnostics

    def test_conflicting_inline_vs_explicit_currency_and_decimal_overflow_ambiguous(
        self,
    ) -> None:
        res_conflict = self.service.parse_funding(
            raw_amount="$100",
            raw_currency="EUR",
            raw_desc="$100 in EUR",
        )
        assert res_conflict.status == "unchanged_ambiguous"
        assert res_conflict.amount is None
        assert res_conflict.currency_code is None

        res_27_digits = self.service.parse_funding(
            raw_amount="1" + ("0" * 26),
            raw_currency="USD",
            raw_desc="huge amount",
        )
        assert res_27_digits.status == "unchanged_ambiguous"
        assert res_27_digits.amount is None

        res_db_overflow = self.service.parse_funding(
            raw_amount="10000000000000000.00",
            raw_currency="USD",
            raw_desc="over numeric(18,2) max",
        )
        assert res_db_overflow.status == "unchanged_ambiguous"
        assert res_db_overflow.amount is None

    def test_invalid_iso_calendar_date_is_unchanged_ambiguous(self) -> None:
        res = self.service.parse_iso_deadline("2027-02-30T12:00:00Z")
        assert res.status == "unchanged_ambiguous"
        assert res.normalized_date is None
        assert res.raw_value == "2027-02-30T12:00:00Z"
