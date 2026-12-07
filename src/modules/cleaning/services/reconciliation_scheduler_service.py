"""Periodic 30-minute reconciliation scheduler for missed or stalled cleaning batches."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from uuid import UUID

from src.modules.cleaning.exceptions import (
    ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
    ERR_CLEANING_RECONCILE_SWEEP_LOCKED,
    CleaningCircuitOpenError,
)
from src.modules.cleaning.models import (
    CleaningRepositoryProtocol,
    CleaningTriggerProtocol,
    ReconciliationSweepReport,
    SweepStatus,
    TriggerSource,
)
from src.modules.cleaning.services.circuit_breaker_service import CircuitBreakerService

logger = logging.getLogger(__name__)


class ReconciliationSchedulerService:
    """Background scheduler sweeping unprocessed or stalled scrape operations."""

    def __init__(
        self,
        repo: CleaningRepositoryProtocol,
        breaker: CircuitBreakerService,
        orchestrator: CleaningTriggerProtocol,
        interval_seconds: int = 1800,
        grace_period_seconds: int = 120,
        max_operations_per_sweep: int = 20,
    ) -> None:
        self._repo = repo
        self._breaker = breaker
        self._orchestrator = orchestrator
        self._interval_seconds = interval_seconds
        self._grace_period_seconds = grace_period_seconds
        self._max_operations_per_sweep = max_operations_per_sweep
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the periodic background reconciliation loop if not already running."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Signal the background loop to stop and await its clean termination."""
        self._stop_event.set()
        task = self._task
        if task is None:
            return
        try:
            await task
        finally:
            self._task = None

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._interval_seconds,
                )
                break
            except TimeoutError:
                pass

            try:
                await self.run_reconciliation_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.exception(
                    "Unhandled error during reconciliation sweep cycle: %s",
                    err,
                )

    async def run_reconciliation_cycle(self) -> ReconciliationSweepReport:
        """Execute a single reconciliation sweep under DB readiness and sweep lock."""
        try:
            await self._breaker.ensure_ready(self._repo.check_readiness)
        except CleaningCircuitOpenError:
            logger.info(
                "Skipping reconciliation sweep: %s",
                ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
            )
            return ReconciliationSweepReport(
                sweep_status=SweepStatus.SKIPPED_DB_UNAVAILABLE,
                scanned_at=datetime.now(UTC),
            )

        acquired = await self._repo.try_acquire_reconciliation_sweep_lock()
        if not acquired:
            logger.info(
                "Skipping reconciliation sweep: %s",
                ERR_CLEANING_RECONCILE_SWEEP_LOCKED,
            )
            return ReconciliationSweepReport(
                sweep_status=SweepStatus.SKIPPED_SWEEP_LOCKED,
                scanned_at=datetime.now(UTC),
            )

        try:
            candidate_op_ids = await self._repo.find_unprocessed_or_stalled_operations(
                grace_period_seconds=self._grace_period_seconds,
                limit=self._max_operations_per_sweep,
            )
            dispatched: list[UUID] = []
            skipped_active: list[UUID] = []

            for op_id in candidate_op_ids:
                if self._stop_event.is_set():
                    break
                result = await self._orchestrator.trigger_operation_cleaning(
                    op_id,
                    TriggerSource.RECONCILIATION_SCAN,
                )
                if result is None:
                    skipped_active.append(op_id)
                else:
                    dispatched.append(op_id)

            return ReconciliationSweepReport(
                sweep_status=SweepStatus.COMPLETED,
                scanned_at=datetime.now(UTC),
                dispatched_operation_ids=dispatched,
                skipped_active_operation_ids=skipped_active,
            )
        finally:
            await self._safe_release_sweep_lock()

    async def _safe_release_sweep_lock(self) -> None:
        try:
            await self._repo.release_reconciliation_sweep_lock()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.warning("Failed to release reconciliation sweep lock: %s", err)
