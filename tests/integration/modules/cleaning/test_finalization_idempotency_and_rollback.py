"""PostgreSQL integration tests for atomic finalization, rollback, and idempotency (IT-05..IT-08)."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from src.modules.cleaning.exceptions import (
    ERR_CLEANING_CORE_CONTENT_INVALID,
    CleaningInfrastructureError,
    CleaningReviewedRecordError,
)
from src.modules.cleaning.models import (
    CleaningResultOutcome,
    InputClassification,
    OpportunityCleaningStatus,
)
from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
)
from tests.integration.modules.cleaning.conftest import (
    CleaningIntegrationHarness,
    build_finalize_failure_command,
    build_finalize_opportunity_command,
)


@pytest.mark.asyncio
async def test_it05_fk_violation_triggers_full_rollback_without_affecting_batch(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-05: FK error in junction insert rolls back opportunity and result without touching siblings."""
    snapshot = await cleaning_repo.load_reference_snapshot()
    assert snapshot.countries, "Seeded countries are required for IT-05"
    valid_country_id = snapshot.countries[0]["id"]

    source_id = await cleaning_harness.create_source("it05")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=2,
    )
    good_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )
    bad_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )

    claims = await cleaning_repo.claim_next_records(op_id, limit=2, lease_seconds=60)
    claims_by_id = {c.metadata.raw_grant_detail_id: c for c in claims}
    assert set(claims_by_id) == {good_raw_id, bad_raw_id}

    good_claim = claims_by_id[good_raw_id]
    good_receipt = await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=good_raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=good_claim.claim_token,
            fencing_version=good_claim.fencing_version,
            eligible_country_ids=[valid_country_id],
        )
    )
    assert good_receipt.already_finalized is False
    assert good_receipt.opportunity_id is not None

    bad_claim = claims_by_id[bad_raw_id]
    non_existent_country_id = uuid4()
    bad_cmd = build_finalize_opportunity_command(
        raw_grant_detail_id=bad_raw_id,
        operation_id=op_id,
        source_id=source_id,
        claim_token=bad_claim.claim_token,
        fencing_version=bad_claim.fencing_version,
        eligible_country_ids=[non_existent_country_id],
    )
    with pytest.raises(CleaningInfrastructureError) as exc_info:
        await cleaning_repo.finalize_opportunity_atomic(bad_cmd)

    assert exc_info.value.phase == "PHASE_5"
    assert exc_info.value.details.get("sqlstate") == "23503"

    async with cleaning_harness.pool.acquire() as conn:
        bad_opp_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = $1",
            bad_raw_id,
        )
        bad_cr_count = await conn.fetchval(
            "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = $1",
            bad_raw_id,
        )
        bad_state = await conn.fetchval(
            "SELECT processing_status FROM opportunity_cleaning_states WHERE raw_grant_detail_id = $1",
            bad_raw_id,
        )
        good_opp_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = $1",
            good_raw_id,
        )
        good_junction_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunity_countries WHERE opportunity_id = $1",
            good_receipt.opportunity_id,
        )
        good_cr_count = await conn.fetchval(
            "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = $1",
            good_raw_id,
        )

    assert bad_opp_count == 0
    assert bad_cr_count == 0
    assert bad_state == "PROCESSING"
    assert good_opp_count == 1
    assert good_junction_count == 1
    assert good_cr_count == 1


@pytest.mark.asyncio
async def test_it06_invalid_record_finalized_as_failure_without_opportunity(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-06: finalize_failure_atomic records FAILURE in cleaning_results and FAILED in state."""
    source_id = await cleaning_harness.create_source("it06")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=1,
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        raw_payload={"schema_version": "1.0", "title": "Invalid", "description": "x"},
    )

    claims = await cleaning_repo.claim_next_records(op_id, limit=1, lease_seconds=60)
    assert len(claims) == 1
    claim = claims[0]

    receipt = await cleaning_repo.finalize_failure_atomic(
        build_finalize_failure_command(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            claim_token=claim.claim_token,
            fencing_version=claim.fencing_version,
            error_code=ERR_CLEANING_CORE_CONTENT_INVALID,
            error_message="Description shorter than minimum length",
            input_classification=InputClassification.INVALID,
        )
    )

    assert receipt.raw_grant_detail_id == raw_id
    assert receipt.outcome == CleaningResultOutcome.FAILURE
    assert receipt.opportunity_id is None
    assert receipt.already_finalized is False

    async with cleaning_harness.pool.acquire() as conn:
        opp_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = $1",
            raw_id,
        )
        cr_row = await conn.fetchrow(
            """
            SELECT outcome, completed_opportunity_id, failure_code, error_reasons, diagnostics
            FROM cleaning_results
            WHERE raw_grant_detail_id = $1
            """,
            raw_id,
        )
        state_row = await conn.fetchrow(
            """
            SELECT processing_status, input_classification, claim_token,
                   lease_expires_at, last_error_code, completed_at
            FROM opportunity_cleaning_states
            WHERE raw_grant_detail_id = $1
            """,
            raw_id,
        )

    assert opp_count == 0
    assert cr_row is not None
    assert cr_row["outcome"] == "FAILURE"
    assert cr_row["completed_opportunity_id"] is None
    assert cr_row["failure_code"] == ERR_CLEANING_CORE_CONTENT_INVALID
    error_reasons = json.loads(cr_row["error_reasons"])
    assert error_reasons[0]["error_code"] == ERR_CLEANING_CORE_CONTENT_INVALID

    assert state_row is not None
    assert state_row["processing_status"] == "FAILED"
    assert state_row["input_classification"] == "INVALID"
    assert state_row["claim_token"] is None
    assert state_row["lease_expires_at"] is None
    assert state_row["last_error_code"] == ERR_CLEANING_CORE_CONTENT_INVALID
    assert state_row["completed_at"] is not None


@pytest.mark.asyncio
async def test_it07_idempotency_and_lost_commit_recovery(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-07: Existing cleaning_results triggers idempotent recovery without duplicate writes."""
    source_id = await cleaning_harness.create_source("it07")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=3,
    )
    opp_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )
    fail_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )
    lookup_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )

    claims = await cleaning_repo.claim_next_records(op_id, limit=3, lease_seconds=60)
    claims_by_id = {c.metadata.raw_grant_detail_id: c for c in claims}

    # (a) Simulate lost-COMMIT state: opportunity + cleaning_results already committed
    # while opportunity_cleaning_states still holds the active PROCESSING claim.
    existing_opp_id = uuid4()
    async with cleaning_harness.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO opportunities (
                id, raw_grant_detail_id, source_id, source_url,
                title, description, cleaning_status
            )
            VALUES ($1, $2, $3, $4, $5, $6, 'COMPLETE'::opportunity_cleaning_status)
            """,
            existing_opp_id,
            opp_raw_id,
            source_id,
            f"https://portal.example.test/grants/{opp_raw_id}",
            "Previously Committed Opportunity",
            "Already committed prior to lost commit ack.",
        )
        await conn.execute(
            """
            INSERT INTO cleaning_results (
                raw_grant_detail_id, completed_opportunity_id,
                outcome, diagnostics, completed_at
            )
            VALUES ($1, $2, 'COMPLETE'::cleaning_result_outcome, '[]'::jsonb, NOW())
            """,
            opp_raw_id,
            existing_opp_id,
        )

    opp_claim = claims_by_id[opp_raw_id]
    recovered_opp_receipt = await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=opp_raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=opp_claim.claim_token,
            fencing_version=opp_claim.fencing_version,
        )
    )
    assert recovered_opp_receipt.already_finalized is True
    assert recovered_opp_receipt.outcome == CleaningResultOutcome.COMPLETE
    assert recovered_opp_receipt.opportunity_id == existing_opp_id

    # (b) Same idempotency guard for finalize_failure_atomic
    async with cleaning_harness.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO cleaning_results (
                raw_grant_detail_id, completed_opportunity_id,
                outcome, failure_code, completed_at
            )
            VALUES ($1, NULL, 'FAILURE'::cleaning_result_outcome, 'ERR_PREV', NOW())
            """,
            fail_raw_id,
        )

    fail_claim = claims_by_id[fail_raw_id]
    recovered_fail_receipt = await cleaning_repo.finalize_failure_atomic(
        build_finalize_failure_command(
            raw_grant_detail_id=fail_raw_id,
            operation_id=op_id,
            claim_token=fail_claim.claim_token,
            fencing_version=fail_claim.fencing_version,
        )
    )
    assert recovered_fail_receipt.already_finalized is True
    assert recovered_fail_receipt.outcome == CleaningResultOutcome.FAILURE
    assert recovered_fail_receipt.opportunity_id is None

    # (c) find_existing_result returns None before finalization and ExistingResultSummary after
    assert await cleaning_repo.find_existing_result(lookup_raw_id) is None

    lookup_claim = claims_by_id[lookup_raw_id]
    committed_receipt = await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=lookup_raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=lookup_claim.claim_token,
            fencing_version=lookup_claim.fencing_version,
            cleaning_status=OpportunityCleaningStatus.INCOMPLETE,
        )
    )
    assert committed_receipt.already_finalized is False

    summary = await cleaning_repo.find_existing_result(lookup_raw_id)
    assert summary is not None
    assert summary.raw_grant_detail_id == lookup_raw_id
    assert summary.outcome == CleaningResultOutcome.INCOMPLETE
    assert summary.opportunity_id == committed_receipt.opportunity_id
    assert summary.finalized_at is not None

    async with cleaning_harness.pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = $1",
                opp_raw_id,
            )
            == 1
        )
        assert (
            await conn.fetchval(
                "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = $1",
                opp_raw_id,
            )
            == 1
        )
        assert (
            await conn.fetchval(
                "SELECT processing_status FROM opportunity_cleaning_states WHERE raw_grant_detail_id = $1",
                opp_raw_id,
            )
            == "COMPLETED"
        )
        assert (
            await conn.fetchval(
                "SELECT processing_status FROM opportunity_cleaning_states WHERE raw_grant_detail_id = $1",
                fail_raw_id,
            )
            == "FAILED"
        )


@pytest.mark.asyncio
async def test_it08_human_reviewed_opportunity_protected_from_overwrite(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-08: Existing opportunities row with is_human_reviewed=TRUE raises CleaningReviewedRecordError."""
    source_id = await cleaning_harness.create_source("it08")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=1,
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )

    claims = await cleaning_repo.claim_next_records(op_id, limit=1, lease_seconds=60)
    assert len(claims) == 1
    claim = claims[0]

    reviewed_opp_id = uuid4()
    async with cleaning_harness.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO opportunities (
                id, raw_grant_detail_id, source_id, source_url,
                title, description, cleaning_status, publication_status,
                is_human_reviewed, reviewed_at
            )
            VALUES (
                $1, $2, $3, $4,
                'Human Curated Title', 'Human Curated Description',
                'COMPLETE'::opportunity_cleaning_status,
                'PUBLISHED'::opportunity_publication_status,
                TRUE, NOW()
            )
            """,
            reviewed_opp_id,
            raw_id,
            source_id,
            f"https://portal.example.test/grants/{raw_id}",
        )

    cmd = build_finalize_opportunity_command(
        raw_grant_detail_id=raw_id,
        operation_id=op_id,
        source_id=source_id,
        claim_token=claim.claim_token,
        fencing_version=claim.fencing_version,
        title="Automated Overwrite Attempt",
    )
    with pytest.raises(CleaningReviewedRecordError):
        await cleaning_repo.finalize_opportunity_atomic(cmd)

    async with cleaning_harness.pool.acquire() as conn:
        opp_row = await conn.fetchrow(
            """
            SELECT title, description, publication_status, is_human_reviewed
            FROM opportunities
            WHERE id = $1
            """,
            reviewed_opp_id,
        )
        cr_count = await conn.fetchval(
            "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = $1",
            raw_id,
        )

    assert opp_row is not None
    assert opp_row["title"] == "Human Curated Title"
    assert opp_row["description"] == "Human Curated Description"
    assert opp_row["publication_status"] == "PUBLISHED"
    assert opp_row["is_human_reviewed"] is True
    assert cr_count == 0


@pytest.mark.asyncio
async def test_unreviewed_existing_opportunity_without_result_is_updated_and_junctions_replaced(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """F4: Unreviewed existing opportunity without cleaning_results is updated and junctions replaced."""
    snapshot = await cleaning_repo.load_reference_snapshot()
    assert snapshot.countries, "Seeded countries are required for F4 regression test"
    old_country_id = snapshot.countries[0]["id"]
    new_country_ids = (
        [snapshot.countries[1]["id"]] if len(snapshot.countries) >= 2 else []
    )

    source_id = await cleaning_harness.create_source("f4-unreviewed")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=1,
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )

    existing_opp_id = uuid4()
    async with cleaning_harness.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO opportunities (
                id, raw_grant_detail_id, source_id, source_url,
                title, description, cleaning_status, is_human_reviewed
            )
            VALUES (
                $1, $2, $3, $4,
                'Old Draft Title', 'Old Draft Description',
                'INCOMPLETE'::opportunity_cleaning_status, FALSE
            )
            """,
            existing_opp_id,
            raw_id,
            source_id,
            f"https://portal.example.test/grants/{raw_id}",
        )
        await conn.execute(
            """
            INSERT INTO opportunity_countries (opportunity_id, country_id)
            VALUES ($1, $2)
            """,
            existing_opp_id,
            old_country_id,
        )

    claims = await cleaning_repo.claim_next_records(op_id, limit=1, lease_seconds=60)
    assert len(claims) == 1
    claim = claims[0]

    receipt = await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            source_id=source_id,
            claim_token=claim.claim_token,
            fencing_version=claim.fencing_version,
            title="Updated Final Title",
            eligible_country_ids=new_country_ids,
        )
    )

    assert receipt.already_finalized is False
    assert receipt.opportunity_id == existing_opp_id
    assert receipt.outcome == CleaningResultOutcome.COMPLETE

    async with cleaning_harness.pool.acquire() as conn:
        opp_row = await conn.fetchrow(
            """
            SELECT id, title, is_human_reviewed, cleaning_status
            FROM opportunities
            WHERE raw_grant_detail_id = $1
            """,
            raw_id,
        )
        country_rows = await conn.fetch(
            """
            SELECT country_id
            FROM opportunity_countries
            WHERE opportunity_id = $1
            """,
            existing_opp_id,
        )
        cr_row = await conn.fetchrow(
            """
            SELECT outcome, completed_opportunity_id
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

    assert opp_row is not None
    assert opp_row["id"] == existing_opp_id
    assert opp_row["title"] == "Updated Final Title"
    assert opp_row["is_human_reviewed"] is False
    assert opp_row["cleaning_status"] == "COMPLETE"

    actual_country_ids = {row["country_id"] for row in country_rows}
    assert old_country_id not in actual_country_ids
    assert actual_country_ids == set(new_country_ids)

    assert cr_row is not None
    assert cr_row["outcome"] == "COMPLETE"
    assert cr_row["completed_opportunity_id"] == existing_opp_id
    assert state_status == "COMPLETED"
