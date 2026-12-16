"""PostgreSQL integration tests for operation completion and reconciliation (IT-09, IT-10, IT-14)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import asyncpg
import pytest

from src.modules.cleaning.models import (
    CleaningResultOutcome,
    FinalizeFailureCommand,
    FinalizeOpportunityCommand,
    OperationCleaningCompletedEvent,
    SweepStatus,
    TriggerSource,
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
from src.modules.cleaning.services.reconciliation_scheduler_service import (
    ReconciliationSchedulerService,
)
from src.modules.cleaning.services.reference_matcher_service import (
    ReferenceMatcherService,
)
from src.modules.core.config.settings import Settings
from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
)
from tests.integration.modules.cleaning.conftest import CleaningIntegrationHarness


class _DbCheckingCompletionNotifier:
    """Records OperationCleaningCompletedEvent and checks DB visibility at emit time."""

    def __init__(self, pool: asyncpg.Pool, raw_ids: list[UUID]) -> None:
        self._pool = pool
        self._raw_ids = raw_ids
        self.events: list[OperationCleaningCompletedEvent] = []
        self.committed_results_at_notify: list[int] = []

    async def notify_operation_completed(
        self,
        event: OperationCleaningCompletedEvent,
    ) -> None:
        async with self._pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = ANY($1::uuid[])",
                self._raw_ids,
            )
        self.committed_results_at_notify.append(int(count or 0))
        self.events.append(event)


def _build_orchestrator(
    repo: CleaningRepository,
    *,
    notifier: _DbCheckingCompletionNotifier | None = None,
) -> tuple[CleaningOrchestratorService, CircuitBreakerService]:
    settings = Settings(
        cleaning_heartbeat_interval_sec=60,
        cleaning_lease_seconds=120,
        cleaning_circuit_breaker_threshold=3,
        cleaning_circuit_breaker_recovery_sec=30,
    )
    breaker = CircuitBreakerService(
        failure_threshold=settings.cleaning_circuit_breaker_threshold,
        recovery_timeout_seconds=settings.cleaning_circuit_breaker_recovery_sec,
    )
    orchestrator = CleaningOrchestratorService(
        repo=repo,
        breaker=breaker,
        classifier=PayloadClassifierService(
            max_payload_bytes=settings.cleaning_max_payload_bytes,
            max_json_depth=settings.cleaning_max_json_depth,
        ),
        normalizer=ContentNormalizerService(),
        matcher=ReferenceMatcherService(),
        quality_gate=QualityGateService(),
        completion_notifier=notifier,
        settings=settings,
    )
    return orchestrator, breaker


@pytest.mark.asyncio
async def test_it09_operation_completion_event_emitted_only_after_third_record_commits(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-09: Batch of (COMPLETE, INCOMPLETE, FAILURE) emits completion event once after 3rd commit."""
    await cleaning_harness.set_system_setting("cleaning_worker_concurrency", 1)

    source_id = await cleaning_harness.create_source("it09")
    op_id = await cleaning_harness.create_operation(
        status="completed",
        source_ids=[source_id],
        total_details_extracted=3,
    )

    complete_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        source_url="https://portal.example.test/grants/it09-complete",
        final_application_url="https://apply.example.test/it09-complete",
        link_verification_status="valid",
        raw_payload={
            "schema_version": "1.0",
            "title": "Oxford Graduate Grant",
            "description": "Full tuition and living allowance for postgraduate study.",
            "provider_institution_name": "University of Oxford",
            "source_url": "https://portal.example.test/grants/it09-complete",
            "eligible_countries": ["Jordan"],
            "education_levels": ["Master"],
        },
    )
    incomplete_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        source_url="https://portal.example.test/grants/it09-incomplete",
        final_application_url=None,
        link_verification_status="unverified",
        raw_payload={
            "schema_version": "1.0",
            "title": "Incomplete Application Link Scholarship",
            "description": "Scholarship missing verified application link.",
            "provider_institution_name": "University of Oxford",
            "source_url": "https://portal.example.test/grants/it09-incomplete",
        },
    )
    failure_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        source_url="https://portal.example.test/grants/it09-failure",
        final_application_url=None,
        link_verification_status="invalid",
        raw_payload={
            "schema_version": "1.0",
            "description": "no",
            "source_url": "https://portal.example.test/grants/it09-failure",
        },
    )

    raw_ids = [complete_raw_id, incomplete_raw_id, failure_raw_id]
    notifier = _DbCheckingCompletionNotifier(cleaning_harness.pool, raw_ids)

    event_counts_during_commits: list[int] = []
    orig_finalize_opp = cleaning_repo.finalize_opportunity_atomic
    orig_finalize_fail = cleaning_repo.finalize_failure_atomic

    async def spy_finalize_opp(cmd: FinalizeOpportunityCommand):
        event_counts_during_commits.append(len(notifier.events))
        receipt = await orig_finalize_opp(cmd)
        event_counts_during_commits.append(len(notifier.events))
        return receipt

    async def spy_finalize_fail(cmd: FinalizeFailureCommand):
        event_counts_during_commits.append(len(notifier.events))
        receipt = await orig_finalize_fail(cmd)
        event_counts_during_commits.append(len(notifier.events))
        return receipt

    cleaning_repo.finalize_opportunity_atomic = spy_finalize_opp  # type: ignore[method-assign]
    cleaning_repo.finalize_failure_atomic = spy_finalize_fail  # type: ignore[method-assign]

    orchestrator, _ = _build_orchestrator(cleaning_repo, notifier=notifier)
    summary = await orchestrator.trigger_operation_cleaning(
        op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
    )

    assert summary is not None
    assert summary.operation_id == op_id
    assert summary.total_raw_records == 3
    assert summary.complete_count == 1
    assert summary.incomplete_count == 1
    assert summary.failure_count == 1

    # No completion event was emitted before or during any of the 3 commits
    assert len(event_counts_during_commits) == 6
    assert all(count == 0 for count in event_counts_during_commits)

    # Emitted once after all 3 commits became visible in PostgreSQL
    assert len(notifier.events) == 1
    assert notifier.committed_results_at_notify == [3]
    evt = notifier.events[0]
    assert evt.operation_id == op_id
    assert evt.total_raw_records == 3
    assert evt.complete_count == 1
    assert evt.incomplete_count == 1
    assert evt.failure_count == 1

    async with cleaning_harness.pool.acquire() as conn:
        outcomes = await conn.fetch(
            """
            SELECT raw_grant_detail_id, outcome::text AS outcome, completed_opportunity_id
            FROM cleaning_results
            WHERE raw_grant_detail_id = ANY($1::uuid[])
            """,
            raw_ids,
        )
        opp_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = ANY($1::uuid[])",
            raw_ids,
        )

    by_raw = {row["raw_grant_detail_id"]: row for row in outcomes}
    assert by_raw[complete_raw_id]["outcome"] == CleaningResultOutcome.COMPLETE.value
    assert by_raw[complete_raw_id]["completed_opportunity_id"] is not None
    assert (
        by_raw[incomplete_raw_id]["outcome"] == CleaningResultOutcome.INCOMPLETE.value
    )
    assert by_raw[incomplete_raw_id]["completed_opportunity_id"] is not None
    assert by_raw[failure_raw_id]["outcome"] == CleaningResultOutcome.FAILURE.value
    assert by_raw[failure_raw_id]["completed_opportunity_id"] is None
    assert opp_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("op_status", ["completed", "partial"])
async def test_it10_reconciliation_discovers_missed_operation_and_completes_cleaning(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
    op_status: str,
) -> None:
    """IT-10: Missed completed/partial operation past grace_period is picked up and cleaned."""
    source_id = await cleaning_harness.create_source(f"it10-{op_status}")
    op_id = await cleaning_harness.create_operation(
        status=op_status,
        completed_at=datetime.now(UTC) - timedelta(minutes=10),
        source_ids=[source_id],
        total_details_extracted=2,
    )

    raw_complete = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        source_url=f"https://portal.example.test/grants/it10-{op_status}-1",
        final_application_url=f"https://apply.example.test/it10-{op_status}-1",
        link_verification_status="valid",
        raw_payload={
            "schema_version": "1.0",
            "title": "Reconciled Full Scholarship",
            "description": "Scholarship recovered by periodic reconciliation sweep.",
            "provider_institution_name": "University of Oxford",
            "source_url": f"https://portal.example.test/grants/it10-{op_status}-1",
        },
    )
    raw_incomplete = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        source_url=f"https://portal.example.test/grants/it10-{op_status}-2",
        final_application_url=None,
        link_verification_status="unverified",
        raw_payload={
            "schema_version": "1.0",
            "title": None,
            "description": "Recovered record without title.",
            "provider_institution_name": "University of Oxford",
            "source_url": f"https://portal.example.test/grants/it10-{op_status}-2",
        },
    )
    raw_ids = [raw_complete, raw_incomplete]

    notifier = _DbCheckingCompletionNotifier(cleaning_harness.pool, raw_ids)
    orchestrator, breaker = _build_orchestrator(cleaning_repo, notifier=notifier)
    scheduler = ReconciliationSchedulerService(
        repo=cleaning_repo,
        breaker=breaker,
        orchestrator=orchestrator,
        grace_period_seconds=120,
        max_operations_per_sweep=100,
    )

    report = await scheduler.run_reconciliation_cycle()

    assert report.sweep_status == SweepStatus.COMPLETED
    assert op_id in report.dispatched_operation_ids
    assert op_id not in report.skipped_active_operation_ids

    async with cleaning_harness.pool.acquire() as conn:
        result_rows = await conn.fetch(
            """
            SELECT raw_grant_detail_id, outcome::text AS outcome
            FROM cleaning_results
            WHERE raw_grant_detail_id = ANY($1::uuid[])
            """,
            raw_ids,
        )
        opp_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = ANY($1::uuid[])",
            raw_ids,
        )
        state_statuses = await conn.fetch(
            """
            SELECT processing_status::text AS processing_status
            FROM opportunity_cleaning_states
            WHERE raw_grant_detail_id = ANY($1::uuid[])
            """,
            raw_ids,
        )

    outcomes = {r["raw_grant_detail_id"]: r["outcome"] for r in result_rows}
    assert outcomes == {
        raw_complete: CleaningResultOutcome.COMPLETE.value,
        raw_incomplete: CleaningResultOutcome.INCOMPLETE.value,
    }
    assert opp_count == 2
    assert [r["processing_status"] for r in state_statuses] == [
        "COMPLETED",
        "COMPLETED",
    ]
    op_events = [evt for evt in notifier.events if evt.operation_id == op_id]
    assert len(op_events) == 1
    assert op_events[0].complete_count == 1
    assert op_events[0].incomplete_count == 1

    # Subsequent sweep must no longer consider the completed operation
    second_report = await scheduler.run_reconciliation_cycle()
    assert op_id not in second_report.dispatched_operation_ids


@pytest.mark.asyncio
async def test_it14_concurrent_hook_and_reconciliation_scan_advisory_lock_prevents_duplicates(
    cleaning_harness: CleaningIntegrationHarness,
) -> None:
    """IT-14: Concurrent SCRAPE_COMPLETION_HOOK and RECONCILIATION_SCAN contend via advisory lock."""
    repo_hook = cleaning_harness.make_repo(worker_id="it14-hook")
    repo_reconcile = cleaning_harness.make_repo(worker_id="it14-reconcile")
    await asyncio.gather(repo_hook.connect(), repo_reconcile.connect())

    source_id = await cleaning_harness.create_source("it14")
    op_id = await cleaning_harness.create_operation(
        status="completed",
        completed_at=datetime.now(UTC) - timedelta(minutes=10),
        source_ids=[source_id],
        total_details_extracted=2,
    )
    raw_ids = [
        await cleaning_harness.create_raw_grant_detail(
            operation_id=op_id,
            source_id=source_id,
            source_url=f"https://portal.example.test/grants/it14-{idx}",
            final_application_url=f"https://apply.example.test/it14-{idx}",
            link_verification_status="valid",
            raw_payload={
                "schema_version": "1.0",
                "title": f"Concurrent Lock Test Scholarship {idx}",
                "description": "Testing advisory lock exclusion between triggers.",
                "provider_institution_name": "University of Oxford",
                "source_url": f"https://portal.example.test/grants/it14-{idx}",
            },
        )
        for idx in (1, 2)
    ]

    hook_holding_lock = asyncio.Event()
    allow_hook_to_proceed = asyncio.Event()
    orig_load_snapshot = repo_hook.load_reference_snapshot

    async def synchronized_load_snapshot():
        hook_holding_lock.set()
        await allow_hook_to_proceed.wait()
        return await orig_load_snapshot()

    repo_hook.load_reference_snapshot = synchronized_load_snapshot  # type: ignore[method-assign]

    orchestrator_hook, _ = _build_orchestrator(repo_hook)
    orchestrator_reconcile, _ = _build_orchestrator(repo_reconcile)

    hook_task = asyncio.create_task(
        orchestrator_hook.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )
    )
    await hook_holding_lock.wait()

    reconcile_summary = await orchestrator_reconcile.trigger_operation_cleaning(
        op_id, TriggerSource.RECONCILIATION_SCAN
    )
    assert reconcile_summary is None

    allow_hook_to_proceed.set()
    hook_summary = await hook_task

    assert hook_summary is not None
    assert hook_summary.trigger_source == TriggerSource.SCRAPE_COMPLETION_HOOK
    assert hook_summary.total_raw_records == 2
    assert hook_summary.complete_count == 2
    assert hook_summary.incomplete_count == 0
    assert hook_summary.failure_count == 0

    async with cleaning_harness.pool.acquire() as conn:
        cr_count = await conn.fetchval(
            "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = ANY($1::uuid[])",
            raw_ids,
        )
        opp_count = await conn.fetchval(
            "SELECT COUNT(*) FROM opportunities WHERE raw_grant_detail_id = ANY($1::uuid[])",
            raw_ids,
        )

    assert cr_count == 2
    assert opp_count == 2

    # Advisory lock must be released once the winning worker finishes
    assert await repo_reconcile.try_acquire_operation_lock(op_id) is True
    await repo_reconcile.release_operation_lock(op_id)


@pytest.mark.asyncio
async def test_t61_integration_log_hygiene_excludes_raw_payload_and_claim_token(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """T-6.1: Integration cleaning run never logs raw_payload text or claim_token UUIDs."""
    caplog.set_level(logging.DEBUG)
    sentinel_title = "INTEGRATION_SENTINEL_RAW_PAYLOAD_TEXT_999"
    source_id = await cleaning_harness.create_source("t61-int")
    op_id = await cleaning_harness.create_operation(
        source_ids=[source_id],
        total_details_extracted=1,
    )
    raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_id,
        source_id=source_id,
        source_url="https://portal.example.test/grants/t61-int",
        final_application_url="https://apply.example.test/t61-int",
        link_verification_status="valid",
        raw_payload={
            "schema_version": "1.0",
            "title": sentinel_title,
            "description": "Full graduate fellowship covering tuition.",
            "provider_institution_name": "University of Oxford",
            "source_url": "https://portal.example.test/grants/t61-int",
        },
    )

    orchestrator, _ = _build_orchestrator(cleaning_repo)
    summary = await orchestrator.trigger_operation_cleaning(
        op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
    )
    assert summary is not None
    assert summary.complete_count == 1

    async with cleaning_harness.pool.acquire() as conn:
        claim_token = await conn.fetchval(
            "SELECT claim_token FROM opportunity_cleaning_states WHERE raw_grant_detail_id = $1",
            raw_id,
        )

    assert "raw_payload" not in caplog.text
    assert sentinel_title not in caplog.text
    assert "claim_token" not in caplog.text
    if claim_token is not None:
        assert str(claim_token) not in caplog.text


@pytest.mark.asyncio
async def test_it10b_partial_stalled_operation_recovered_via_reconciliation_cycle(
    cleaning_harness: CleaningIntegrationHarness,
    cleaning_repo: CleaningRepository,
) -> None:
    """IT-10: Partial stalled operation (1 done, 1 expired PROCESSING lease) recovers via run_reconciliation_cycle."""
    from tests.integration.modules.cleaning.conftest import (
        build_finalize_opportunity_command,
    )

    source_id = await cleaning_harness.create_source("it10b-stalled")
    op_stalled = await cleaning_harness.create_operation(
        status="partial",
        completed_at=datetime.now(UTC) - timedelta(minutes=10),
        source_ids=[source_id],
        total_details_extracted=2,
    )
    done_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_stalled,
        source_id=source_id,
        source_url="https://portal.example.test/grants/it10b-done",
        final_application_url="https://apply.example.test/it10b-done",
        link_verification_status="valid",
        raw_payload={
            "schema_version": "1.0",
            "title": "Already Cleaned Grant",
            "description": "Full graduate fellowship covering tuition.",
            "provider_institution_name": "University of Oxford",
            "source_url": "https://portal.example.test/grants/it10b-done",
        },
    )
    stalled_raw_id = await cleaning_harness.create_raw_grant_detail(
        operation_id=op_stalled,
        source_id=source_id,
        source_url="https://portal.example.test/grants/it10b-stalled",
        final_application_url="https://apply.example.test/it10b-stalled",
        link_verification_status="valid",
        raw_payload={
            "schema_version": "1.0",
            "title": "Stalled Grant To Recover",
            "description": "Full graduate fellowship covering tuition.",
            "provider_institution_name": "University of Oxford",
            "source_url": "https://portal.example.test/grants/it10b-stalled",
        },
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
        lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )

    orchestrator, breaker = _build_orchestrator(cleaning_repo)
    scheduler = ReconciliationSchedulerService(
        repo=cleaning_repo,
        breaker=breaker,
        orchestrator=orchestrator,
        interval_seconds=60,
        grace_period_seconds=120,
        max_operations_per_sweep=25,
    )
    sweep_result = await scheduler.run_reconciliation_cycle()
    assert sweep_result.sweep_status == SweepStatus.COMPLETED
    assert op_stalled in sweep_result.dispatched_operation_ids

    async with cleaning_harness.pool.acquire() as conn:
        completed_states = await conn.fetchval(
            """
            SELECT COUNT(*) FROM opportunity_cleaning_states
            WHERE raw_grant_detail_id = ANY($1::uuid[]) AND processing_status = 'COMPLETED'
            """,
            [done_raw_id, stalled_raw_id],
        )
        cr_count = await conn.fetchval(
            "SELECT COUNT(*) FROM cleaning_results WHERE raw_grant_detail_id = ANY($1::uuid[])",
            [done_raw_id, stalled_raw_id],
        )
    assert completed_states == 2
    assert cr_count == 2
