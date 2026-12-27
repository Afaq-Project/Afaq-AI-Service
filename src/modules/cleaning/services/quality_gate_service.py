"""Phase 4 quality gate, completeness downgrade, and canonical content hashing."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC
from decimal import Decimal
from typing import Any

from src.modules.cleaning.exceptions import ERR_CLEANING_CRITICAL_FIELD_DEGRADED
from src.modules.cleaning.models import (
    FieldDiagnostic,
    InputClassification,
    MatchedOpportunityDraft,
    OpportunityCleaningStatus,
    Phase2Assessment,
    ValidatedOpportunityBundle,
)

_CRITICAL_TEXT_FIELDS = (
    "title",
    "description",
    "source_url",
    "provider_institution_name",
)
_MIN_GREGORIAN_YEAR = 1900
_GPA_SCALE_MAX: dict[str, Decimal] = {
    "OUT_OF_4": Decimal("4"),
    "OUT_OF_5": Decimal("5"),
    "OUT_OF_100": Decimal("100"),
}
_VALID_GENDERS = frozenset({"MALE", "FEMALE"})
_VALID_COUNTRY_SCOPES = frozenset({"NATIONALITY_ONLY", "RESIDENCE_ONLY", "EITHER"})
_VALID_FUNDING_TYPES = frozenset({"FULL", "PARTIAL", "TUITION_ONLY", "SELF_FUNDED"})
_VALID_BENEFITS = frozenset(
    {"TUITION", "HOUSING", "TRAVEL", "STIPEND", "HEALTH_INSURANCE"}
)
_MAX_AGE = 120
_MAX_EXPERIENCE_MONTHS = 32767


class QualityGateService:
    """Pure in-memory Phase 4 quality gate and deterministic content hasher."""

    def evaluate(
        self,
        matched: MatchedOpportunityDraft,
        assessment: Phase2Assessment,
    ) -> ValidatedOpportunityBundle:
        """Validate critical/optional fields, compute content hash, and finalize status."""
        diagnostics = list(matched.diagnostics)
        initial_complete = assessment.classification == InputClassification.COMPLETE
        final_status = (
            OpportunityCleaningStatus.COMPLETE
            if initial_complete
            else OpportunityCleaningStatus.INCOMPLETE
        )

        degraded_critical = self._check_critical_fields(
            matched=matched,
            assessment=assessment,
            initial_complete=initial_complete,
            diagnostics=diagnostics,
        )
        degraded_from_complete = False
        if degraded_critical:
            final_status = OpportunityCleaningStatus.INCOMPLETE
            degraded_from_complete = initial_complete

        sanitized_matched = self._sanitize_optional_fields(matched, diagnostics)
        content_hash = self._compute_content_hash(sanitized_matched)

        return ValidatedOpportunityBundle(
            cleaning_status=final_status,
            content_hash=content_hash,
            matched_draft=sanitized_matched,
            diagnostics=diagnostics,
            degraded_from_complete=degraded_from_complete,
        )

    def _check_critical_fields(
        self,
        matched: MatchedOpportunityDraft,
        assessment: Phase2Assessment,
        initial_complete: bool,
        diagnostics: list[FieldDiagnostic],
    ) -> bool:
        parsed = assessment.parsed_payload or {}
        degraded = False

        for field_name in _CRITICAL_TEXT_FIELDS:
            was_present = self._was_present_in_phase2(field_name, parsed)
            current_val = getattr(matched, field_name)
            is_missing_now = current_val is None or not str(current_val).strip()

            if is_missing_now and (
                was_present or (initial_complete and field_name == "title")
            ):
                degraded = True
                diagnostics.append(
                    FieldDiagnostic(
                        field_name=field_name,
                        status="invalid",
                        message=f"Critical field '{field_name}' degraded after normalization",
                        error_code=ERR_CLEANING_CRITICAL_FIELD_DEGRADED,
                    )
                )

        if initial_complete and (
            matched.application_url is None or not matched.application_url.strip()
        ):
            degraded = True
            diagnostics.append(
                FieldDiagnostic(
                    field_name="application_url",
                    status="invalid",
                    message="Critical field 'application_url' degraded on COMPLETE record",
                    error_code=ERR_CLEANING_CRITICAL_FIELD_DEGRADED,
                )
            )

        return degraded

    @staticmethod
    def _was_present_in_phase2(field_name: str, parsed: dict[str, Any]) -> bool:
        raw = parsed.get(field_name)
        return isinstance(raw, str) and bool(raw.strip())

    def _sanitize_optional_fields(
        self,
        matched: MatchedOpportunityDraft,
        diagnostics: list[FieldDiagnostic],
    ) -> MatchedOpportunityDraft:
        updates: dict[str, Any] = {}

        if matched.funding_amount is not None and (
            not matched.funding_amount.is_finite()
            or matched.funding_amount < Decimal("0")
            or matched.funding_amount > Decimal("9999999999999999.99")
        ):
            updates["funding_amount"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="funding_amount",
                    status="invalid_excluded",
                    message="Out-of-range or non-finite funding_amount excluded",
                )
            )

        if (
            matched.funding_currency_code is not None
            and not self._is_valid_iso_currency(matched.funding_currency_code)
        ):
            updates["funding_currency_code"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="funding_currency_code",
                    status="invalid_excluded",
                    message="Invalid ISO 4217 funding_currency_code excluded",
                )
            )

        if matched.deadline is not None and (
            matched.deadline.tzinfo is None
            or matched.deadline.utcoffset() is None
            or matched.deadline.year < _MIN_GREGORIAN_YEAR
        ):
            updates["deadline"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="deadline",
                    status="invalid_excluded",
                    message="Naive or out-of-range deadline excluded",
                )
            )

        self._sanitize_gpa_triplet(matched, updates, diagnostics)
        self._sanitize_age_bounds(matched, updates, diagnostics)
        self._sanitize_experience_and_enums(matched, updates, diagnostics)

        return matched.model_copy(update=updates) if updates else matched

    @staticmethod
    def _sanitize_gpa_triplet(
        matched: MatchedOpportunityDraft,
        updates: dict[str, Any],
        diagnostics: list[FieldDiagnostic],
    ) -> None:
        raw = matched.min_gpa_raw
        scale = matched.min_gpa_scale
        norm = matched.min_gpa_normalized
        if raw is None and scale is None and norm is None:
            return

        valid = False
        if (
            raw is not None
            and scale is not None
            and norm is not None
            and scale in _GPA_SCALE_MAX
            and raw.is_finite()
            and norm.is_finite()
            and Decimal("0") <= norm <= Decimal("100")
            and Decimal("0") <= raw <= _GPA_SCALE_MAX[scale]
        ):
            valid = True

        if not valid:
            updates["min_gpa_raw"] = None
            updates["min_gpa_scale"] = None
            updates["min_gpa_normalized"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="min_gpa",
                    status="invalid_excluded",
                    message="GPA triplet failed chk_opp_min_gpa_triplet / chk_opp_min_gpa_normalized",
                )
            )

    @staticmethod
    def _sanitize_age_bounds(
        matched: MatchedOpportunityDraft,
        updates: dict[str, Any],
        diagnostics: list[FieldDiagnostic],
    ) -> None:
        min_age = matched.min_age
        max_age = matched.max_age
        if min_age is not None and not (0 <= min_age <= _MAX_AGE):
            min_age = None
            updates["min_age"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="min_age",
                    status="invalid_excluded",
                    message="min_age outside [0, 120] excluded (chk_opp_age_bounds)",
                )
            )
        if max_age is not None and not (0 <= max_age <= _MAX_AGE):
            max_age = None
            updates["max_age"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="max_age",
                    status="invalid_excluded",
                    message="max_age outside [0, 120] excluded (chk_opp_age_bounds)",
                )
            )
        if min_age is not None and max_age is not None and max_age < min_age:
            updates["min_age"] = None
            updates["max_age"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="age_bounds",
                    status="invalid_excluded",
                    message="Inverted age bounds (max_age < min_age) excluded (chk_opp_age_bounds)",
                )
            )

    @staticmethod
    def _sanitize_experience_and_enums(
        matched: MatchedOpportunityDraft,
        updates: dict[str, Any],
        diagnostics: list[FieldDiagnostic],
    ) -> None:
        if matched.min_experience_months is not None and not (
            0 <= matched.min_experience_months <= _MAX_EXPERIENCE_MONTHS
        ):
            updates["min_experience_months"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="min_experience_months",
                    status="invalid_excluded",
                    message="min_experience_months failed chk_opp_min_experience_months",
                )
            )

        if matched.allowed_gender is not None and (
            matched.allowed_gender not in _VALID_GENDERS
        ):
            updates["allowed_gender"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="allowed_gender",
                    status="invalid_excluded",
                    message="Invalid allowed_gender enum value excluded",
                )
            )

        if matched.country_scope_type not in _VALID_COUNTRY_SCOPES:
            updates["country_scope_type"] = "EITHER"
            diagnostics.append(
                FieldDiagnostic(
                    field_name="country_scope_type",
                    status="invalid_excluded",
                    message="Invalid country_scope_type enum value reset to EITHER",
                )
            )

        if matched.funding_type is not None and (
            matched.funding_type not in _VALID_FUNDING_TYPES
        ):
            updates["funding_type"] = None
            diagnostics.append(
                FieldDiagnostic(
                    field_name="funding_type",
                    status="invalid_excluded",
                    message="Invalid funding_type enum value excluded",
                )
            )

        if matched.benefits:
            valid_benefits = sorted(
                {token for token in matched.benefits if token in _VALID_BENEFITS}
            )
            if (
                len(valid_benefits) != len(matched.benefits)
                or valid_benefits != matched.benefits
            ):
                if len(valid_benefits) != len(set(matched.benefits)):
                    diagnostics.append(
                        FieldDiagnostic(
                            field_name="benefits",
                            status="invalid_excluded",
                            message="Unsupported benefit token(s) excluded",
                        )
                    )
                updates["benefits"] = valid_benefits

    @staticmethod
    def _is_valid_iso_currency(code: str) -> bool:
        return (
            len(code) == 3
            and code.isascii()
            and code.isalpha()
            and code == code.upper()
        )

    @staticmethod
    def _compute_content_hash(matched: MatchedOpportunityDraft) -> str:
        canonical: dict[str, Any] = {
            "title": matched.title,
            "description": matched.description,
            "eligibility_text": matched.eligibility_text,
            "application_url": matched.application_url,
            "source_url": matched.source_url,
            "funding_amount": (
                str(matched.funding_amount)
                if matched.funding_amount is not None
                else None
            ),
            "funding_currency_code": matched.funding_currency_code,
            "funding_description": matched.funding_description,
            "deadline": (
                matched.deadline.astimezone(UTC).isoformat()
                if matched.deadline is not None
                else None
            ),
            "is_remote": matched.is_remote,
            "provider_institution_name": matched.provider_institution_name,
            "opportunity_type": matched.opportunity_type,
            "eligible_countries": sorted(matched.eligible_countries),
            "study_locations": sorted(matched.study_locations),
            "education_levels": sorted(matched.education_levels),
            "majors": sorted(matched.majors),
            "special_statuses": sorted(matched.special_statuses),
            "language_code": matched.language_code,
            "language_id": str(matched.language_id) if matched.language_id else None,
            "provider_institution_id": (
                str(matched.provider_institution_id)
                if matched.provider_institution_id
                else None
            ),
            "opportunity_type_id": (
                str(matched.opportunity_type_id)
                if matched.opportunity_type_id
                else None
            ),
            "eligible_country_ids": sorted(
                str(uid) for uid in matched.eligible_country_ids
            ),
            "study_location_ids": sorted(
                str(uid) for uid in matched.study_location_ids
            ),
            "education_level_ids": sorted(
                str(uid) for uid in matched.education_level_ids
            ),
            "major_ids": sorted(str(uid) for uid in matched.major_ids),
            "special_status_ids": sorted(
                str(uid) for uid in matched.special_status_ids
            ),
            "min_gpa_raw": (
                str(matched.min_gpa_raw) if matched.min_gpa_raw is not None else None
            ),
            "min_gpa_scale": matched.min_gpa_scale,
            "min_gpa_normalized": (
                str(matched.min_gpa_normalized)
                if matched.min_gpa_normalized is not None
                else None
            ),
            "gpa_is_strict": matched.gpa_is_strict,
            "min_age": matched.min_age,
            "max_age": matched.max_age,
            "allowed_gender": matched.allowed_gender,
            "country_scope_type": matched.country_scope_type,
            "requires_completed_degree": matched.requires_completed_degree,
            "min_experience_months": matched.min_experience_months,
            "required_languages": (
                sorted(
                    matched.required_languages,
                    key=lambda item: json.dumps(
                        item, sort_keys=True, ensure_ascii=False
                    ),
                )
                if matched.required_languages is not None
                else None
            ),
            "required_tests": (
                sorted(
                    matched.required_tests,
                    key=lambda item: json.dumps(
                        item, sort_keys=True, ensure_ascii=False
                    ),
                )
                if matched.required_tests is not None
                else None
            ),
            "funding_type": matched.funding_type,
            "benefits": sorted(set(matched.benefits)),
        }
        serialized = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
