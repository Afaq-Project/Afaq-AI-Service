"""Unit tests for Phase 5 CleaningOrchestratorService (UT-16 & orchestrator behaviors)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from src.modules.cleaning.exceptions import (
    ERR_CLEANING_REVIEWED_RECORD_PROTECTED,
    CleaningClaimLostError,
    CleaningDbDisconnectError,
    CleaningReviewedRecordError,
    CleaningTransientTxError,
)
from src.modules.cleaning.models import (
    CircuitState,
    ClaimedRawRecord,
    CleaningResultOutcome,
    ExistingResultSummary,
    FinalizationReceipt,
    FinalizeFailureCommand,
    FinalizeOpportunityCommand,
    OperationCleaningCompletedEvent,
    OperationCleaningProgress,
    RawRecordMetadata,
    ReferenceDataSnapshot,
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
from src.modules.cleaning.services.reference_matcher_service import (
    ReferenceMatcherService,
)
from src.modules.core.config.settings import Settings


def _make_claimed_record(
    *,
    operation_id: UUID,
    source_id: UUID | None = None,
    raw_payload: dict[str, Any] | None = None,
    retry_count: int = 0,
    fencing_version: int = 1,
) -> ClaimedRawRecord:
    raw_id = uuid4()
    resolved_source_id = source_id or uuid4()
    source_url = f"https://portal.example.test/grants/{raw_id}"
    payload = (
        raw_payload
        if raw_payload is not None
        else {
            "schema_version": "1.0",
            "title": f"Fellowship {str(raw_id)[:8]}",
            "description": "Full graduate fellowship covering tuition and stipend.",
            "provider_institution_name": "Oxford University",
            "source_url": source_url,
        }
    )
    return ClaimedRawRecord(
        metadata=RawRecordMetadata(
            raw_grant_detail_id=raw_id,
            operation_id=operation_id,
            source_id=resolved_source_id,
            source_url=source_url,
            final_application_url=f"https://apply.example.test/{raw_id}",
            link_verification_status="valid",
            title_language="en",
            body_language="en",
        ),
        raw_payload=payload,
        claim_token=uuid4(),
        fencing_version=fencing_version,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        retry_count=retry_count,
    )


class _FakeCleaningRepository:
    """In-memory fake repository implementing CleaningRepositoryProtocol."""

    def __init__(
        self,
        *,
        records: list[ClaimedRawRecord] | None = None,
        concurrency_limit: int = 2,
        lock_acquired: bool = True,
        readiness: bool = True,
    ) -> None:
        self.pending_records: list[ClaimedRawRecord] = list(records or [])
        self.concurrency_limit = concurrency_limit
        self.lock_acquired = lock_acquired
        self.readiness = readiness

        self.retry_counts: dict[UUID, int] = {
            rec.metadata.raw_grant_detail_id: rec.retry_count
            for rec in self.pending_records
        }
        self.existing_results: dict[UUID, ExistingResultSummary] = {}

        self.lock_acquire_calls: list[UUID] = []
        self.lock_release_calls: list[UUID] = []
        self.claim_calls: list[tuple[UUID, int, int]] = []
        self.renew_calls: list[UUID] = []
        self.find_existing_calls: list[UUID] = []
        self.finalize_opportunity_calls: list[FinalizeOpportunityCommand] = []
        self.finalize_failure_calls: list[FinalizeFailureCommand] = []

        self.progress_override: OperationCleaningProgress | None = None
        self.renew_lease_handler: Any = None
        self.finalize_opportunity_handler: Any = None
        self.finalize_failure_handler: Any = None

    async def check_readiness(self) -> bool:
        return self.readiness

    async def get_worker_concurrency_limit(self, setting_key: str) -> int:
        _ = setting_key
        return self.concurrency_limit

    async def try_acquire_reconciliation_sweep_lock(self) -> bool:
        return True

    async def release_reconciliation_sweep_lock(self) -> None:
        return None

    async def try_acquire_operation_lock(self, operation_id: UUID) -> bool:
        self.lock_acquire_calls.append(operation_id)
        return self.lock_acquired

    async def release_operation_lock(self, operation_id: UUID) -> None:
        self.lock_release_calls.append(operation_id)

    async def find_unprocessed_or_stalled_operations(
        self,
        grace_period_seconds: int,
        limit: int,
    ) -> list[UUID]:
        _ = (grace_period_seconds, limit)
        return []

    async def claim_next_records(
        self,
        operation_id: UUID,
        limit: int,
        lease_seconds: int,
    ) -> list[ClaimedRawRecord]:
        self.claim_calls.append((operation_id, limit, lease_seconds))
        batch = self.pending_records[:limit]
        self.pending_records = self.pending_records[limit:]
        for rec in batch:
            rec_id = rec.metadata.raw_grant_detail_id
            self.retry_counts[rec_id] = (
                self.retry_counts.get(rec_id, rec.retry_count) + 1
            )
        return batch

    async def renew_lease(
        self,
        raw_grant_detail_id: UUID,
        claim_token: UUID,
        fencing_version: int,
        lease_seconds: int,
    ) -> bool:
        self.renew_calls.append(raw_grant_detail_id)
        if self.renew_lease_handler is not None:
            return await self.renew_lease_handler(
                raw_grant_detail_id, claim_token, fencing_version, lease_seconds
            )
        return True

    async def load_reference_snapshot(self) -> ReferenceDataSnapshot:
        return ReferenceDataSnapshot()

    async def finalize_opportunity_atomic(
        self,
        cmd: FinalizeOpportunityCommand,
    ) -> FinalizationReceipt:
        self.finalize_opportunity_calls.append(cmd)
        if self.finalize_opportunity_handler is not None:
            return await self.finalize_opportunity_handler(cmd)
        outcome = CleaningResultOutcome(cmd.bundle.cleaning_status.value)
        opp_id = uuid4()
        self.existing_results[cmd.raw_grant_detail_id] = ExistingResultSummary(
            raw_grant_detail_id=cmd.raw_grant_detail_id,
            outcome=outcome,
            opportunity_id=opp_id,
            finalized_at=datetime.now(UTC),
        )
        return FinalizationReceipt(
            raw_grant_detail_id=cmd.raw_grant_detail_id,
            outcome=outcome,
            opportunity_id=opp_id,
            already_finalized=False,
        )

    async def finalize_failure_atomic(
        self,
        cmd: FinalizeFailureCommand,
    ) -> FinalizationReceipt:
        self.finalize_failure_calls.append(cmd)
        if self.finalize_failure_handler is not None:
            return await self.finalize_failure_handler(cmd)
        self.existing_results[cmd.raw_grant_detail_id] = ExistingResultSummary(
            raw_grant_detail_id=cmd.raw_grant_detail_id,
            outcome=CleaningResultOutcome.FAILURE,
            opportunity_id=None,
            finalized_at=datetime.now(UTC),
        )
        return FinalizationReceipt(
            raw_grant_detail_id=cmd.raw_grant_detail_id,
            outcome=CleaningResultOutcome.FAILURE,
            opportunity_id=None,
            already_finalized=False,
        )

    async def get_operation_progress(
        self,
        operation_id: UUID,
    ) -> OperationCleaningProgress:
        if self.progress_override is not None:
            return self.progress_override
        complete = sum(
            1
            for r in self.existing_results.values()
            if r.outcome == CleaningResultOutcome.COMPLETE
        )
        incomplete = sum(
            1
            for r in self.existing_results.values()
            if r.outcome == CleaningResultOutcome.INCOMPLETE
        )
        failure = sum(
            1
            for r in self.existing_results.values()
            if r.outcome == CleaningResultOutcome.FAILURE
        )
        total = len(self.retry_counts)
        pending = max(0, total - (complete + incomplete + failure))
        return OperationCleaningProgress(
            operation_id=operation_id,
            total_raw_records=total,
            complete_count=complete,
            incomplete_count=incomplete,
            failure_count=failure,
            pending_or_processing_count=pending,
        )

    async def find_existing_result(
        self,
        raw_grant_detail_id: UUID,
    ) -> ExistingResultSummary | None:
        self.find_existing_calls.append(raw_grant_detail_id)
        return self.existing_results.get(raw_grant_detail_id)


class _RecordingNotifier:
    def __init__(self) -> None:
        self.events: list[OperationCleaningCompletedEvent] = []

    async def notify_operation_completed(
        self,
        event: OperationCleaningCompletedEvent,
    ) -> None:
        self.events.append(event)


def _make_orchestrator(
    repo: _FakeCleaningRepository,
    *,
    breaker: CircuitBreakerService | None = None,
    notifier: _RecordingNotifier | None = None,
    heartbeat_interval_sec: int = 60,
) -> CleaningOrchestratorService:
    settings = Settings(
        cleaning_heartbeat_interval_sec=heartbeat_interval_sec,
        cleaning_lease_seconds=60,
        cleaning_circuit_breaker_threshold=1,
        cleaning_circuit_breaker_recovery_sec=30,
    )
    return CleaningOrchestratorService(
        repo=repo,
        breaker=breaker or CircuitBreakerService(failure_threshold=1),
        classifier=PayloadClassifierService(),
        normalizer=ContentNormalizerService(),
        matcher=ReferenceMatcherService(),
        quality_gate=QualityGateService(),
        completion_notifier=notifier,
        settings=settings,
    )


class TestCleaningOrchestratorService:
    """Deterministic in-memory tests for CleaningOrchestratorService."""

    async def test_ut16_db_disconnect_cancels_active_tasks_opens_breaker_and_preserves_retry_count(
        self,
    ) -> None:
        op_id = uuid4()
        failing_rec = _make_claimed_record(operation_id=op_id, retry_count=0)
        sibling_rec = _make_claimed_record(operation_id=op_id, retry_count=0)
        repo = _FakeCleaningRepository(
            records=[failing_rec, sibling_rec],
            concurrency_limit=2,
        )
        breaker = CircuitBreakerService(
            failure_threshold=1, recovery_timeout_seconds=30
        )
        orchestrator = _make_orchestrator(repo, breaker=breaker)

        sibling_started = asyncio.Event()
        sibling_cancelled = asyncio.Event()
        never_set = asyncio.Event()

        async def finalize_handler(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            if cmd.raw_grant_detail_id == sibling_rec.metadata.raw_grant_detail_id:
                sibling_started.set()
                try:
                    await never_set.wait()
                except asyncio.CancelledError:
                    sibling_cancelled.set()
                    raise
                raise AssertionError("sibling task should have been cancelled")

            await sibling_started.wait()
            raise CleaningDbDisconnectError("Connection dropped mid-batch")

        repo.finalize_opportunity_handler = finalize_handler

        with pytest.raises(CleaningDbDisconnectError):
            await orchestrator.trigger_operation_cleaning(
                op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
            )

        assert sibling_cancelled.is_set() is True
        assert breaker.state == CircuitState.OPEN
        assert breaker.is_open() is True
        assert repo.retry_counts[failing_rec.metadata.raw_grant_detail_id] == 1
        assert repo.retry_counts[sibling_rec.metadata.raw_grant_detail_id] == 1
        assert repo.lock_release_calls == [op_id]

    async def test_ut16_external_cancellation_propagates_without_swallowing(
        self,
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        orchestrator = _make_orchestrator(repo)

        entered_finalize = asyncio.Event()
        never_set = asyncio.Event()

        async def blocking_finalize(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            _ = cmd
            entered_finalize.set()
            await never_set.wait()
            raise AssertionError("unreachable")

        repo.finalize_opportunity_handler = blocking_finalize

        task = asyncio.create_task(
            orchestrator.trigger_operation_cleaning(
                op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
            )
        )
        await entered_finalize.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert repo.lock_release_calls == [op_id]

    async def test_operation_lock_not_acquired_returns_none_without_claims(
        self,
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], lock_acquired=False)
        notifier = _RecordingNotifier()
        orchestrator = _make_orchestrator(repo, notifier=notifier)

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.RECONCILIATION_SCAN
        )

        assert summary is None
        assert repo.lock_acquire_calls == [op_id]
        assert repo.claim_calls == []
        assert repo.lock_release_calls == []
        assert notifier.events == []

    async def test_transient_tx_error_retries_up_to_three_times_then_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        orchestrator = _make_orchestrator(repo)

        sleep_mock = AsyncMock()
        monkeypatch.setattr(
            "src.modules.cleaning.services.cleaning_orchestrator_service.asyncio.sleep",
            sleep_mock,
        )

        attempts = 0

        async def flaky_finalize(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise CleaningTransientTxError("deadlock detected")
            opp_id = uuid4()
            repo.existing_results[cmd.raw_grant_detail_id] = ExistingResultSummary(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=opp_id,
                finalized_at=datetime.now(UTC),
            )
            return FinalizationReceipt(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=opp_id,
                already_finalized=False,
            )

        repo.finalize_opportunity_handler = flaky_finalize

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        assert summary.complete_count == 1
        assert attempts == 3
        assert len(repo.finalize_opportunity_calls) == 3
        assert repo.find_existing_calls == [
            rec.metadata.raw_grant_detail_id,
            rec.metadata.raw_grant_detail_id,
        ]
        assert sleep_mock.await_count == 2

    async def test_transient_tx_error_exhausts_at_three_attempts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        orchestrator = _make_orchestrator(repo)

        sleep_mock = AsyncMock()
        monkeypatch.setattr(
            "src.modules.cleaning.services.cleaning_orchestrator_service.asyncio.sleep",
            sleep_mock,
        )

        async def always_transient(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            _ = cmd
            raise CleaningTransientTxError("serialization conflict")

        repo.finalize_opportunity_handler = always_transient

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        assert summary.complete_count == 0
        assert len(repo.finalize_opportunity_calls) == 3
        assert len(repo.find_existing_calls) == 2
        assert sleep_mock.await_count == 2

    async def test_lost_commit_idempotency_skips_duplicate_finalization(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        notifier = _RecordingNotifier()
        orchestrator = _make_orchestrator(repo, notifier=notifier)

        sleep_mock = AsyncMock()
        monkeypatch.setattr(
            "src.modules.cleaning.services.cleaning_orchestrator_service.asyncio.sleep",
            sleep_mock,
        )

        committed_opp_id = uuid4()

        async def lost_commit_ack(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            repo.existing_results[cmd.raw_grant_detail_id] = ExistingResultSummary(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=committed_opp_id,
                finalized_at=datetime.now(UTC),
            )
            raise CleaningTransientTxError("connection reset after COMMIT")

        repo.finalize_opportunity_handler = lost_commit_ack

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        assert summary.complete_count == 1
        assert len(repo.finalize_opportunity_calls) == 1
        assert repo.find_existing_calls == [rec.metadata.raw_grant_detail_id]
        assert len(notifier.events) == 1

    async def test_concurrency_semaphore_caps_in_flight_record_tasks(self) -> None:
        op_id = uuid4()
        records = [_make_claimed_record(operation_id=op_id) for _ in range(4)]
        repo = _FakeCleaningRepository(records=records, concurrency_limit=2)
        orchestrator = _make_orchestrator(repo)

        in_flight = 0
        max_in_flight = 0
        two_active = asyncio.Event()
        release_gate = asyncio.Event()

        async def gated_finalize(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight == 2:
                two_active.set()
            await release_gate.wait()
            in_flight -= 1
            opp_id = uuid4()
            repo.existing_results[cmd.raw_grant_detail_id] = ExistingResultSummary(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=opp_id,
                finalized_at=datetime.now(UTC),
            )
            return FinalizationReceipt(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=opp_id,
                already_finalized=False,
            )

        repo.finalize_opportunity_handler = gated_finalize

        run_task = asyncio.create_task(
            orchestrator.trigger_operation_cleaning(
                op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
            )
        )
        await two_active.wait()
        assert in_flight == 2
        release_gate.set()

        summary = await run_task
        assert summary is not None
        assert summary.complete_count == 4
        assert max_in_flight == 2
        assert len(repo.claim_calls) == 3  # 2 + 2 + 0 (terminal empty claim)

    @pytest.mark.parametrize(
        ("progress_kwargs", "expect_event"),
        [
            (
                {
                    "total_raw_records": 3,
                    "complete_count": 1,
                    "incomplete_count": 1,
                    "failure_count": 0,
                    "pending_or_processing_count": 1,
                },
                False,
            ),
            (
                {
                    "total_raw_records": 3,
                    "complete_count": 1,
                    "incomplete_count": 1,
                    "failure_count": 0,
                    "pending_or_processing_count": 0,
                },
                False,
            ),
            (
                {
                    "total_raw_records": 3,
                    "complete_count": 1,
                    "incomplete_count": 1,
                    "failure_count": 1,
                    "pending_or_processing_count": 0,
                },
                True,
            ),
        ],
    )
    async def test_completion_event_gating_on_terminal_counts(
        self,
        progress_kwargs: dict[str, int],
        expect_event: bool,
    ) -> None:
        op_id = uuid4()
        repo = _FakeCleaningRepository(records=[], concurrency_limit=1)
        repo.progress_override = OperationCleaningProgress(
            operation_id=op_id,
            **progress_kwargs,
        )
        notifier = _RecordingNotifier()
        orchestrator = _make_orchestrator(repo, notifier=notifier)

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        if expect_event:
            assert len(notifier.events) == 1
            evt = notifier.events[0]
            assert evt.operation_id == op_id
            assert evt.total_raw_records == 3
            assert evt.complete_count == 1
            assert evt.incomplete_count == 1
            assert evt.failure_count == 1
        else:
            assert notifier.events == []

    async def test_renew_lease_false_sets_lost_event_and_aborts_without_finalize(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        orchestrator = _make_orchestrator(repo, heartbeat_interval_sec=0)

        # 1) Direct lost_event guard before any finalize_* call
        lost_event = asyncio.Event()
        cancel_event = asyncio.Event()
        stop_heartbeat_event = asyncio.Event()

        async def reject_renew(*args: Any) -> bool:
            _ = args
            return False

        repo.renew_lease_handler = reject_renew

        await orchestrator._run_heartbeat_loop(
            record=rec,
            lost_event=lost_event,
            cancel_event=cancel_event,
            stop_heartbeat_event=stop_heartbeat_event,
        )
        assert lost_event.is_set() is True

        cmd = FinalizeFailureCommand(
            raw_grant_detail_id=rec.metadata.raw_grant_detail_id,
            operation_id=op_id,
            claim_token=rec.claim_token,
            fencing_version=rec.fencing_version,
            error_code="ERR_CLEANING_CORE_CONTENT_INVALID",
            error_message="invalid",
        )
        with pytest.raises(CleaningClaimLostError):
            await orchestrator._finalize_with_transient_retry(
                record=rec,
                cmd=cmd,
                lost_event=lost_event,
                cancel_event=cancel_event,
            )
        assert repo.finalize_opportunity_calls == []
        assert repo.finalize_failure_calls == []

        # 2) End-to-end via trigger_operation_cleaning: heartbeat loses lease during retry backoff
        renew_rejected = asyncio.Event()

        async def signal_reject_renew(*args: Any) -> bool:
            _ = args
            renew_rejected.set()
            return False

        repo.renew_lease_handler = signal_reject_renew

        real_sleep = asyncio.sleep

        async def deterministic_yield(_delay: float) -> None:
            await renew_rejected.wait()
            await real_sleep(0)

        monkeypatch.setattr(
            "src.modules.cleaning.services.cleaning_orchestrator_service.asyncio.sleep",
            deterministic_yield,
        )

        finalize_attempts = 0

        async def transient_then_must_not_run(
            opp_cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            nonlocal finalize_attempts
            _ = opp_cmd
            finalize_attempts += 1
            raise CleaningTransientTxError("transient conflict")

        repo.finalize_opportunity_handler = transient_then_must_not_run

        await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert len(repo.renew_calls) >= 1
        assert finalize_attempts == 1

    async def test_t61_runtime_log_hygiene_excludes_raw_payload_and_claim_token(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caplog.set_level(logging.DEBUG)
        sentinel_payload = "SENSITIVE_RAW_PAYLOAD_SENTINEL_XYZ"
        claim_token_ok = uuid4()
        claim_token_lost = uuid4()
        claim_token_err = uuid4()
        op_id = uuid4()

        def _payload_with_sentinel() -> dict[str, Any]:
            return {
                "schema_version": "1.0",
                "title": sentinel_payload,
                "description": "Full graduate fellowship covering tuition and stipend.",
                "provider_institution_name": "Oxford University",
                "source_url": "https://portal.example.test/grants/sentinel",
            }

        rec_ok = _make_claimed_record(
            operation_id=op_id, raw_payload=_payload_with_sentinel()
        )
        rec_ok.claim_token = claim_token_ok
        rec_lost = _make_claimed_record(
            operation_id=op_id, raw_payload=_payload_with_sentinel()
        )
        rec_lost.claim_token = claim_token_lost
        rec_err = _make_claimed_record(
            operation_id=op_id, raw_payload=_payload_with_sentinel()
        )
        rec_err.claim_token = claim_token_err

        repo = _FakeCleaningRepository(
            records=[rec_ok, rec_lost, rec_err],
            concurrency_limit=1,
        )
        orchestrator = _make_orchestrator(repo)

        async def finalize_handler(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            if cmd.raw_grant_detail_id == rec_lost.metadata.raw_grant_detail_id:
                raise CleaningClaimLostError("stale claim")
            if cmd.raw_grant_detail_id == rec_err.metadata.raw_grant_detail_id:
                raise RuntimeError("unexpected processing boom")
            opp_id = uuid4()
            repo.existing_results[cmd.raw_grant_detail_id] = ExistingResultSummary(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=opp_id,
                finalized_at=datetime.now(UTC),
            )
            return FinalizationReceipt(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=opp_id,
                already_finalized=False,
            )

        repo.finalize_opportunity_handler = finalize_handler

        await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        text = caplog.text
        assert "raw_payload" not in text
        assert sentinel_payload not in text
        assert "claim_token" not in text
        assert str(claim_token_ok) not in text
        assert str(claim_token_lost) not in text
        assert str(claim_token_err) not in text

    async def test_reviewed_record_error_terminalizes_via_finalize_failure_atomic(
        self,
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        notifier = _RecordingNotifier()
        orchestrator = _make_orchestrator(repo, notifier=notifier)

        async def raise_reviewed_error(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            _ = cmd
            raise CleaningReviewedRecordError("Opportunity was manually reviewed")

        repo.finalize_opportunity_handler = raise_reviewed_error

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        assert summary.failure_count == 1
        assert len(repo.finalize_failure_calls) == 1
        assert (
            repo.finalize_failure_calls[0].error_code
            == ERR_CLEANING_REVIEWED_RECORD_PROTECTED
        )
        assert len(notifier.events) == 1

    async def test_unexpected_exception_terminalizes_via_finalize_failure_atomic(
        self,
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        notifier = _RecordingNotifier()
        orchestrator = _make_orchestrator(repo, notifier=notifier)

        async def raise_unexpected(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            _ = cmd
            raise ValueError("unexpected pipeline failure")

        repo.finalize_opportunity_handler = raise_unexpected

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        assert summary.failure_count == 1
        assert len(repo.finalize_failure_calls) == 1
        assert repo.finalize_failure_calls[0].error_code == "ERR_CLEANING_PIPELINE"
        assert "ValueError" in repo.finalize_failure_calls[0].error_message
        assert len(notifier.events) == 1

    async def test_db_disconnect_in_renew_lease_cancels_and_opens_breaker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)
        breaker = CircuitBreakerService(
            failure_threshold=1, recovery_timeout_seconds=30
        )
        orchestrator = _make_orchestrator(repo, breaker=breaker)

        async def immediate_wait(*args: Any, **kwargs: Any) -> bool:
            _ = (args, kwargs)
            await asyncio.sleep(0)
            return False

        monkeypatch.setattr(orchestrator, "_wait_heartbeat_interval", immediate_wait)

        renew_failed = asyncio.Event()

        async def disconnect_on_renew(*args: Any) -> bool:
            _ = args
            renew_failed.set()
            raise CleaningDbDisconnectError("DB lost during renew_lease")

        repo.renew_lease_handler = disconnect_on_renew

        real_sleep = asyncio.sleep

        async def finalize_after_renew_disconnect(
            cmd: FinalizeOpportunityCommand,
        ) -> FinalizationReceipt:
            await renew_failed.wait()
            await real_sleep(0)
            opp_id = uuid4()
            return FinalizationReceipt(
                raw_grant_detail_id=cmd.raw_grant_detail_id,
                outcome=CleaningResultOutcome.COMPLETE,
                opportunity_id=opp_id,
                already_finalized=False,
            )

        repo.finalize_opportunity_handler = finalize_after_renew_disconnect

        with pytest.raises(CleaningDbDisconnectError):
            await orchestrator.trigger_operation_cleaning(
                op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
            )

        assert breaker.state == CircuitState.OPEN
        assert repo.lock_release_calls == [op_id]

    async def test_notify_operation_completed_exception_does_not_fail_cleaning(
        self,
    ) -> None:
        op_id = uuid4()
        rec = _make_claimed_record(operation_id=op_id)
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)

        class _FailingNotifier:
            async def notify_operation_completed(
                self, event: OperationCleaningCompletedEvent
            ) -> None:
                _ = event
                raise RuntimeError("notifier webhook failed")

        orchestrator = _make_orchestrator(repo, notifier=_FailingNotifier())

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        assert summary.complete_count == 1
        assert repo.lock_release_calls == [op_id]

    async def test_v1_1_end_to_end_pipeline_populates_structured_fields_and_version(
        self,
    ) -> None:
        import json
        from decimal import Decimal

        op_id = uuid4()
        ielts_id = uuid4()
        toefl_id = uuid4()
        lang_en_id = uuid4()
        prof_adv_id = uuid4()

        payload_json = json.dumps(
            {
                "schema_version": "1.1",
                "title": "Afaq V1.1 Fellowship",
                "description": "Full graduate fellowship with structured criteria.",
                "provider_institution_name": "Oxford University",
                "source_url": "https://portal.example.test/grants/v1-1",
                "eligibility_text": "<p>Display only eligibility summary.</p>",
                "min_gpa_raw": "٣٫٥/٤ يفضل",
                "age_requirement_raw": "between 18 and 30",
                "gender_requirement_raw": "women only",
                "country_scope_raw": "citizens only",
                "requires_completed_degree_raw": "yes",
                "experience_requirement_raw": "سنتين",
                "required_languages_raw": ["English (Advanced)"],
                "required_tests_raw": ["IELTS 6.5 or TOEFL iBT 90"],
                "funding_type_raw": "fully funded",
                "benefits_raw": ["tuition", "stipend", "does not cover housing"],
            }
        )
        rec = _make_claimed_record(operation_id=op_id, raw_payload=payload_json)  # type: ignore[arg-type]
        repo = _FakeCleaningRepository(records=[rec], concurrency_limit=1)

        async def load_v1_1_snapshot() -> ReferenceDataSnapshot:
            return ReferenceDataSnapshot(
                languages_master=[
                    {
                        "id": lang_en_id,
                        "iso_code": "en",
                        "name_en": "English",
                        "name_ar": "الإنجليزية",
                    }
                ],
                proficiency_levels=[
                    {"id": prof_adv_id, "name_en": "Advanced", "name_ar": "متقدم"}
                ],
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
                ],
            )

        repo.load_reference_snapshot = load_v1_1_snapshot  # type: ignore[method-assign]
        orchestrator = _make_orchestrator(repo)

        summary = await orchestrator.trigger_operation_cleaning(
            op_id, TriggerSource.SCRAPE_COMPLETION_HOOK
        )

        assert summary is not None
        assert summary.complete_count == 1
        assert len(repo.finalize_opportunity_calls) == 1
        cmd = repo.finalize_opportunity_calls[0]
        assert cmd.input_contract_version == "1.1"
        draft = cmd.bundle.matched_draft
        assert draft.eligibility_text == "Display only eligibility summary."
        assert draft.min_gpa_raw == Decimal("3.50")
        assert draft.min_gpa_scale == "OUT_OF_4"
        assert draft.min_gpa_normalized == Decimal("87.50")
        assert draft.gpa_is_strict is False
        assert draft.min_age == 18
        assert draft.max_age == 30
        assert draft.allowed_gender == "FEMALE"
        assert draft.country_scope_type == "NATIONALITY_ONLY"
        assert draft.requires_completed_degree is True
        assert draft.min_experience_months == 24
        assert draft.funding_type == "FULL"
        assert draft.benefits == ["STIPEND", "TUITION"]
        assert draft.required_languages == [
            {
                "language_id": str(lang_en_id),
                "min_proficiency_level_id": str(prof_adv_id),
                "is_mandatory": True,
            }
        ]
        assert draft.required_tests is not None
        assert {item["test_id"] for item in draft.required_tests} == {
            str(ielts_id),
            str(toefl_id),
        }
        assert {item["alternative_group"] for item in draft.required_tests} == {1}
