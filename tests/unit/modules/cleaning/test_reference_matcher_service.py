"""Unit tests for Phase 3b ReferenceMatcherService (UT-12)."""

from __future__ import annotations

import copy
from decimal import Decimal
from uuid import uuid4

from src.modules.cleaning.exceptions import ERR_CLEANING_ALIAS_CONFLICT
from src.modules.cleaning.models import (
    NormalizedOpportunityDraft,
    ParsedLanguageRequirement,
    ParsedTestRequirement,
    ReferenceDataSnapshot,
)
from src.modules.cleaning.services.reference_matcher_service import (
    ReferenceMatcherService,
)


class TestReferenceMatcherService:
    """Deterministic in-memory tests for ReferenceMatcherService (UT-12)."""

    def setup_method(self) -> None:
        self.service = ReferenceMatcherService()
        self.country_eg_id = uuid4()
        self.country_sa_id = uuid4()
        self.city_riyadh_id = uuid4()
        self.institution_id = uuid4()
        self.major_cs_id = uuid4()
        self.major_chem_id = uuid4()
        self.major_chem_eng_id = uuid4()
        self.edu_master_id = uuid4()
        self.opp_type_id = uuid4()
        self.special_status_id = uuid4()
        self.language_en_id = uuid4()

        self.snapshot = ReferenceDataSnapshot(
            countries=[
                {
                    "id": self.country_eg_id,
                    "name_en": "Egypt",
                    "name_ar": "مصر",
                    "nationality_name_en": "Egyptian",
                    "iso_code": "EGY",
                    "iso_code2": "EG",
                },
                {
                    "id": self.country_sa_id,
                    "name_en": "Saudi Arabia",
                    "name_ar": "المملكة العربية السعودية",
                    "iso_code": "SAU",
                    "iso_code2": "SA",
                },
            ],
            cities=[
                {
                    "id": self.city_riyadh_id,
                    "name_en": "Riyadh",
                    "name_ar": "الرياض",
                }
            ],
            institutions=[
                {
                    "id": self.institution_id,
                    "name_en": "King Saud University",
                    "name_ar": "جامعة الملك سعود",
                    "short_name_en": "KSU",
                }
            ],
            majors=[
                {
                    "id": self.major_cs_id,
                    "name_en": "Computer Science",
                    "name_ar": "علوم الحاسب",
                },
                {
                    "id": self.major_chem_id,
                    "name_en": "Engineering Chemistry",
                    "name_ar": "كيمياء هندسية",
                },
                {
                    "id": self.major_chem_eng_id,
                    "name_en": "Engineering Chemisty",
                    "name_ar": "هندسة كيميائية",
                },
            ],
            education_levels=[
                {
                    "id": self.edu_master_id,
                    "code": "MASTER",
                    "name_en": "Master's Degree",
                    "name_ar": "ماجستير",
                }
            ],
            opportunity_types=[
                {
                    "id": self.opp_type_id,
                    "code": "SCHOLARSHIP",
                    "name_en": "Scholarship",
                    "name_ar": "منحة دراسية",
                }
            ],
            special_statuses=[
                {
                    "id": self.special_status_id,
                    "code": "MERIT",
                    "name_en": "Merit Based",
                    "name_ar": "التفوق الأكاديمي",
                }
            ],
            languages_master=[
                {
                    "id": self.language_en_id,
                    "iso_code": "en",
                    "name_en": "English",
                    "name_ar": "الإنجليزية",
                }
            ],
        )

    def test_ut12_exact_and_alias_matching_across_all_entity_types_without_mutating_snapshot(
        self,
    ) -> None:
        snapshot_before = copy.deepcopy(self.snapshot)
        draft = NormalizedOpportunityDraft(
            title="Scholarship",
            description="Graduate fellowship",
            source_url="https://portal.example.org/grants/1",
            provider_institution_name="KSU",
            opportunity_type="منحه دراسيه",
            eligible_countries=["EG", "Egyptian", "المملكة العربية السعودية"],
            study_locations=["الرياض"],
            education_levels=["MASTER"],
            majors=["Computer Science"],
            special_statuses=["MERIT"],
            language_code="en",
        )

        matched = self.service.match_all(draft, self.snapshot)

        assert matched.language_id == self.language_en_id
        assert matched.provider_institution_id == self.institution_id
        assert matched.opportunity_type_id == self.opp_type_id
        assert matched.eligible_country_ids == [self.country_eg_id, self.country_sa_id]
        assert matched.study_location_ids == [self.city_riyadh_id]
        assert matched.education_level_ids == [self.edu_master_id]
        assert matched.major_ids == [self.major_cs_id]
        assert matched.special_status_ids == [self.special_status_id]
        assert self.snapshot == snapshot_before

    def test_ut12_ambiguous_close_candidates_and_generic_locations_excluded(
        self,
    ) -> None:
        draft = NormalizedOpportunityDraft(
            title="Scholarship",
            description="Graduate fellowship",
            source_url="https://portal.example.org/grants/2",
            provider_institution_name="King Saud University",
            eligible_countries=["worldwide", "remote"],
            study_locations=["global", "عالمي", "Riyadh"],
            majors=["Engineering Chemisry"],
        )

        matched = self.service.match_all(draft, self.snapshot)

        assert matched.eligible_country_ids == []
        assert matched.study_location_ids == [self.city_riyadh_id]
        assert matched.major_ids == []

        country_results = [
            r for r in matched.match_results if r.entity_type == "country"
        ]
        assert all(
            r.matched_id is None and r.status == "unmatched" for r in country_results
        )

        major_results = [r for r in matched.match_results if r.entity_type == "major"]
        assert len(major_results) == 1
        assert major_results[0].matched_id is None
        assert major_results[0].status == "ambiguous"

        assert any(
            d.field_name == "major"
            and d.status == "ambiguous"
            and d.error_code == ERR_CLEANING_ALIAS_CONFLICT
            for d in matched.diagnostics
        )

    def test_repeated_matching_with_same_snapshot_uses_cache_and_matches_3letter_iso(
        self,
    ) -> None:
        draft = NormalizedOpportunityDraft(
            title="Scholarship",
            description="Graduate fellowship",
            source_url="https://portal.example.org/grants/3",
            provider_institution_name="KSU",
            eligible_countries=["EGY", "SAU"],
        )

        first = self.service.match_all(draft, self.snapshot)
        second = self.service.match_all(draft, self.snapshot)

        assert first.eligible_country_ids == [self.country_eg_id, self.country_sa_id]
        assert second.eligible_country_ids == [self.country_eg_id, self.country_sa_id]
        assert first.provider_institution_id == self.institution_id
        assert second.provider_institution_id == self.institution_id

    def test_multi_country_city_and_institution_collision_marks_ambiguous(
        self,
    ) -> None:
        country_us_id = uuid4()
        city_alex_eg_id = uuid4()
        city_alex_us_id = uuid4()
        inst_eg_id = uuid4()
        inst_us_id = uuid4()

        snapshot = ReferenceDataSnapshot(
            countries=[
                {
                    "id": self.country_eg_id,
                    "name_en": "Egypt",
                    "iso_code": "EGY",
                    "iso_code2": "EG",
                },
                {
                    "id": country_us_id,
                    "name_en": "United States",
                    "iso_code": "USA",
                    "iso_code2": "US",
                },
            ],
            cities=[
                {
                    "id": city_alex_eg_id,
                    "name_en": "Alexandria",
                    "country_id": self.country_eg_id,
                },
                {
                    "id": city_alex_us_id,
                    "name_en": "Alexandria",
                    "country_id": country_us_id,
                },
            ],
            institutions=[
                {
                    "id": inst_eg_id,
                    "name_en": "National University",
                    "country_id": self.country_eg_id,
                },
                {
                    "id": inst_us_id,
                    "name_en": "National University",
                    "country_id": country_us_id,
                },
            ],
        )

        draft = NormalizedOpportunityDraft(
            title="Scholarship",
            description="Graduate fellowship",
            source_url="https://portal.example.org/grants/4",
            provider_institution_name="National University",
            eligible_countries=["EGY"],
            study_locations=["Alexandria"],
        )

        matched = self.service.match_all(draft, snapshot)

        assert matched.provider_institution_id is None
        assert matched.study_location_ids == []
        ambiguous_fields = {
            d.field_name
            for d in matched.diagnostics
            if d.status == "ambiguous" and d.error_code == ERR_CLEANING_ALIAS_CONFLICT
        }
        assert {"institution", "city"} <= ambiguous_fields

    def test_standardized_tests_matching_or_groups_and_score_validation(self) -> None:
        ielts_id = uuid4()
        toefl_id = uuid4()
        snapshot = ReferenceDataSnapshot(
            standardized_tests=[
                {
                    "id": ielts_id,
                    "name_en": "IELTS",
                    "name_ar": "آيلتس",
                    "min_score": Decimal("0"),
                    "max_score": Decimal("9"),
                    "score_step": Decimal("0.5"),
                },
                {
                    "id": toefl_id,
                    "name_en": "TOEFL iBT",
                    "name_ar": "توفل",
                    "min_score": Decimal("0"),
                    "max_score": Decimal("120"),
                    "score_step": Decimal("1"),
                },
            ]
        )
        draft = NormalizedOpportunityDraft(
            title="Scholarship",
            description="Graduate fellowship",
            source_url="https://portal.example.org/grants/5",
            provider_institution_name="KSU",
            parsed_tests=[
                ParsedTestRequirement(
                    raw_test_name="IELTS",
                    min_score=Decimal("6.5"),
                    alternative_group=1,
                    is_mandatory=True,
                ),
                ParsedTestRequirement(
                    raw_test_name="TOEFL iBT",
                    min_score=Decimal("90"),
                    alternative_group=1,
                    is_mandatory=True,
                ),
                ParsedTestRequirement(
                    raw_test_name="IELTS",
                    min_score=Decimal("6.3"),
                    alternative_group=0,
                    is_mandatory=True,
                ),
                ParsedTestRequirement(
                    raw_test_name="IELTS",
                    min_score=Decimal("10.0"),
                    alternative_group=0,
                    is_mandatory=True,
                ),
                ParsedTestRequirement(
                    raw_test_name="Unknown Test",
                    min_score=Decimal("50"),
                    alternative_group=0,
                    is_mandatory=True,
                ),
            ],
        )

        matched = self.service.match_all(draft, snapshot)

        assert matched.required_tests is not None
        assert len(matched.required_tests) == 2
        assert matched.required_tests == sorted(
            [
                {
                    "test_id": str(ielts_id),
                    "min_score": 6.5,
                    "alternative_group": 1,
                    "is_mandatory": True,
                },
                {
                    "test_id": str(toefl_id),
                    "min_score": 90.0,
                    "alternative_group": 1,
                    "is_mandatory": True,
                },
            ],
            key=lambda item: (item["alternative_group"], item["test_id"]),
        )
        excluded_diags = [
            d
            for d in matched.diagnostics
            if d.field_name == "required_tests" and d.status == "invalid_excluded"
        ]
        assert len(excluded_diags) == 3

    def test_required_languages_paired_with_proficiency_levels(self) -> None:
        lang_ar_id = uuid4()
        lang_fr_id = uuid4()
        prof_b2_id = uuid4()
        prof_adv_id = uuid4()
        snapshot = ReferenceDataSnapshot(
            languages_master=[
                {
                    "id": self.language_en_id,
                    "iso_code": "en",
                    "name_en": "English",
                    "name_ar": "الإنجليزية",
                },
                {
                    "id": lang_fr_id,
                    "iso_code": "fr",
                    "name_en": "French",
                    "name_ar": "الفرنسية",
                },
                {
                    "id": lang_ar_id,
                    "iso_code": "ar",
                    "name_en": "Arabic",
                    "name_ar": "العربية",
                },
            ],
            proficiency_levels=[
                {
                    "id": prof_b2_id,
                    "name_en": "B2",
                    "name_ar": "فوق المتوسط",
                    "sort_order": 4,
                },
                {
                    "id": prof_adv_id,
                    "name_en": "Advanced",
                    "name_ar": "متقدم",
                    "sort_order": 5,
                },
            ],
        )
        draft = NormalizedOpportunityDraft(
            title="Scholarship",
            description="Graduate fellowship",
            source_url="https://portal.example.org/grants/6",
            provider_institution_name="KSU",
            parsed_languages=[
                ParsedLanguageRequirement(
                    raw_language="English",
                    raw_proficiency_level="B2",
                    is_mandatory=True,
                ),
                ParsedLanguageRequirement(
                    raw_language="French",
                    raw_proficiency_level="متقدم",
                    is_mandatory=True,
                ),
                ParsedLanguageRequirement(
                    raw_language="Arabic",
                    raw_proficiency_level="UnknownLevel",
                    is_mandatory=False,
                ),
                ParsedLanguageRequirement(
                    raw_language="Klingon",
                    raw_proficiency_level="Advanced",
                    is_mandatory=True,
                ),
            ],
        )

        matched = self.service.match_all(draft, snapshot)

        assert matched.required_languages == sorted(
            [
                {
                    "language_id": str(self.language_en_id),
                    "min_proficiency_level_id": str(prof_b2_id),
                    "is_mandatory": True,
                },
                {
                    "language_id": str(lang_fr_id),
                    "min_proficiency_level_id": str(prof_adv_id),
                    "is_mandatory": True,
                },
                {
                    "language_id": str(lang_ar_id),
                    "min_proficiency_level_id": None,
                    "is_mandatory": False,
                },
            ],
            key=lambda item: item["language_id"],
        )
        assert any(
            d.field_name == "required_languages" and d.status == "invalid_excluded"
            for d in matched.diagnostics
        )
