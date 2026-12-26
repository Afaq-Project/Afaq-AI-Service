"""Unit tests for Phase 3a ContentNormalizerService (UT-09..UT-11)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from src.modules.cleaning.models import (
    ApplicationUrlDecision,
    FieldDiagnostic,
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

    def test_parse_gpa_valid_scales_digits_and_softness(self) -> None:
        diags: list[FieldDiagnostic] = []
        assert self.service.parse_gpa("3.5/4.0", diags) == (
            Decimal("3.50"),
            "OUT_OF_4",
            Decimal("87.50"),
            True,
        )
        assert self.service.parse_gpa("4.0/5.0 preferred", diags) == (
            Decimal("4.00"),
            "OUT_OF_5",
            Decimal("80.00"),
            False,
        )
        assert self.service.parse_gpa("85%", diags) == (
            Decimal("85.00"),
            "OUT_OF_100",
            Decimal("85.00"),
            True,
        )
        assert self.service.parse_gpa("100/100", diags) == (
            Decimal("100.00"),
            "OUT_OF_100",
            Decimal("100.00"),
            True,
        )
        assert self.service.parse_gpa("٣٫٥/٤", diags) == (
            Decimal("3.50"),
            "OUT_OF_4",
            Decimal("87.50"),
            True,
        )
        assert self.service.parse_gpa("۳٫۵/۴ يفضل", diags) == (
            Decimal("3.50"),
            "OUT_OF_4",
            Decimal("87.50"),
            False,
        )
        assert self.service.parse_gpa("٨٥٪", diags) == (
            Decimal("85.00"),
            "OUT_OF_100",
            Decimal("85.00"),
            True,
        )
        assert self.service.parse_gpa("3.3/4.0 recommended", diags) == (
            Decimal("3.30"),
            "OUT_OF_4",
            Decimal("82.50"),
            False,
        )
        assert self.service.parse_gpa("3.5 on a 4.0 scale", diags) == (
            Decimal("3.50"),
            "OUT_OF_4",
            Decimal("87.50"),
            True,
        )
        assert self.service.parse_gpa(None, diags) == (None, None, None, True)
        assert diags == []

    def test_parse_gpa_ambiguous_or_out_of_bounds(self) -> None:
        for bad in (
            "3.5",
            "85",
            "4.5/4.0",
            "-1/100",
            "3.5/7.0",
            "105%",
            "3.0/4.0 or 80%",
        ):
            diags: list[FieldDiagnostic] = []
            assert self.service.parse_gpa(bad, diags) == (None, None, None, True)
            assert len(diags) == 1
            assert diags[0].field_name == "min_gpa"
            assert diags[0].status == "unchanged_ambiguous"

    def test_parse_tests_or_groups_arabic_digits_and_invalid_items(self) -> None:
        diags: list[FieldDiagnostic] = []
        parsed = self.service.parse_tests(
            [
                "IELTS 6.5 or TOEFL iBT 90",
                "GRE 310",
                "آيلتس ٦٫٥ أو توفل ٩٠",
                "SAT 1200 / ACT 25",
                "IELTS 6.3",
                "PTE Academic 58 (optional)",
                "no test required",
                "GMAT required",
            ],
            diags,
        )

        assert [
            (p.raw_test_name, p.min_score, p.alternative_group, p.is_mandatory)
            for p in parsed
        ] == [
            ("IELTS", Decimal("6.5"), 1, True),
            ("TOEFL iBT", Decimal("90"), 1, True),
            ("GRE", Decimal("310"), 0, True),
            ("آيلتس", Decimal("6.5"), 2, True),
            ("توفل", Decimal("90"), 2, True),
            ("SAT", Decimal("1200"), 3, True),
            ("ACT", Decimal("25"), 3, True),
            ("IELTS", Decimal("6.3"), 0, True),
            ("PTE Academic", Decimal("58"), 0, False),
        ]
        assert any(
            d.field_name == "required_tests" and d.status == "unchanged_ambiguous"
            for d in diags
        )

    def test_parse_languages_variants(self) -> None:
        diags: list[FieldDiagnostic] = []
        parsed = self.service.parse_languages(
            [
                "English (Advanced)",
                "English - B2",
                "Arabic Native",
                "French (optional)",
                "German (Intermediate, preferred)",
                "الإنجليزية (متقدم)",
                "اللغة العربية - اللغة الأم",
                "Spanish",
                "no language required",
            ],
            diags,
        )
        assert [
            (p.raw_language, p.raw_proficiency_level, p.is_mandatory) for p in parsed
        ] == [
            ("English", "Advanced", True),
            ("English", "B2", True),
            ("Arabic", "Native", True),
            ("French", None, False),
            ("German", "Intermediate", False),
            ("الإنجليزية", "متقدم", True),
            ("العربية", "اللغة الأم", True),
            ("Spanish", None, True),
        ]
        assert diags == []

    def test_parse_age_bounds_valid_and_invalid(self) -> None:
        assert self.service.parse_age_bounds("under 30") == (None, 30)
        assert self.service.parse_age_bounds("18-25") == (18, 25)
        assert self.service.parse_age_bounds("between 18 and 30") == (18, 30)
        assert self.service.parse_age_bounds("أقل من 35 عاماً") == (None, 35)
        assert self.service.parse_age_bounds("بين ١٨ و٣٠") == (18, 30)
        assert self.service.parse_age_bounds("18+") == (18, None)

        no_limit_diags: list[FieldDiagnostic] = []
        assert self.service.parse_age_bounds("no age limit", no_limit_diags) == (
            None,
            None,
        )
        assert no_limit_diags == []

        for bad in ("35-20", "35..20", "under 150", "-5 to 25", "young adults"):
            diags: list[FieldDiagnostic] = []
            assert self.service.parse_age_bounds(bad, diags) == (None, None)
            assert len(diags) == 1
            assert diags[0].field_name == "age_bounds"
            assert diags[0].status == "unchanged_ambiguous"

    def test_parse_gender_strict_single_gender_only(self) -> None:
        assert self.service.parse_gender("female only") == "FEMALE"
        assert self.service.parse_gender("women only") == "FEMALE"
        assert self.service.parse_gender("للإناث فقط") == "FEMALE"
        assert self.service.parse_gender("male only") == "MALE"
        assert self.service.parse_gender("للذكور فقط") == "MALE"

        for inclusive in (
            "open to all genders",
            "all genders",
            "men and women",
            "للجنسين",
            "not female only",
            "encourages women to apply",
            "female and male only",
            None,
            "",
        ):
            assert self.service.parse_gender(inclusive) is None

    def test_parse_country_scope_and_completed_degree(self) -> None:
        assert self.service.parse_country_scope("citizens only") == "NATIONALITY_ONLY"
        assert (
            self.service.parse_country_scope("nationality only") == "NATIONALITY_ONLY"
        )
        assert self.service.parse_country_scope("للمواطنين فقط") == "NATIONALITY_ONLY"
        assert self.service.parse_country_scope("residents only") == "RESIDENCE_ONLY"
        assert self.service.parse_country_scope("residence only") == "RESIDENCE_ONLY"
        assert self.service.parse_country_scope("للمقيمين فقط") == "RESIDENCE_ONLY"
        assert self.service.parse_country_scope("citizens or residents") == "EITHER"
        assert self.service.parse_country_scope(None) == "EITHER"
        assert self.service.parse_country_scope("") == "EITHER"

        assert self.service.parse_requires_completed_degree("yes") is True
        assert (
            self.service.parse_requires_completed_degree("must have completed degree")
            is True
        )
        assert (
            self.service.parse_requires_completed_degree("حاصل على درجة مكتملة") is True
        )
        assert self.service.parse_requires_completed_degree("no") is False
        assert (
            self.service.parse_requires_completed_degree("final year students") is False
        )
        assert self.service.parse_requires_completed_degree("لا يشترط التخرج") is False
        assert self.service.parse_requires_completed_degree(None) is None
        assert self.service.parse_requires_completed_degree("see portal") is None

    def test_parse_experience_months(self) -> None:
        assert self.service.parse_experience_months("2 years") == 24
        assert self.service.parse_experience_months("6 months") == 6
        assert self.service.parse_experience_months("سنتين") == 24
        assert self.service.parse_experience_months("1.5 years") == 18
        assert self.service.parse_experience_months("1 year and 6 months") == 18
        assert self.service.parse_experience_months("2-5 years") == 24
        assert self.service.parse_experience_months("٣ سنوات و ٦ أشهر") == 42
        assert self.service.parse_experience_months("no experience required") == 0
        assert self.service.parse_experience_months(None) is None

        diags: list[FieldDiagnostic] = []
        assert self.service.parse_experience_months("-2 years", diags) is None
        assert any(
            d.field_name == "min_experience_months"
            and d.status == "unchanged_ambiguous"
            for d in diags
        )

    def test_parse_funding_type_and_benefits_excludes_negations(self) -> None:
        assert self.service.parse_funding_type_and_benefits("fully funded", None) == (
            "FULL",
            [],
        )
        assert self.service.parse_funding_type_and_benefits("تمويل جزئي", None) == (
            "PARTIAL",
            [],
        )
        assert self.service.parse_funding_type_and_benefits("tuition only", None) == (
            "TUITION_ONLY",
            [],
        )
        assert self.service.parse_funding_type_and_benefits("self-funded", None) == (
            "SELF_FUNDED",
            [],
        )

        diags: list[FieldDiagnostic] = []
        assert self.service.parse_funding_type_and_benefits(
            "not fully funded",
            [
                "Tuition and stipend covered, does not cover housing",
                "Health insurance; travel not included",
                "لا يشمل السكن، يشمل الرسوم الدراسية",
                "stipend",
            ],
            diags,
        ) == (None, ["HEALTH_INSURANCE", "STIPEND", "TUITION"])
        assert any(
            d.field_name == "funding_type" and d.status == "unchanged_ambiguous"
            for d in diags
        )

    def test_eligibility_text_is_display_only_with_no_regex_extraction(self) -> None:
        assessment = _make_assessment(
            schema_version="1.1",
            eligibility_text=(
                "<p>GPA 3.5/4.0, female only, under 30, IELTS 6.5, "
                "2 years experience, full scholarship, citizens only, housing covered.</p>"
            ),
        )
        draft = self.service.normalize(assessment)

        assert draft.eligibility_text == (
            "GPA 3.5/4.0, female only, under 30, IELTS 6.5, "
            "2 years experience, full scholarship, citizens only, housing covered."
        )
        assert draft.min_gpa_raw is None
        assert draft.min_gpa_scale is None
        assert draft.min_gpa_normalized is None
        assert draft.gpa_is_strict is True
        assert draft.min_age is None
        assert draft.max_age is None
        assert draft.allowed_gender is None
        assert draft.country_scope_type == "EITHER"
        assert draft.requires_completed_degree is None
        assert draft.min_experience_months is None
        assert draft.parsed_languages == []
        assert draft.parsed_tests == []
        assert draft.funding_type is None
        assert draft.benefits == []
