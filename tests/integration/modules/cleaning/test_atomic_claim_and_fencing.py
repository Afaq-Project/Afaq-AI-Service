"""PostgreSQL integration tests for atomic claiming, lease fencing, and worker settings (IT-01..IT-04)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from src.modules.cleaning.exceptions import CleaningClaimLostError
from src.modules.cleaning.models import CleaningResultOutcome
from tests.integration.modules.cleaning.conftest import (
    CleaningIntegrationHarness,
    build_finalize_failure_command,
    build_finalize_opportunity_command,
)


@pytest.mark.asyncio
async def test_it01_concurrent_workers_skip_locked_zero_overlap(
    cleaning_harness: CleaningIntegrationHarness,
) -> None:
    """IT-01: Concurrent claim_next_records calls never claim the same raw record."""
    source_id = await cleaning_harness.create_source("it01")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=6,
    )
    raw_ids = [
        await cleaning_harness.create_raw_grant_detail(
            operation_id=op_id,
            source_id=source_id,
        )
        for _ in range(6)
    ]

    worker_1 = cleaning_harness.make_repo(worker_id="it01-worker-1")
    worker_2 = cleaning_harness.make_repo(worker_id="it01-worker-2")
    await asyncio.gather(worker_1.connect(), worker_2.connect())

    claimed_1, claimed_2 = await asyncio.gather(
        worker_1.claim_next_records(op_id, limit=3, lease_seconds=60),
        worker_2.claim_next_records(op_id, limit=3, lease_seconds=60),
    )

    ids_1 = {rec.metadata.raw_grant_detail_id for rec in claimed_1}
    ids_2 = {rec.metadata.raw_grant_detail_id for rec in claimed_2}

    assert ids_1.isdisjoint(ids_2)
    assert ids_1 | ids_2 == set(raw_ids)
    assert len(claimed_1) + len(claimed_2) == 6

    all_claimed = claimed_1 + claimed_2
    claim_tokens = [rec.claim_token for rec in all_claimed]
    assert len(set(claim_tokens)) == 6
    for rec in all_claimed:
        assert rec.fencing_version == 1
        assert rec.retry_count == 1
        assert rec.lease_expires_at > datetime.now(UTC)

    # All 6 records are actively leased; a third claim yields nothing.
    extra = await worker_1.claim_next_records(op_id, limit=5, lease_seconds=60)
    assert extra == []

    async with cleaning_harness.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT raw_grant_detail_id, processing_status, claim_token, fencing_version
            FROM opportunity_cleaning_states
            WHERE raw_grant_detail_id = ANY($1::uuid[])
            """,
            raw_ids,
        )
    assert len(rows) == 6
    tokens_by_raw = {row["raw_grant_detail_id"]: row["claim_token"] for row in rows}
    versions_by_raw = {
        row["raw_grant_detail_id"]: row["fencing_version"] for row in rows
    }
    for rec in all_claimed:
        raw_id = rec.metadata.raw_grant_detail_id
        assert tokens_by_raw[raw_id] == rec.claim_token
        assert versions_by_raw[raw_id] == 1


@pytest.mark.asyncio
async def test_it02_expired_lease_reclaimed_and_stale_worker_fenced(
    cleaning_harness: CleaningIntegrationHarness,
) -> None:
    """IT-02: Expired lease is reclaimed by Worker 2; Worker 1 is fenced out."""
    source_id = await cleaning_harness.create_source("it02")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=1,
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
    )

    worker_1 = cleaning_harness.make_repo(worker_id="it02-worker-1")
    worker_2 = cleaning_harness.make_repo(worker_id="it02-worker-2")
    await asyncio.gather(worker_1.connect(), worker_2.connect())

    w1_claims = await worker_1.claim_next_records(op_id, limit=1, lease_seconds=60)
    assert len(w1_claims) == 1
    w1_claim = w1_claims[0]
    assert w1_claim.fencing_version == 1

    # Expire Worker 1's lease deterministically in PostgreSQL.
    async with cleaning_harness.pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE opportunity_cleaning_states
            SET lease_expires_at = NOW() - INTERVAL '10 seconds'
            WHERE raw_grant_detail_id = $1
            """,
            raw_id,
        )

    w2_claims = await worker_2.claim_next_records(op_id, limit=1, lease_seconds=60)
    assert len(w2_claims) == 1
    w2_claim = w2_claims[0]
    assert w2_claim.metadata.raw_grant_detail_id == raw_id
    assert w2_claim.fencing_version == 2
    assert w2_claim.retry_count == 2
    assert w2_claim.claim_token != w1_claim.claim_token

    # Worker 1's stale lease renewal and finalization attempts must be rejected.
    renewed_w1 = await worker_1.renew_lease(
        raw_grant_detail_id=raw_id,
        claim_token=w1_claim.claim_token,
        fencing_version=w1_claim.fencing_version,
        lease_seconds=60,
    )
    assert renewed_w1 is False

    stale_opp_cmd = build_finalize_opportunity_command(
        raw_grant_detail_id=raw_id,
        operation_id=op_id,
        source_id=source_id,
        claim_token=w1_claim.claim_token,
        fencing_version=w1_claim.fencing_version,
    )
    with pytest.raises(CleaningClaimLostError):
        await worker_1.finalize_opportunity_atomic(stale_opp_cmd)

    stale_fail_cmd = build_finalize_failure_command(
        raw_grant_detail_id=raw_id,
        operation_id=op_id,
        claim_token=w1_claim.claim_token,
        fencing_version=w1_claim.fencing_version,
    )
    with pytest.raises(CleaningClaimLostError):
        await worker_1.finalize_failure_atomic(stale_fail_cmd)

    # Worker 2 holds the active lease and can renew and finalize cleanly.
    renewed_w2 = await worker_2.renew_lease(
        raw_grant_detail_id=raw_id,
        claim_token=w2_claim.claim_token,
        fencing_version=w2_claim.fencing_version,
        lease_seconds=120,
    )
    assert renewed_w2 is True

    valid_cmd = build_finalize_opportunity_command(
        raw_grant_detail_id=raw_id,
        operation_id=op_id,
        source_id=source_id,
        claim_token=w2_claim.claim_token,
        fencing_version=w2_claim.fencing_version,
    )
    receipt = await worker_2.finalize_opportunity_atomic(valid_cmd)
    assert receipt.already_finalized is False
    assert receipt.outcome == CleaningResultOutcome.COMPLETE
    assert receipt.opportunity_id is not None

    async with cleaning_harness.pool.acquire() as conn:
        opp_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = $1",
            raw_id,
        )
        cr_count = await conn.fetchval(
            "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = $1",
            raw_id,
        )
        state_status = await conn.fetchval(
            "SELECT processing_status FROM opportunity_cleaning_states WHERE raw_grant_detail_id = $1",
            raw_id,
        )
    assert opp_count == 1
    assert cr_count == 1
    assert state_status == "COMPLETED"


@pytest.mark.asyncio
async def test_it03_failed_or_exhausted_retries_never_claimed(
    cleaning_harness: CleaningIntegrationHarness,
) -> None:
    """IT-03: FAILED rows and rows with retry_count >= max_retries are excluded from claim_next_records."""
    source_id = await cleaning_harness.create_source("it03")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=4,
    )
    failed_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )
    exhausted_pending_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )
    exhausted_expired_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )
    eligible_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id, source_id=source_id
    )

    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=failed_raw_id,
        processing_status="FAILED",
        retry_count=1,
        max_retries=3,
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=exhausted_pending_id,
        processing_status="PENDING",
        retry_count=3,
        max_retries=3,
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=exhausted_expired_id,
        processing_status="PROCESSING",
        retry_count=3,
        max_retries=3,
        lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    await cleaning_harness.insert_cleaning_state(
        raw_grant_detail_id=eligible_raw_id,
        processing_status="PENDING",
        retry_count=0,
        max_retries=3,
    )

    repo = cleaning_harness.make_repo(worker_id="it03-worker")
    await repo.connect()

    claimed = await repo.claim_next_records(op_id, limit=10, lease_seconds=60)
    claimed_ids: list[UUID] = [rec.metadata.raw_grant_detail_id for rec in claimed]

    assert claimed_ids == [eligible_raw_id]


@pytest.mark.asyncio
async def test_it04_worker_concurrency_limit_from_system_settings(
    cleaning_harness: CleaningIntegrationHarness,
) -> None:
    """IT-04: get_worker_concurrency_limit reads system_settings, defaults to 4, and clamps to [1, 32]."""
    repo = cleaning_harness.make_repo(worker_id="it04-worker")
    await repo.connect()

    # Missing key -> default 4
    await cleaning_harness.delete_system_setting("cleaning_worker_concurrency")
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 4
    assert await repo.get_worker_concurrency_limit("missing_it04_key") == 4

    # Valid values in [1, 32]
    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 1)
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 1

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 12)
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 12

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 32)
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 32

    # Out-of-range values clamped to [1, 32]
    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 0)
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 1

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", -5)
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 1

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 99)
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 32

    # Object/string/invalid representations
    await cleaning_harness.set_system_setting(
        "cleaning_worker_concurrency", {"value": 8}
    )
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 8

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", "16")
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 16

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", True)
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 4

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", "invalid")
    assert await repo.get_worker_concurrency_limit("cleaning_worker_concurrency") == 4


@pytest.mark.asyncio
async def test_it04_mid_flight_concurrency_update_takes_effect_on_next_run(
    cleaning_harness: CleaningIntegrationHarness,
) -> None:
    """IT-04: Mid-flight system_settings update does not alter an active orchestrator run, only the next run."""
    from src.modules.cleaning.models import TriggerSource
    from src.modules.cleaning.services.circuit_breaker_service import (
        CircuitBreakerService,
    )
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

    source_id = await cleaning_harness.create_source("it04-midflight")
    op_1 = await cleaning_harness.create_operation(
        source_ids=[source_id], total_details_extracted=2
    )
    op_2 = await cleaning_harness.create_operation(
        source_ids=[source_id], total_details_extracted=2
    )
    for op_id in (op_1, op_2):
        for idx in range(2):
            await cleaning_harness.create_raw_grant_detail(
                operation_id=op_id,
                source_id=source_id,
                source_url=f"https://portal.example.test/grants/{op_id}/{idx}",
                final_application_url=f"https://apply.example.test/{op_id}/{idx}",
                link_verification_status="valid",
                raw_payload={
                    "schema_version": "1.0",
                    "title": f"Grant {idx}",
                    "description": "Full graduate fellowship covering tuition.",
                    "provider_institution_name": "Oxford University",
                    "source_url": f"https://portal.example.test/grants/{op_id}/{idx}",
                },
            )

    repo = cleaning_harness.make_repo(worker_id="it04-midflight-worker")
    await repo.connect()

    claim_limits: list[tuple[UUID, int]] = []
    orig_claim = repo.claim_next_records
    first_claim_seen = asyncio.Event()
    allow_first_run_continue = asyncio.Event()

    async def spy_claim(
        operation_id: UUID, limit: int, lease_seconds: int
    ) -> list[Any]:
        claim_limits.append((operation_id, limit))
        if operation_id == op_1 and not first_claim_seen.is_set():
            first_claim_seen.set()
            await allow_first_run_continue.wait()
        return await orig_claim(operation_id, limit, lease_seconds)

    repo.claim_next_records = spy_claim  # type: ignore[method-assign]

    settings = Settings(cleaning_heartbeat_interval_sec=60, cleaning_lease_seconds=120)
    orchestrator = CleaningOrchestratorService(
        repo=repo,
        breaker=CircuitBreakerService(),
        classifier=PayloadClassifierService(),
        normalizer=ContentNormalizerService(),
        matcher=ReferenceMatcherService(),
        quality_gate=QualityGateService(),
        settings=settings,
    )

    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 1)
    run_1_task = asyncio.create_task(
        orchestrator.trigger_operation_cleaning(
            op_1, TriggerSource.SCRAPE_COMPLETION_HOOK
        )
    )
    await first_claim_seen.wait()
    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 3)
    allow_first_run_continue.set()
    await run_1_task

    await orchestrator.trigger_operation_cleaning(
        op_2, TriggerSource.SCRAPE_COMPLETION_HOOK
    )

    op1_limits = [limit for op, limit in claim_limits if op == op_1]
    op2_limits = [limit for op, limit in claim_limits if op == op_2]
    assert op1_limits and all(lim == 1 for lim in op1_limits)
    assert op2_limits and all(lim == 3 for lim in op2_limits)
