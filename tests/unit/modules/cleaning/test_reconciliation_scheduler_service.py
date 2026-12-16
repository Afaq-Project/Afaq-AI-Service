"""Unit tests for Phase 5 ReconciliationSchedulerService (UT-17..UT-19 & lifecycle)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from src.modules.cleaning.models import (
    CircuitState,
    OperationCleaningSummary,
    SweepStatus,
    TriggerSource,
)
from src.modules.cleaning.services.circuit_breaker_service import CircuitBreakerService
from src.modules.cleaning.services.reconciliation_scheduler_service import (
    ReconciliationSchedulerService,
)


class _FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class _FakeReconcileRepo:
    def __init__(
        self,
        *,
        readiness: bool = True,
        sweep_lock_acquired: bool = True,
        candidate_ops: list[UUID] | None = None,
    ) -> None:
        self.readiness = readiness
        self.sweep_lock_acquired = sweep_lock_acquired
        self.candidate_ops = list(candidate_ops or [])

        self.readiness_calls = 0
        self.acquire_sweep_calls = 0
        self.release_sweep_calls = 0
        self.find_calls: list[tuple[int, int]] = []

    async def check_readiness(self) -> bool:
        self.readiness_calls += 1
        return self.readiness

    async def try_acquire_reconciliation_sweep_lock(self) -> bool:
        self.acquire_sweep_calls += 1
        return self.sweep_lock_acquired

    async def release_reconciliation_sweep_lock(self) -> None:
        self.release_sweep_calls += 1

    async def find_unprocessed_or_stalled_operations(
        self,
        grace_period_seconds: int,
        limit: int,
    ) -> list[UUID]:
        self.find_calls.append((grace_period_seconds, limit))
        return list(self.candidate_ops)


class _FakeOrchestrator:
    def __init__(
        self,
        results: dict[UUID, OperationCleaningSummary | None] | None = None,
    ) -> None:
        self.results = dict(results or {})
        self.calls: list[tuple[UUID, TriggerSource]] = []
        self.handler: Any = None

    async def trigger_operation_cleaning(
        self,
        operation_id: UUID,
        trigger_source: TriggerSource,
    ) -> OperationCleaningSummary | None:
        self.calls.append((operation_id, trigger_source))
        if self.handler is not None:
            return await self.handler(operation_id, trigger_source)
        return self.results.get(operation_id)


def _summary(op_id: UUID) -> OperationCleaningSummary:
    return OperationCleaningSummary(
        operation_id=op_id,
        trigger_source=TriggerSource.RECONCILIATION_SCAN,
        total_raw_records=2,
        complete_count=2,
        incomplete_count=0,
        failure_count=0,
        skipped_active=False,
    )


class TestReconciliationSchedulerService:
    """Deterministic in-memory tests for ReconciliationSchedulerService."""

    async def test_ut17_open_circuit_breaker_skips_sweep_without_querying_ops(
        self,
    ) -> None:
        repo = _FakeReconcileRepo(candidate_ops=[uuid4()])
        breaker = CircuitBreakerService(
            failure_threshold=1,
            recovery_timeout_seconds=60,
            clock=_FakeClock(),
        )
        breaker.record_failure(ConnectionError("db offline"))
        assert breaker.state == CircuitState.OPEN

        orchestrator = _FakeOrchestrator()
        scheduler = ReconciliationSchedulerService(
            repo=repo,  # type: ignore[arg-type]
            breaker=breaker,
            orchestrator=orchestrator,
        )

        report = await scheduler.run_reconciliation_cycle()

        assert report.sweep_status == SweepStatus.SKIPPED_DB_UNAVAILABLE
        assert report.dispatched_operation_ids == []
        assert report.skipped_active_operation_ids == []
        assert repo.readiness_calls == 0
        assert repo.acquire_sweep_calls == 0
        assert repo.find_calls == []
        assert orchestrator.calls == []

    async def test_ut18_sweep_lock_held_elsewhere_returns_skipped_sweep_locked(
        self,
    ) -> None:
        repo = _FakeReconcileRepo(sweep_lock_acquired=False, candidate_ops=[uuid4()])
        breaker = CircuitBreakerService(clock=_FakeClock())
        orchestrator = _FakeOrchestrator()
        scheduler = ReconciliationSchedulerService(
            repo=repo,  # type: ignore[arg-type]
            breaker=breaker,
            orchestrator=orchestrator,
        )

        report = await scheduler.run_reconciliation_cycle()

        assert report.sweep_status == SweepStatus.SKIPPED_SWEEP_LOCKED
        assert report.dispatched_operation_ids == []
        assert report.skipped_active_operation_ids == []
        assert repo.acquire_sweep_calls == 1
        assert repo.find_calls == []
        assert repo.release_sweep_calls == 0
        assert orchestrator.calls == []

    async def test_ut19_dispatches_available_ops_tracks_skipped_active_and_releases_lock(
        self,
    ) -> None:
        op_active = uuid4()
        op_ready = uuid4()
        repo = _FakeReconcileRepo(
            sweep_lock_acquired=True,
            candidate_ops=[op_active, op_ready],
        )
        breaker = CircuitBreakerService(clock=_FakeClock())
        orchestrator = _FakeOrchestrator(
            results={
                op_active: None,
                op_ready: _summary(op_ready),
            }
        )
        scheduler = ReconciliationSchedulerService(
            repo=repo,  # type: ignore[arg-type]
            breaker=breaker,
            orchestrator=orchestrator,
            grace_period_seconds=120,
            max_operations_per_sweep=20,
        )

        report = await scheduler.run_reconciliation_cycle()

        assert report.sweep_status == SweepStatus.COMPLETED
        assert report.skipped_active_operation_ids == [op_active]
        assert report.dispatched_operation_ids == [op_ready]
        assert repo.find_calls == [(120, 20)]
        assert orchestrator.calls == [
            (op_active, TriggerSource.RECONCILIATION_SCAN),
            (op_ready, TriggerSource.RECONCILIATION_SCAN),
        ]
        assert repo.release_sweep_calls == 1

    async def test_sweep_lock_released_in_finally_when_dispatch_raises(self) -> None:
        op_id = uuid4()
        repo = _FakeReconcileRepo(sweep_lock_acquired=True, candidate_ops=[op_id])
        breaker = CircuitBreakerService(clock=_FakeClock())
        orchestrator = _FakeOrchestrator()

        async def explode(*args: Any) -> OperationCleaningSummary | None:
            _ = args
            raise RuntimeError("dispatch failure")

        orchestrator.handler = explode
        scheduler = ReconciliationSchedulerService(
            repo=repo,  # type: ignore[arg-type]
            breaker=breaker,
            orchestrator=orchestrator,
        )

        with pytest.raises(RuntimeError, match="dispatch failure"):
            await scheduler.run_reconciliation_cycle()

        assert repo.release_sweep_calls == 1

    async def test_start_and_stop_lifecycle_cleanly_terminates_without_leaking_tasks(
        self,
    ) -> None:
        op_id = uuid4()
        repo = _FakeReconcileRepo(sweep_lock_acquired=True, candidate_ops=[op_id])
        breaker = CircuitBreakerService(clock=_FakeClock())
        orchestrator = _FakeOrchestrator(results={op_id: _summary(op_id)})

        cycle_done = asyncio.Event()

        async def signal_cycle(
            operation_id: UUID, trigger_source: TriggerSource
        ) -> OperationCleaningSummary:
            _ = trigger_source
            cycle_done.set()
            return _summary(operation_id)

        orchestrator.handler = signal_cycle
        scheduler = ReconciliationSchedulerService(
            repo=repo,  # type: ignore[arg-type]
            breaker=breaker,
            orchestrator=orchestrator,
            interval_seconds=0,
        )

        baseline_tasks = set(asyncio.all_tasks())
        scheduler.start()
        first_task = scheduler._task
        assert first_task is not None
        assert not first_task.done()

        # Calling start() while already running must be idempotent
        scheduler.start()
        assert scheduler._task is first_task

        await cycle_done.wait()
        await scheduler.stop()

        assert scheduler._task is None
        assert first_task.done()
        assert set(asyncio.all_tasks()) <= baseline_tasks

    async def test_stop_propagates_cancelled_error_from_background_loop(self) -> None:
        op_id = uuid4()
        repo = _FakeReconcileRepo(sweep_lock_acquired=True, candidate_ops=[op_id])
        breaker = CircuitBreakerService(clock=_FakeClock())
        orchestrator = _FakeOrchestrator()

        entered_cycle = asyncio.Event()

        async def cancel_inside_cycle(
            operation_id: UUID, trigger_source: TriggerSource
        ) -> OperationCleaningSummary | None:
            _ = (operation_id, trigger_source)
            entered_cycle.set()
            raise asyncio.CancelledError("cycle cancelled")

        orchestrator.handler = cancel_inside_cycle
        scheduler = ReconciliationSchedulerService(
            repo=repo,  # type: ignore[arg-type]
            breaker=breaker,
            orchestrator=orchestrator,
            interval_seconds=0,
        )

        scheduler.start()
        await entered_cycle.wait()

        with pytest.raises(asyncio.CancelledError):
            await scheduler.stop()

        assert scheduler._task is None
        assert repo.release_sweep_calls == 1
