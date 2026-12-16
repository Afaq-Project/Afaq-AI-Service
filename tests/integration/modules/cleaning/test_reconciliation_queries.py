"""PostgreSQL integration tests for reconciliation queries, advisory locks, readiness, and reference snapshots."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from src.modules.cleaning.exceptions import ERR_CLEANING_MAX_RETRIES_EXCEEDED
from src.modules.cleaning.models import OpportunityCleaningStatus
from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
)
from tests.integration.modules.cleaning.conftest import (
    CleaningIntegrationHarness,
    build_finalize_failure_command,
    build_finalize_opportunity_command,
)


@pytest.mark.asyncio
async def test_it11_reconciliation_excludes_operation_with_any_active_lease(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-11: Any active PROCESSING lease (lease_expires_at > NOW()) excludes the entire operation."""
    source_id = await cleaning_harness.create_source("it11")
    past_grace = datetime.now(UTC) - timedelta(minutes=10)

    op_completed = await cleaning_harness.create_operation(
        status="completed",
        completed_at=past_grace,
        source_ids=[source_id],
        total_details_extracted=2,
    )
    active_raw_1 = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_completed, source_id=source_id
    )
    # Second record is completely uncleaned/pending, yet the active sibling must block sweep pickup.
    await cleaning_harness.create_raw_grant_detail(
        operation_id=op_completed, source_id=source_id
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=active_raw_1,
        processing_status="PROCESSING",
        retry_count=1,
        max_retries=3,
        claim_token=uuid4(),
        fencing_version=1,
        lease_owner="active-worker-a",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    op_partial = await cleaning_harness.create_operation(
        status="partial",
        completed_at=past_grace,
        source_ids=[source_id],
        total_details_extracted=2,
    )
    active_raw_2 = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_partial, source_id=source_id
    )
    expired_sibling = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_partial, source_id=source_id
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=active_raw_2,
        processing_status="PROCESSING",
        retry_count=1,
        max_retries=3,
        claim_token=uuid4(),
        fencing_version=1,
        lease_owner="active-worker-b",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=expired_sibling,
        processing_status="PROCESSING",
        retry_count=1,
        max_retries=3,
        claim_token=uuid4(),
        fencing_version=1,
        lease_owner="crashed-worker",
        lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )

    candidates = await cleaning_repo.find_unprocessed_or_stalled_operations(
        grace_period_seconds=120,
        limit=100,
    )
    assert op_completed not in candidates
    assert op_partial not in candidates


@pytest.mark.asyncio
async def test_it12_reconciliation_excludes_operations_within_grace_period(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-12: Completed/partial operations inside grace_period_seconds (120s) and running ops are excluded."""
    source_id = await cleaning_harness.create_source("it12")
    within_grace = datetime.now(UTC) - timedelta(seconds=30)

    op_recent_completed = await cleaning_harness.create_operation(
        status="completed",
        completed_at=within_grace,
        source_ids=[source_id],
        total_details_extracted=1,
    )
    await cleaning_harness.create_raw_grant_detail(
        operation_id=op_recent_completed, source_id=source_id
    )

    op_recent_partial = await cleaning_harness.create_operation(
        status="partial",
        completed_at=within_grace,
        source_ids=[source_id],
        total_details_extracted=1,
    )
    await cleaning_harness.create_raw_grant_detail(
        operation_id=op_recent_partial, source_id=source_id
    )

    op_running = await cleaning_harness.create_operation(
        status="running",
        completed_at=None,
        source_ids=[source_id],
        total_details_extracted=1,
    )
    await cleaning_harness.create_raw_grant_detail(
        operation_id=op_running, source_id=source_id
    )

    candidates = await cleaning_repo.find_unprocessed_or_stalled_operations(
        grace_period_seconds=120,
        limit=100,
    )
    assert op_recent_completed not in candidates
    assert op_recent_partial not in candidates
    assert op_running not in candidates


@pytest.mark.asyncio
async def test_it13_reconciliation_picks_up_missed_and_expired_lease_operations(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-13: Operations past grace period with uncleaned or expired-lease rows are picked up in order."""
    source_id = await cleaning_harness.create_source("it13")
    now = datetime.now(UTC)

    # 1. Missed completed operation (no cleaning_states yet)
    op_missed = await cleaning_harness.create_operation(
        status="completed",
        completed_at=now - timedelta(minutes=12),
        source_ids=[source_id],
        total_details_extracted=1,
    )
    await cleaning_harness.create_raw_grant_detail(
        operation_id=op_missed, source_id=source_id
    )

    # 2. Stalled partial operation (1 completed, 1 expired PROCESSING lease with retries left)
    op_stalled = await cleaning_harness.create_operation(
        status="partial",
        completed_at=now - timedelta(minutes=8),
        source_ids=[source_id],
        total_details_extracted=2,
    )
    done_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_stalled, source_id=source_id
    )
    stalled_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_stalled, source_id=source_id
    )
    done_claims = await cleaning_repo.claim_next_records(
        op_stalled, limit=1, lease_seconds=60
    )
    assert len(done_claims) == 1
    assert done_claims[0].metadata.raw_grant_detail_id == done_raw_id
    await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=done_raw_id,
            operation_id=op_stalled,
            source_id=source_id,
            claim_token=done_claims[0].claim_token,
            fencing_version=done_claims[0].fencing_version,
        )
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=stalled_raw_id,
        processing_status="PROCESSING",
        retry_count=1,
        max_retries=3,
        claim_token=uuid4(),
        fencing_version=1,
        lease_owner="crashed-worker",
        lease_expires_at=now - timedelta(minutes=4),
    )

    # 3. Fully finalized operation (must NOT be picked up)
    op_finished = await cleaning_harness.create_operation(
        status="completed",
        completed_at=now - timedelta(minutes=15),
        source_ids=[source_id],
        total_details_extracted=1,
    )
    finished_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_finished, source_id=source_id
    )
    fin_claims = await cleaning_repo.claim_next_records(
        op_finished, limit=1, lease_seconds=60
    )
    await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=finished_raw_id,
            operation_id=op_finished,
            source_id=source_id,
            claim_token=fin_claims[0].claim_token,
            fencing_version=fin_claims[0].fencing_version,
        )
    )

    # 4. Operation whose remaining uncleaned row exhausted max_retries
    # (picked up by reconciliation so claim_next_records can dead-letter it)
    op_exhausted = await cleaning_harness.create_operation(
        status="completed",
        completed_at=now - timedelta(minutes=15),
        source_ids=[source_id],
        total_details_extracted=1,
    )
    exhausted_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_exhausted, source_id=source_id
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=exhausted_raw_id,
        processing_status="PROCESSING",
        retry_count=3,
        max_retries=3,
        claim_token=uuid4(),
        fencing_version=3,
        lease_expires_at=now - timedelta(minutes=4),
    )

    candidates = await cleaning_repo.find_unprocessed_or_stalled_operations(
        grace_period_seconds=120,
        limit=100,
    )
    assert op_missed in candidates
    assert op_stalled in candidates
    assert candidates.index(op_missed) < candidates.index(op_stalled)
    assert op_finished not in candidates
    assert op_exhausted in candidates

    # claim_next_records dead-letters the exhausted expired lease row
    exhausted_claims = await cleaning_repo.claim_next_records(
        op_exhausted, limit=10, lease_seconds=60
    )
    assert exhausted_claims == []
    async with cleaning_harness.pool.acquire() as conn:
        state_status = await conn.fetchval(
            "SELECT processing_status FROM opportunity_cleaning_states WHERE raw_grant_detail_id = $1",
            exhausted_raw_id,
        )
        cr_row = await conn.fetchrow(
            "SELECT outcome::text AS outcome, failure_code FROM cleaning_results WHERE raw_grant_detail_id = $1",
            exhausted_raw_id,
        )
    assert state_status == "FAILED"
    assert cr_row is not None
    assert cr_row["outcome"] == "FAILURE"
    assert cr_row["failure_code"] == ERR_CLEANING_MAX_RETRIES_EXCEEDED

    # Verify limit handling
    assert (
        await cleaning_repo.find_unprocessed_or_stalled_operations(
            grace_period_seconds=120, limit=0
        )
        == []
    )
    limited = await cleaning_repo.find_unprocessed_or_stalled_operations(
        grace_period_seconds=120,
        limit=1,
    )
    assert len(limited) == 1


@pytest.mark.asyncio
async def test_advisory_locks_contention_between_two_repositories(
    cleaning_harness: CleaningIntegrationHarness,
) -> None:
    """Two separate CleaningRepository instances contend cleanly on sweep and operation advisory locks."""
    repo_a = cleaning_harness.make_repo(worker_id="lock-repo-a")
    repo_b = cleaning_harness.make_repo(worker_id="lock-repo-b")
    await asyncio.gather(repo_a.connect(), repo_b.connect())

    # 1. Reconciliation sweep advisory lock contention
    assert await repo_a.try_acquire_reconciliation_sweep_lock() is True
    assert await repo_a.try_acquire_reconciliation_sweep_lock() is False
    assert await repo_b.try_acquire_reconciliation_sweep_lock() is False

    await repo_a.release_reconciliation_sweep_lock()
    assert await repo_b.try_acquire_reconciliation_sweep_lock() is True
    await repo_b.release_reconciliation_sweep_lock()

    # 2. Per-operation advisory lock contention
    op_1 = uuid4()
    op_2 = uuid4()
    assert await repo_a.try_acquire_operation_lock(op_1) is True
    assert await repo_a.try_acquire_operation_lock(op_1) is False
    assert await repo_b.try_acquire_operation_lock(op_1) is False
    # Different operation IDs do not block each other
    assert await repo_b.try_acquire_operation_lock(op_2) is True

    await repo_a.release_operation_lock(op_1)
    assert await repo_b.try_acquire_operation_lock(op_1) is True

    # Closing repo_b must also release any remaining held advisory locks cleanly.
    await repo_b.close()
    assert await repo_a.try_acquire_operation_lock(op_1) is True
    assert await repo_a.try_acquire_operation_lock(op_2) is True
    await repo_a.release_operation_lock(op_1)
    await repo_a.release_operation_lock(op_2)


@pytest.mark.asyncio
async def test_readiness_system_settings_and_reference_snapshot(
    cleaning_repo: CleaningRepository,
) -> None:
    """Verify check_readiness(), seeded system_settings read, and load_reference_snapshot()."""
    assert await cleaning_repo.check_readiness() is True

    concurrency = await cleaning_repo.get_worker_concurrency_limit(
        "cleaning_worker_concurrency"
    )
    assert 1 <= concurrency <= 32

    snapshot = await cleaning_repo.load_reference_snapshot()
    assert len(snapshot.countries) >= 1
    assert len(snapshot.cities) >= 1
    assert len(snapshot.institutions) >= 1
    assert len(snapshot.majors) >= 1
    assert len(snapshot.major_categories) >= 1
    assert len(snapshot.education_levels) >= 1
    assert len(snapshot.opportunity_types) >= 1
    assert len(snapshot.special_statuses) >= 1
    assert len(snapshot.languages_master) >= 1

    country_isos = {c["iso_code"] for c in snapshot.countries}
    assert "JOR" in country_isos
    lang_isos = {lang["iso_code"] for lang in snapshot.languages_master}
    assert {"en", "ar"}.issubset(lang_isos)


@pytest.mark.asyncio
async def test_get_operation_progress_aggregates_outcomes(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """Verify get_operation_progress() counts COMPLETE, INCOMPLETE, FAILURE, and pending records."""
    source_id = await cleaning_harness.create_source("progress")
    op_id = await cleaning_harness.create_operation(
        status="completed",
        source_ids=[source_id],
        total_details_extracted=4,
    )
    empty_op_id = await cleaning_harness.create_operation(
        status="completed",
        source_ids=[source_id],
        total_details_extracted=0,
    )

    raw_complete = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )
    raw_incomplete = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )
    raw_failure = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )
    await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )

    claims = await cleaning_repo.claim_next_records(op_id, limit=3, lease_seconds=60)
    claims_by_id = {c.metadata.raw_grant_detail_id: c for c in claims}
    assert set(claims_by_id) == {raw_complete, raw_incomplete, raw_failure}

    await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=raw_complete,
            operation_id=op_id,
            source_id=source_id,
            claim_token=claims_by_id[raw_complete].claim_token,
            fencing_version=claims_by_id[raw_complete].fencing_version,
            cleaning_status=OpportunityCleaningStatus.COMPLETE,
        )
    )
    await cleaning_repo.finalize_opportunity_atomic(
        build_finalize_opportunity_command(
            raw_grant_detail_id=raw_incomplete,
            operation_id=op_id,
            source_id=source_id,
            claim_token=claims_by_id[raw_incomplete].claim_token,
            fencing_version=claims_by_id[raw_incomplete].fencing_version,
            cleaning_status=OpportunityCleaningStatus.INCOMPLETE,
        )
    )
    await cleaning_repo.finalize_failure_atomic(
        build_finalize_failure_command(
            raw_grant_detail_id=raw_failure,
            operation_id=op_id,
            claim_token=claims_by_id[raw_failure].claim_token,
            fencing_version=claims_by_id[raw_failure].fencing_version,
        )
    )

    progress = await cleaning_repo.get_operation_progress(op_id)
    assert progress.operation_id == op_id
    assert progress.total_raw_records == 4
    assert progress.complete_count == 1
    assert progress.incomplete_count == 1
    assert progress.failure_count == 1
    assert progress.pending_or_processing_count == 1

    empty_progress = await cleaning_repo.get_operation_progress(empty_op_id)
    assert empty_progress.total_raw_records == 0
    assert empty_progress.complete_count == 0
    assert empty_progress.incomplete_count == 0
    assert empty_progress.failure_count == 0
    assert empty_progress.pending_or_processing_count == 0
