"""Real-PostgreSQL integration tests for v1.1 structured opportunity requirements."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg
import pytest

from src.modules.cleaning.models import (
    FieldDiagnostic,
    FinalizeOpportunityCommand,
    InputClassification,
    MatchedOpportunityDraft,
    OpportunityCleaningStatus,
    Phase2Assessment,
    RawRecordMetadata,
    TriggerSource,
    ValidatedOpportunityBundle,
)
from src.modules.cleaning.services.circuit_breaker_service import CircuitBreakerService
from src.modules.cleaning.services.cleaning_orchestrator_service import (
    CleaningOrchestratorService,
)
from src.modules.cleaning.services.content_normalizer_service import (
    ContentNormalizerService,
)
from src.modules.cleaning.services.payload_classifier_service import (
    PayloadClassifierService,
)
from src.modules.cleaning.services.quality_gate_service import QualityGateService
from src.modules.cleaning.services.reference_matcher_service import (
    ReferenceMatcherService,
)
from src.modules.core.config.settings import Settings
from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
)
from tests.integration.modules.cleaning.conftest import CleaningIntegrationHarness

_V1_1_SELECT_SQL = """
SELECT
    min_gpa_raw,
    min_gpa_scale,
    min_gpa_normalized,
    gpa_is_strict,
    min_age,
    max_age,
    allowed_gender,
    country_scope_type,
    requires_completed_degree,
    min_experience_months,
    required_languages,
    required_tests,
    funding_type,
    benefits,
    eligibility_text,
    content_hash
FROM opportunities
WHERE id = $1
"""


def _decode_jsonb(value: Any) -> Any:
    if value is None or isinstance(value, (list, dict)):
        return value
    return json.loads(value)


def _find_by_name_en(rows: list[dict[str, Any]], name_en: str) -> dict[str, Any]:
    for row in rows:
        if row.get("name_en") == name_en:
            return row
    raise AssertionError(f"Seeded reference row with name_en={name_en!r} not found")


def _build_v1_1_draft(
    *,
    raw_grant_detail_id: UUID,
    title: str = "V1.1 Integration Opportunity",
    description: str = "Structured requirements integration test description.",
    eligibility_text: str = "Display only eligibility summary.",
    min_gpa_raw: Decimal | None = None,
    min_gpa_scale: str | None = None,
    min_gpa_normalized: Decimal | None = None,
    gpa_is_strict: bool = True,
    min_age: int | None = None,
    max_age: int | None = None,
    allowed_gender: str | None = None,
    country_scope_type: str = "EITHER",
    requires_completed_degree: bool | None = None,
    min_experience_months: int | None = None,
    required_languages: list[dict[str, Any]] | None = None,
    required_tests: list[dict[str, Any]] | None = None,
    funding_type: str | None = None,
    benefits: list[str] | None = None,
) -> MatchedOpportunityDraft:
    source_url = f"https://portal.example.test/grants/{raw_grant_detail_id}"
    application_url = f"https://apply.example.test/{raw_grant_detail_id}"
    return MatchedOpportunityDraft(
        title=title,
        description=description,
        eligibility_text=eligibility_text,
        application_url=application_url,
        source_url=source_url,
        deadline=datetime(2027, 6, 1, 12, 0, tzinfo=UTC),
        is_remote=False,
        provider_institution_name="University of Oxford",
        min_gpa_raw=min_gpa_raw,
        min_gpa_scale=min_gpa_scale,
        min_gpa_normalized=min_gpa_normalized,
        gpa_is_strict=gpa_is_strict,
        min_age=min_age,
        max_age=max_age,
        allowed_gender=allowed_gender,
        country_scope_type=country_scope_type,
        requires_completed_degree=requires_completed_degree,
        min_experience_months=min_experience_months,
        required_languages=required_languages,
        required_tests=required_tests,
        funding_type=funding_type,
        benefits=list(benefits) if benefits is not None else [],
    )


def _build_v1_1_command(
    *,
    raw_grant_detail_id: UUID,
    operation_id: UUID,
    source_id: UUID,
    claim_token: UUID,
    fencing_version: int,
    bundle: ValidatedOpportunityBundle,
) -> FinalizeOpportunityCommand:
    source_url = f"https://portal.example.test/grants/{raw_grant_detail_id}"
    application_url = f"https://apply.example.test/{raw_grant_detail_id}"
    metadata = RawRecordMetadata(
        raw_grant_detail_id=raw_grant_detail_id,
        operation_id=operation_id,
        source_id=source_id,
        source_url=source_url,
        final_application_url=application_url,
        link_verification_status="valid",
        title_language="en",
        body_language="en",
    )
    return FinalizeOpportunityCommand(
        raw_grant_detail_id=raw_grant_detail_id,
        operation_id=operation_id,
        source_id=source_id,
        claim_token=claim_token,
        fencing_version=fencing_version,
        bundle=bundle,
        metadata=metadata,
        input_contract_version="1.1",
        input_classification=InputClassification.COMPLETE,
    )


@pytest.mark.asyncio
async def test_v1_1_load_reference_snapshot_returns_seeded_tests_and_proficiency_levels(
    cleaning_repo: CleaningRepository,
) -> None:
    """load_reference_snapshot returns seeded standardized_tests and proficiency_levels with required keys."""
    snapshot = await cleaning_repo.load_reference_snapshot()

    assert snapshot.standardized_tests, "Seeded standardized_tests are required"
    expected_test_keys = {
        "id",
        "name_en",
        "name_ar",
        "min_score",
        "max_score",
        "score_step",
    }
    for row in snapshot.standardized_tests:
        assert expected_test_keys <= set(row.keys())
        assert isinstance(row["id"], UUID)
        assert isinstance(row["name_en"], str) and row["name_en"]
        assert isinstance(row["name_ar"], str) and row["name_ar"]

    ielts = _find_by_name_en(snapshot.standardized_tests, "IELTS")
    assert Decimal(str(ielts["min_score"])) == Decimal("0")
    assert Decimal(str(ielts["max_score"])) == Decimal("9")
    assert Decimal(str(ielts["score_step"])) == Decimal("0.5")

    toefl = _find_by_name_en(snapshot.standardized_tests, "TOEFL iBT")
    assert Decimal(str(toefl["min_score"])) == Decimal("0")
    assert Decimal(str(toefl["max_score"])) == Decimal("120")
    assert Decimal(str(toefl["score_step"])) == Decimal("1")

    assert snapshot.proficiency_levels, "Seeded proficiency_levels are required"
    expected_prof_keys = {"id", "name_en", "name_ar", "sort_order"}
    for row in snapshot.proficiency_levels:
        assert expected_prof_keys <= set(row.keys())
        assert isinstance(row["id"], UUID)
        assert isinstance(row["name_en"], str) and row["name_en"]
        assert isinstance(row["name_ar"], str) and row["name_ar"]
        assert isinstance(row["sort_order"], int)

    sort_orders = [row["sort_order"] for row in snapshot.proficiency_levels]
    assert sort_orders == sorted(sort_orders)

    advanced = _find_by_name_en(snapshot.proficiency_levels, "Advanced")
    assert advanced["sort_order"] == 3


@pytest.mark.asyncio
async def test_v1_1_finalize_opportunity_insert_persists_all_14_columns(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
    db_pool: asyncpg.Pool,
) -> None:
    """finalize_opportunity_atomic INSERT persists all 14 v1.1 Opportunity columns accurately."""
    snapshot = await cleaning_repo.load_reference_snapshot()
    english = _find_by_name_en(snapshot.languages_master, "English")
    advanced = _find_by_name_en(snapshot.proficiency_levels, "Advanced")
    ielts = _find_by_name_en(snapshot.standardized_tests, "IELTS")
    toefl = _find_by_name_en(snapshot.standardized_tests, "TOEFL iBT")

    required_languages = [
        {
            "language_id": str(english["id"]),
            "min_proficiency_level_id": str(advanced["id"]),
            "is_mandatory": True,
        }
    ]
    required_tests = sorted(
        [
            {
                "test_id": str(ielts["id"]),
                "min_score": 6.5,
                "alternative_group": 1,
                "is_mandatory": True,
            },
            {
                "test_id": str(toefl["id"]),
                "min_score": 90.0,
                "alternative_group": 1,
                "is_mandatory": True,
            },
        ],
        key=lambda item: item["test_id"],
    )

    source_id = await cleaning_harness.create_source("v11-insert")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id], total_details_extracted=1
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )

    claims = await cleaning_repo.claim_next_records(op_id, limit=1, lease_seconds=60)
    assert len(claims) == 1
    claim = claims[0]

    draft = _build_v1_1_draft(
        raw_grant_detail_id=raw_id,
        min_gpa_raw=Decimal("3.50"),
        min_gpa_scale="OUT_OF_4",
        min_gpa_normalized=Decimal("87.50"),
        gpa_is_strict=False,
        min_age=18,
        max_age=30,
        allowed_gender="FEMALE",
        country_scope_type="NATIONALITY_ONLY",
        requires_completed_degree=True,
        min_experience_months=24,
        required_languages=required_languages,
        required_tests=required_tests,
        funding_type="FULL",
        benefits=["STIPEND", "TUITION"],
    )
    bundle = ValidatedOpportunityBundle(
        cleaning_status=OpportunityCleaningStatus.COMPLETE,
        content_hash="1" * 64,
        matched_draft=draft,
        diagnostics=[
            FieldDiagnostic(
                field_name="min_gpa",
                status="normalized",
                message="Normalized GPA triplet to OUT_OF_4",
            )
        ],
    )
    receipt = await cleaning_repo.finalize_opportunity_atomic(
        _build_v1_1_command(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=claim.claim_token,
            fencing_version=claim.fencing_version,
            bundle=bundle,
        )
    )

    assert receipt.already_finalized is False
    assert receipt.opportunity_id is not None

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(_V1_1_SELECT_SQL, receipt.opportunity_id)
        contract_version = await conn.fetchval(
            "SELECT input_contract_version FROM cleaning_results WHERE raw_grant_detail_id = $1",
            raw_id,
        )

    assert row is not None
    assert row["min_gpa_raw"] == Decimal("3.50")
    assert row["min_gpa_scale"] == "OUT_OF_4"
    assert row["min_gpa_normalized"] == Decimal("87.50")
    assert row["gpa_is_strict"] is False
    assert row["min_age"] == 18
    assert row["max_age"] == 30
    assert row["allowed_gender"] == "FEMALE"
    assert row["country_scope_type"] == "NATIONALITY_ONLY"
    assert row["requires_completed_degree"] is True
    assert row["min_experience_months"] == 24
    assert _decode_jsonb(row["required_languages"]) == required_languages
    assert _decode_jsonb(row["required_tests"]) == required_tests
    assert row["funding_type"] == "FULL"
    assert row["benefits"] == ["STIPEND", "TUITION"]
    assert contract_version == "1.1"


@pytest.mark.asyncio
async def test_v1_1_finalize_opportunity_update_updates_and_clears_all_14_columns(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
    db_pool: asyncpg.Pool,
) -> None:
    """finalize_opportunity_atomic UPDATE mutates all 14 columns and clears nullable fields / benefits."""
    snapshot = await cleaning_repo.load_reference_snapshot()
    english = _find_by_name_en(snapshot.languages_master, "English")
    arabic = _find_by_name_en(snapshot.languages_master, "Arabic")
    advanced = _find_by_name_en(snapshot.proficiency_levels, "Advanced")
    fluent = _find_by_name_en(snapshot.proficiency_levels, "Fluent")
    ielts = _find_by_name_en(snapshot.standardized_tests, "IELTS")
    gre = _find_by_name_en(snapshot.standardized_tests, "GRE")

    source_id = await cleaning_harness.create_source("v11-update")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id], total_details_extracted=1
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )

    async def _reopen_and_claim() -> Any:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM cleaning_results WHERE raw_grant_detail_id = $1",
                raw_id,
            )
        await cleaning_harness.insert_cleaning_state(
            raw_grant_detail_id=raw_id,
            processing_status="PENDING",
            retry_count=0,
        )
        reclaimed = await cleaning_repo.claim_next_records(
            op_id, limit=1, lease_seconds=60
        )
        assert len(reclaimed) == 1
        return reclaimed[0]

    # 1. Initial INSERT with all 14 v1.1 columns populated.
    first_claim = (
        await cleaning_repo.claim_next_records(op_id, limit=1, lease_seconds=60)
    )[0]
    first_bundle = ValidatedOpportunityBundle(
        cleaning_status=OpportunityCleaningStatus.COMPLETE,
        content_hash="2" * 64,
        matched_draft=_build_v1_1_draft(
            raw_grant_detail_id=raw_id,
            min_gpa_raw=Decimal("3.60"),
            min_gpa_scale="OUT_OF_4",
            min_gpa_normalized=Decimal("90.00"),
            gpa_is_strict=False,
            min_age=20,
            max_age=35,
            allowed_gender="FEMALE",
            country_scope_type="NATIONALITY_ONLY",
            requires_completed_degree=True,
            min_experience_months=24,
            required_languages=[
                {
                    "language_id": str(english["id"]),
                    "min_proficiency_level_id": str(advanced["id"]),
                    "is_mandatory": True,
                }
            ],
            required_tests=[
                {
                    "test_id": str(ielts["id"]),
                    "min_score": 6.5,
                    "alternative_group": 1,
                    "is_mandatory": True,
                }
            ],
            funding_type="FULL",
            benefits=["STIPEND", "TUITION"],
        ),
    )
    first_receipt = await cleaning_repo.finalize_opportunity_atomic(
        _build_v1_1_command(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=first_claim.claim_token,
            fencing_version=first_claim.fencing_version,
            bundle=first_bundle,
        )
    )
    assert first_receipt.opportunity_id is not None
    opp_id = first_receipt.opportunity_id

    # 2. UPDATE to a different set of non-null values across all 14 columns.
    second_langs = [
        {
            "language_id": str(arabic["id"]),
            "min_proficiency_level_id": str(fluent["id"]),
            "is_mandatory": False,
        }
    ]
    second_tests = [
        {
            "test_id": str(gre["id"]),
            "min_score": 310.0,
            "alternative_group": 0,
            "is_mandatory": True,
        }
    ]
    second_claim = await _reopen_and_claim()
    second_bundle = ValidatedOpportunityBundle(
        cleaning_status=OpportunityCleaningStatus.COMPLETE,
        content_hash="3" * 64,
        matched_draft=_build_v1_1_draft(
            raw_grant_detail_id=raw_id,
            min_gpa_raw=Decimal("4.25"),
            min_gpa_scale="OUT_OF_5",
            min_gpa_normalized=Decimal("85.00"),
            gpa_is_strict=True,
            min_age=22,
            max_age=40,
            allowed_gender="MALE",
            country_scope_type="RESIDENCE_ONLY",
            requires_completed_degree=False,
            min_experience_months=12,
            required_languages=second_langs,
            required_tests=second_tests,
            funding_type="PARTIAL",
            benefits=["HOUSING"],
        ),
    )
    second_receipt = await cleaning_repo.finalize_opportunity_atomic(
        _build_v1_1_command(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=second_claim.claim_token,
            fencing_version=second_claim.fencing_version,
            bundle=second_bundle,
        )
    )
    assert second_receipt.already_finalized is False
    assert second_receipt.opportunity_id == opp_id

    async with db_pool.acquire() as conn:
        updated_row = await conn.fetchrow(_V1_1_SELECT_SQL, opp_id)

    assert updated_row is not None
    assert updated_row["min_gpa_raw"] == Decimal("4.25")
    assert updated_row["min_gpa_scale"] == "OUT_OF_5"
    assert updated_row["min_gpa_normalized"] == Decimal("85.00")
    assert updated_row["gpa_is_strict"] is True
    assert updated_row["min_age"] == 22
    assert updated_row["max_age"] == 40
    assert updated_row["allowed_gender"] == "MALE"
    assert updated_row["country_scope_type"] == "RESIDENCE_ONLY"
    assert updated_row["requires_completed_degree"] is False
    assert updated_row["min_experience_months"] == 12
    assert _decode_jsonb(updated_row["required_languages"]) == second_langs
    assert _decode_jsonb(updated_row["required_tests"]) == second_tests
    assert updated_row["funding_type"] == "PARTIAL"
    assert updated_row["benefits"] == ["HOUSING"]

    # 3. UPDATE clearing all nullable columns to NULL and benefits to [].
    clear_claim = await _reopen_and_claim()
    clear_bundle = ValidatedOpportunityBundle(
        cleaning_status=OpportunityCleaningStatus.COMPLETE,
        content_hash="4" * 64,
        matched_draft=_build_v1_1_draft(
            raw_grant_detail_id=raw_id,
            min_gpa_raw=None,
            min_gpa_scale=None,
            min_gpa_normalized=None,
            gpa_is_strict=False,
            min_age=None,
            max_age=None,
            allowed_gender=None,
            country_scope_type="EITHER",
            requires_completed_degree=None,
            min_experience_months=None,
            required_languages=None,
            required_tests=None,
            funding_type=None,
            benefits=[],
        ),
    )
    clear_receipt = await cleaning_repo.finalize_opportunity_atomic(
        _build_v1_1_command(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=clear_claim.claim_token,
            fencing_version=clear_claim.fencing_version,
            bundle=clear_bundle,
        )
    )
    assert clear_receipt.already_finalized is False
    assert clear_receipt.opportunity_id == opp_id

    async with db_pool.acquire() as conn:
        cleared_row = await conn.fetchrow(_V1_1_SELECT_SQL, opp_id)

    assert cleared_row is not None
    assert cleared_row["min_gpa_raw"] is None
    assert cleared_row["min_gpa_scale"] is None
    assert cleared_row["min_gpa_normalized"] is None
    assert cleared_row["gpa_is_strict"] is False
    assert cleared_row["min_age"] is None
    assert cleared_row["max_age"] is None
    assert cleared_row["allowed_gender"] is None
    assert cleared_row["country_scope_type"] == "EITHER"
    assert cleared_row["requires_completed_degree"] is None
    assert cleared_row["min_experience_months"] is None
    assert cleared_row["required_languages"] is None
    assert cleared_row["required_tests"] is None
    assert cleared_row["funding_type"] is None
    assert cleared_row["benefits"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "draft_overrides", "expected_db_values"),
    [
        (
            "partial_gpa_triplet",
            {
                "min_gpa_raw": Decimal("3.50"),
                "min_gpa_scale": None,
                "min_gpa_normalized": Decimal("87.50"),
            },
            {
                "min_gpa_raw": None,
                "min_gpa_scale": None,
                "min_gpa_normalized": None,
            },
        ),
        (
            "out_of_bounds_gpa_triplet",
            {
                "min_gpa_raw": Decimal("4.50"),
                "min_gpa_scale": "OUT_OF_4",
                "min_gpa_normalized": Decimal("112.50"),
            },
            {
                "min_gpa_raw": None,
                "min_gpa_scale": None,
                "min_gpa_normalized": None,
            },
        ),
        (
            "inverted_age_bounds",
            {"min_age": 35, "max_age": 20},
            {"min_age": None, "max_age": None},
        ),
        (
            "out_of_bounds_age_bounds",
            {"min_age": -1, "max_age": 150},
            {"min_age": None, "max_age": None},
        ),
        (
            "negative_experience_and_invalid_enums_and_benefits",
            {
                "min_experience_months": -6,
                "allowed_gender": "OTHER",
                "country_scope_type": "INVALID_SCOPE",
                "funding_type": "UNKNOWN_FUNDING",
                "benefits": ["TUITION", "BOGUS_BENEFIT"],
            },
            {
                "min_experience_months": None,
                "allowed_gender": None,
                "country_scope_type": "EITHER",
                "funding_type": None,
                "benefits": ["TUITION"],
            },
        ),
    ],
)
async def test_v1_1_quality_gate_sanitizes_invalid_drafts_for_postgres_checks(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
    db_pool: asyncpg.Pool,
    case_name: str,
    draft_overrides: dict[str, Any],
    expected_db_values: dict[str, Any],
) -> None:
    """QualityGateService sanitizes invalid drafts so finalize_opportunity_atomic hits no CheckViolationError."""
    source_id = await cleaning_harness.create_source(f"v11-chk-{case_name[:12]}")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id], total_details_extracted=1
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )
    claim = (await cleaning_repo.claim_next_records(op_id, limit=1, lease_seconds=60))[
        0
    ]

    draft = _build_v1_1_draft(raw_grant_detail_id=raw_id, **draft_overrides)
    assessment = Phase2Assessment(
        classification=InputClassification.COMPLETE,
        metadata=claim.metadata,
        parsed_payload={
            "schema_version": "1.1",
            "title": draft.title,
            "description": draft.description,
            "source_url": draft.source_url,
            "provider_institution_name": draft.provider_institution_name,
        },
    )
    bundle = QualityGateService().evaluate(draft, assessment)

    receipt = await cleaning_repo.finalize_opportunity_atomic(
        _build_v1_1_command(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=claim.claim_token,
            fencing_version=claim.fencing_version,
            bundle=bundle,
        )
    )

    assert receipt.already_finalized is False
    assert receipt.opportunity_id is not None

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(_V1_1_SELECT_SQL, receipt.opportunity_id)

    assert row is not None
    for col_name, expected_val in expected_db_values.items():
        assert row[col_name] == expected_val, f"{case_name}: mismatch on {col_name}"


@pytest.mark.asyncio
async def test_v1_1_full_pipeline_round_trip_to_postgres(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
    db_pool: asyncpg.Pool,
) -> None:
    """Full Phase 2 -> 3a -> 3b -> 4 -> 5 round-trip persists v1.1 fields without eligibility_text overwrite."""
    snapshot = await cleaning_repo.load_reference_snapshot()
    english = _find_by_name_en(snapshot.languages_master, "English")
    advanced = _find_by_name_en(snapshot.proficiency_levels, "Advanced")
    ielts = _find_by_name_en(snapshot.standardized_tests, "IELTS")
    toefl = _find_by_name_en(snapshot.standardized_tests, "TOEFL iBT")

    source_id = await cleaning_harness.create_source("v11-pipeline")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id], total_details_extracted=1
    )
    raw_source_url = f"https://portal.example.test/grants/pipeline-{op_id}"
    raw_payload = {
        "schema_version": "1.1",
        "title": "Afaq V1.1 Pipeline Fellowship",
        "description": "Full graduate fellowship with structured v1.1 requirements.",
        "provider_institution_name": "University of Oxford",
        "source_url": raw_source_url,
        "eligibility_text": (
            "<p>Narrative only: GPA 2.0/4.0, age 50, male only, 10 years experience, "
            "SAT 1500, French Native, self-funded, housing.</p>"
        ),
        "min_gpa_raw": "3.5/4.0 preferred",
        "age_requirement_raw": "between 18 and 30",
        "gender_requirement_raw": "women only",
        "country_scope_raw": "citizens only",
        "requires_completed_degree_raw": "yes",
        "experience_requirement_raw": "2 years",
        "required_languages_raw": ["English (Advanced)"],
        "required_tests_raw": ["IELTS 6.5 or TOEFL iBT 90"],
        "funding_type_raw": "fully funded",
        "benefits_raw": ["tuition", "stipend", "does not cover housing"],
    }
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        raw_payload=raw_payload,
        source_url=raw_source_url,
        final_application_url=f"https://apply.example.test/pipeline-{op_id}",
        link_verification_status="valid",
    )

    settings = Settings(
        cleaning_heartbeat_interval_sec=60,
        cleaning_lease_seconds=60,
        cleaning_circuit_breaker_threshold=1,
        cleaning_circuit_breaker_recovery_sec=30,
    )
    orchestrator = CleaningOrchestratorService(
        repo=cleaning_repo,
        breaker=CircuitBreakerService(failure_threshold=1),
        classifier=PayloadClassifierService(),
        normalizer=ContentNormalizerService(),
        matcher=ReferenceMatcherService(),
        quality_gate=QualityGateService(),
        settings=settings,
    )

    summary = await orchestrator.trigger_operation_cleaning(
        op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
    )

    assert summary is not None
    assert summary.total_raw_records == 1
    assert summary.complete_count == 1
    assert summary.incomplete_count == 0
    assert summary.failure_count == 0

    async with db_pool.acquire() as conn:
        cr_row = await conn.fetchrow(
            """
            SELECT completed_opportunity_id, outcome, input_contract_version
            FROM cleaning_results
            WHERE raw_grant_detail_id = $1
            """,
            raw_id,
        )
        state_status = await conn.fetchval(
            """
            SELECT processing_status
            FROM opportunity_cleaning_states
            WHERE raw_grant_detail_id = $1
            """,
            raw_id,
        )
        assert cr_row is not None
        assert cr_row["completed_opportunity_id"] is not None
        opp_row = await conn.fetchrow(
            _V1_1_SELECT_SQL, cr_row["completed_opportunity_id"]
        )

    assert state_status == "COMPLETED"
    assert cr_row["outcome"] == "COMPLETE"
    assert cr_row["input_contract_version"] == "1.1"
    assert opp_row is not None
    assert opp_row["eligibility_text"] == (
        "Narrative only: GPA 2.0/4.0, age 50, male only, 10 years experience, "
        "SAT 1500, French Native, self-funded, housing."
    )
    assert opp_row["min_gpa_raw"] == Decimal("3.50")
    assert opp_row["min_gpa_scale"] == "OUT_OF_4"
    assert opp_row["min_gpa_normalized"] == Decimal("87.50")
    assert opp_row["gpa_is_strict"] is False
    assert opp_row["min_age"] == 18
    assert opp_row["max_age"] == 30
    assert opp_row["allowed_gender"] == "FEMALE"
    assert opp_row["country_scope_type"] == "NATIONALITY_ONLY"
    assert opp_row["requires_completed_degree"] is True
    assert opp_row["min_experience_months"] == 24
    assert _decode_jsonb(opp_row["required_languages"]) == [
        {
            "language_id": str(english["id"]),
            "min_proficiency_level_id": str(advanced["id"]),
            "is_mandatory": True,
        }
    ]
    assert _decode_jsonb(opp_row["required_tests"]) == sorted(
        [
            {
                "test_id": str(ielts["id"]),
                "min_score": 6.5,
                "alternative_group": 1,
                "is_mandatory": True,
            },
            {
                "test_id": str(toefl["id"]),
                "min_score": 90.0,
                "alternative_group": 1,
                "is_mandatory": True,
            },
        ],
        key=lambda item: item["test_id"],
    )
    assert opp_row["funding_type"] == "FULL"
    assert opp_row["benefits"] == ["STIPEND", "TUITION"]
    assert isinstance(opp_row["content_hash"], str)
    assert len(opp_row["content_hash"]) == 64
