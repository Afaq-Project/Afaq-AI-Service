"""Phase 5 cleaning pipeline orchestrator with lease heartbeats and DB resilience."""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC, datetime
from uuid import UUID

from src.modules.cleaning.exceptions import (
    ERR_CLEANING_CORE_CONTENT_INVALID,
    ERR_CLEANING_OPERATION_ALREADY_ACTIVE,
    ERR_CLEANING_STALE_CLAIM_TOKEN,
    CleaningClaimLostError,
    CleaningDbDisconnectError,
    CleaningReviewedRecordError,
    CleaningTransientTxError,
)
from src.modules.cleaning.models import (
    ClaimedRawRecord,
    CleaningRepositoryProtocol,
    CleaningTriggerProtocol,
    FinalizationReceipt,
    FinalizeFailureCommand,
    FinalizeOpportunityCommand,
    InputClassification,
    OperationCleaningCompletedEvent,
    OperationCleaningProgress,
    OperationCleaningSummary,
    OperationCompletionNotifierProtocol,
    Phase2Assessment,
    ReferenceDataSnapshot,
    TriggerSource,
)
from src.modules.cleaning.services.circuit_breaker_service import CircuitBreakerService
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
from src.modules.core.config.settings import Settings, get_settings

logger = logging.getLogger(__name__)

_MAX_FINALIZE_ATTEMPTS = 3
_BASE_RETRY_DELAY_SEC = 0.2


class CleaningOrchestratorService(CleaningTriggerProtocol):
    """Coordinates Phase 1-5 execution for a single scrape operation."""

    def __init__(
        self,
        repo: CleaningRepositoryProtocol,
        breaker: CircuitBreakerService,
        classifier: PayloadClassifierService,
        normalizer: ContentNormalizerService,
        matcher: ReferenceMatcherService,
        quality_gate: QualityGateService,
        completion_notifier: OperationCompletionNotifierProtocol | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._repo = repo
        self._breaker = breaker
        self._classifier = classifier
        self._normalizer = normalizer
        self._matcher = matcher
        self._quality_gate = quality_gate
        self._completion_notifier = completion_notifier
        self._settings = settings or get_settings()

    async def trigger_operation_cleaning(
        self,
        operation_id: UUID,
        trigger_source: TriggerSource,
    ) -> OperationCleaningSummary | None:
        """Run the cleaning pipeline for operation_id under an operation advisory lock."""
        await self._breaker.ensure_ready(self._repo.check_readiness)

        acquired = await self._repo.try_acquire_operation_lock(operation_id)
        if not acquired:
            logger.info(
                "Skipping cleaning: %s operation_id=%s trigger_source=%s",
                ERR_CLEANING_OPERATION_ALREADY_ACTIVE,
                operation_id,
                trigger_source.value,
            )
            return None

        cancel_event = asyncio.Event()
        try:
            concurrency = await self._get_concurrency_limit(cancel_event)
            semaphore = asyncio.Semaphore(concurrency)
            snapshot = await self._load_snapshot(cancel_event)

            await self._process_operation_batches(
                operation_id=operation_id,
                concurrency=concurrency,
                semaphore=semaphore,
                snapshot=snapshot,
                cancel_event=cancel_event,
            )

            progress = await self._get_progress(operation_id, cancel_event)
            await self._maybe_notify_completion(progress)

            return OperationCleaningSummary(
                operation_id=operation_id,
                trigger_source=trigger_source,
                total_raw_records=progress.total_raw_records,
                complete_count=progress.complete_count,
                incomplete_count=progress.incomplete_count,
                failure_count=progress.failure_count,
                skipped_active=False,
            )
        finally:
            await self._safe_release_operation_lock(operation_id)

    async def _get_concurrency_limit(self, cancel_event: asyncio.Event) -> int:
        try:
            return await self._repo.get_worker_concurrency_limit(
                self._settings.cleaning_worker_concurrency_setting_key
            )
        except CleaningDbDisconnectError as err:
            cancel_event.set()
            self._breaker.record_failure(err)
            raise

    async def _load_snapshot(
        self, cancel_event: asyncio.Event
    ) -> ReferenceDataSnapshot:
        try:
            return await self._repo.load_reference_snapshot()
        except CleaningDbDisconnectError as err:
            cancel_event.set()
            self._breaker.record_failure(err)
            raise

    async def _get_progress(
        self,
        operation_id: UUID,
        cancel_event: asyncio.Event,
    ) -> OperationCleaningProgress:
        try:
            return await self._repo.get_operation_progress(operation_id)
        except CleaningDbDisconnectError as err:
            cancel_event.set()
            self._breaker.record_failure(err)
            raise

    async def _safe_release_operation_lock(self, operation_id: UUID) -> None:
        try:
            await self._repo.release_operation_lock(operation_id)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.warning(
                "Failed to release operation lock operation_id=%s: %s",
                operation_id,
                err,
            )

    async def _process_operation_batches(
        self,
        operation_id: UUID,
        concurrency: int,
        semaphore: asyncio.Semaphore,
        snapshot: ReferenceDataSnapshot,
        cancel_event: asyncio.Event,
    ) -> None:
        while not cancel_event.is_set():
            await self._breaker.ensure_ready(self._repo.check_readiness)
            try:
                records = await self._repo.claim_next_records(
                    operation_id=operation_id,
                    limit=concurrency,
                    lease_seconds=self._settings.cleaning_lease_seconds,
                )
            except CleaningDbDisconnectError as err:
                cancel_event.set()
                self._breaker.record_failure(err)
                raise

            if not records:
                break

            await self._process_batch(
                records=records,
                semaphore=semaphore,
                snapshot=snapshot,
                cancel_event=cancel_event,
            )

    async def _process_batch(
        self,
        records: list[ClaimedRawRecord],
        semaphore: asyncio.Semaphore,
        snapshot: ReferenceDataSnapshot,
        cancel_event: asyncio.Event,
    ) -> None:
        tasks: set[asyncio.Task[None]] = {
            asyncio.create_task(
                self._process_with_semaphore(
                    record=record,
                    semaphore=semaphore,
                    snapshot=snapshot,
                    cancel_event=cancel_event,
                )
            )
            for record in records
        }

        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(
                    pending,
                    return_when=asyncio.FIRST_EXCEPTION,
                )
                self._raise_if_fatal_task_error(done, pending)
        except BaseException:
            await self._cancel_pending_tasks(tasks)
            raise

    def _raise_if_fatal_task_error(
        self,
        done: set[asyncio.Task[None]],
        pending: set[asyncio.Task[None]],
    ) -> None:
        for task in done:
            if task.cancelled():
                raise asyncio.CancelledError("Cleaning record task was cancelled")
            exc = task.exception()
            if exc is not None:
                for p in pending:
                    p.cancel()
                raise exc

    async def _cancel_pending_tasks(self, tasks: set[asyncio.Task[None]]) -> None:
        to_cancel = [t for t in tasks if not t.done()]
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)

    async def _process_with_semaphore(
        self,
        record: ClaimedRawRecord,
        semaphore: asyncio.Semaphore,
        snapshot: ReferenceDataSnapshot,
        cancel_event: asyncio.Event,
    ) -> None:
        async with semaphore:
            if cancel_event.is_set():
                return
            try:
                await self._process_claimed_record(
                    record=record,
                    snapshot=snapshot,
                    cancel_event=cancel_event,
                )
            except (asyncio.CancelledError, CleaningDbDisconnectError):
                raise
            except (CleaningClaimLostError, CleaningReviewedRecordError) as err:
                logger.warning(
                    "Skipping record finalization raw_grant_detail_id=%s "
                    "operation_id=%s error_code=%s fencing_version=%s",
                    record.metadata.raw_grant_detail_id,
                    record.metadata.operation_id,
                    err.error_code,
                    record.fencing_version,
                )
            except Exception as err:
                logger.exception(
                    "Unexpected error processing raw_grant_detail_id=%s "
                    "operation_id=%s fencing_version=%s: %s",
                    record.metadata.raw_grant_detail_id,
                    record.metadata.operation_id,
                    record.fencing_version,
                    err,
                )

    async def _process_claimed_record(
        self,
        record: ClaimedRawRecord,
        snapshot: ReferenceDataSnapshot,
        cancel_event: asyncio.Event,
    ) -> None:
        lost_event = asyncio.Event()
        stop_heartbeat_event = asyncio.Event()
        heartbeat_task = asyncio.create_task(
            self._run_heartbeat_loop(
                record=record,
                lost_event=lost_event,
                cancel_event=cancel_event,
                stop_heartbeat_event=stop_heartbeat_event,
            )
        )

        try:
            self._ensure_active(record, lost_event, cancel_event)
            if cancel_event.is_set():
                return

            assessment = self._classifier.classify_and_map(
                record.raw_payload,
                record.metadata,
            )
            self._ensure_active(record, lost_event, cancel_event)
            if cancel_event.is_set():
                return

            cmd = self._build_finalization_command(
                record=record,
                assessment=assessment,
                snapshot=snapshot,
                lost_event=lost_event,
                cancel_event=cancel_event,
            )
            if cmd is None:
                return

            try:
                await self._finalize_with_transient_retry(
                    record=record,
                    cmd=cmd,
                    lost_event=lost_event,
                    cancel_event=cancel_event,
                )
            except CleaningReviewedRecordError as err:
                logger.warning(
                    "Preserving human-reviewed opportunity raw_grant_detail_id=%s "
                    "operation_id=%s error_code=%s fencing_version=%s",
                    record.metadata.raw_grant_detail_id,
                    record.metadata.operation_id,
                    err.error_code,
                    record.fencing_version,
                )
                reviewed_failure_cmd = FinalizeFailureCommand(
                    raw_grant_detail_id=record.metadata.raw_grant_detail_id,
                    operation_id=record.metadata.operation_id,
                    claim_token=record.claim_token,
                    fencing_version=record.fencing_version,
                    error_code=err.error_code,
                    error_message=str(err),
                    diagnostics=assessment.diagnostics,
                    input_classification=assessment.classification,
                    input_contract_version=cmd.input_contract_version,
                    failure_stage="PHASE_5",
                    missing_fields=assessment.missing_fields,
                    classification_diagnostics=assessment.diagnostics,
                    assessed_at=cmd.assessed_at,
                )
                await self._finalize_with_transient_retry(
                    record=record,
                    cmd=reviewed_failure_cmd,
                    lost_event=lost_event,
                    cancel_event=cancel_event,
                )
        except asyncio.CancelledError:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
            raise
        except (
            CleaningClaimLostError,
            CleaningDbDisconnectError,
            CleaningTransientTxError,
        ):
            raise
        except Exception as err:
            if cancel_event.is_set() or lost_event.is_set():
                raise
            logger.exception(
                "Unexpected error processing raw_grant_detail_id=%s "
                "operation_id=%s fencing_version=%s; finalizing as failure",
                record.metadata.raw_grant_detail_id,
                record.metadata.operation_id,
                record.fencing_version,
            )
            unexpected_failure_cmd = FinalizeFailureCommand(
                raw_grant_detail_id=record.metadata.raw_grant_detail_id,
                operation_id=record.metadata.operation_id,
                claim_token=record.claim_token,
                fencing_version=record.fencing_version,
                error_code="ERR_CLEANING_PIPELINE",
                error_message=f"Unexpected processing error: {type(err).__name__}",
                input_classification=InputClassification.INVALID,
                failure_stage="PHASE_5",
                assessed_at=datetime.now(UTC),
            )
            await self._finalize_with_transient_retry(
                record=record,
                cmd=unexpected_failure_cmd,
                lost_event=lost_event,
                cancel_event=cancel_event,
            )
        finally:
            await self._stop_heartbeat_task(heartbeat_task, stop_heartbeat_event)

    def _build_finalization_command(
        self,
        record: ClaimedRawRecord,
        assessment: Phase2Assessment,
        snapshot: ReferenceDataSnapshot,
        lost_event: asyncio.Event,
        cancel_event: asyncio.Event,
    ) -> FinalizeOpportunityCommand | FinalizeFailureCommand | None:
        assessed_at = datetime.now(UTC)
        contract_version = (
            record.raw_payload.get("schema_version")
            if isinstance(record.raw_payload, dict)
            and isinstance(record.raw_payload.get("schema_version"), str)
            else (
                assessment.parsed_payload.get("schema_version")
                if isinstance(assessment.parsed_payload, dict)
                and isinstance(assessment.parsed_payload.get("schema_version"), str)
                else None
            )
        )

        if assessment.classification == InputClassification.INVALID:
            return FinalizeFailureCommand(
                raw_grant_detail_id=record.metadata.raw_grant_detail_id,
                operation_id=record.metadata.operation_id,
                claim_token=record.claim_token,
                fencing_version=record.fencing_version,
                error_code=(assessment.error_code or ERR_CLEANING_CORE_CONTENT_INVALID),
                error_message="Raw opportunity payload failed Phase 2 validation",
                diagnostics=assessment.diagnostics,
                input_classification=InputClassification.INVALID,
                input_contract_version=contract_version,
                failure_stage="PHASE_2",
                missing_fields=assessment.missing_fields,
                classification_diagnostics=assessment.diagnostics,
                assessed_at=assessed_at,
            )

        draft = self._normalizer.normalize(assessment)
        matched = self._matcher.match_all(draft, snapshot)
        bundle = self._quality_gate.evaluate(matched, assessment)
        self._ensure_active(record, lost_event, cancel_event)
        if cancel_event.is_set():
            return None
        return FinalizeOpportunityCommand(
            raw_grant_detail_id=record.metadata.raw_grant_detail_id,
            operation_id=record.metadata.operation_id,
            source_id=record.metadata.source_id,
            claim_token=record.claim_token,
            fencing_version=record.fencing_version,
            bundle=bundle,
            metadata=record.metadata,
            input_contract_version=contract_version,
            input_classification=assessment.classification,
            missing_fields=assessment.missing_fields,
            classification_diagnostics=assessment.diagnostics,
            assessed_at=assessed_at,
        )

    def _ensure_active(
        self,
        record: ClaimedRawRecord,
        lost_event: asyncio.Event,
        cancel_event: asyncio.Event,
    ) -> None:
        if lost_event.is_set() and not cancel_event.is_set():
            raise CleaningClaimLostError(
                f"Lease lost for raw_grant_detail_id={record.metadata.raw_grant_detail_id}"
            )

    async def _stop_heartbeat_task(
        self,
        heartbeat_task: asyncio.Task[None],
        stop_heartbeat_event: asyncio.Event,
    ) -> None:
        stop_heartbeat_event.set()
        if not heartbeat_task.done():
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                return
            except CleaningDbDisconnectError:
                raise
            return

        if not heartbeat_task.cancelled():
            exc = heartbeat_task.exception()
            if isinstance(exc, CleaningDbDisconnectError):
                raise exc

    async def _run_heartbeat_loop(
        self,
        record: ClaimedRawRecord,
        lost_event: asyncio.Event,
        cancel_event: asyncio.Event,
        stop_heartbeat_event: asyncio.Event,
    ) -> None:
        interval = self._settings.cleaning_heartbeat_interval_sec
        while (
            not cancel_event.is_set()
            and not lost_event.is_set()
            and not stop_heartbeat_event.is_set()
        ):
            stopped = await self._wait_heartbeat_interval(
                interval=interval,
                cancel_event=cancel_event,
                stop_heartbeat_event=stop_heartbeat_event,
            )
            if stopped or lost_event.is_set():
                break

            try:
                renewed = await self._repo.renew_lease(
                    raw_grant_detail_id=record.metadata.raw_grant_detail_id,
                    claim_token=record.claim_token,
                    fencing_version=record.fencing_version,
                    lease_seconds=self._settings.cleaning_lease_seconds,
                )
            except CleaningDbDisconnectError as err:
                cancel_event.set()
                self._breaker.record_failure(err)
                raise

            if not renewed:
                lost_event.set()
                logger.warning(
                    "Lease renewal rejected error_code=%s raw_grant_detail_id=%s "
                    "operation_id=%s fencing_version=%s",
                    ERR_CLEANING_STALE_CLAIM_TOKEN,
                    record.metadata.raw_grant_detail_id,
                    record.metadata.operation_id,
                    record.fencing_version,
                )
                break

    async def _wait_heartbeat_interval(
        self,
        interval: float,
        cancel_event: asyncio.Event,
        stop_heartbeat_event: asyncio.Event,
    ) -> bool:
        stop_wait = asyncio.create_task(stop_heartbeat_event.wait())
        cancel_wait = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_wait, cancel_wait},
                timeout=interval,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return bool(done)
        except asyncio.CancelledError:
            stop_wait.cancel()
            cancel_wait.cancel()
            await asyncio.gather(stop_wait, cancel_wait, return_exceptions=True)
            raise

    async def _finalize_single_attempt(
        self,
        record: ClaimedRawRecord,
        cmd: FinalizeOpportunityCommand | FinalizeFailureCommand,
        attempt: int,
    ) -> FinalizationReceipt:
        if attempt > 1:
            existing = await self._repo.find_existing_result(
                record.metadata.raw_grant_detail_id
            )
            if existing is not None:
                return FinalizationReceipt(
                    raw_grant_detail_id=existing.raw_grant_detail_id,
                    outcome=existing.outcome,
                    opportunity_id=existing.opportunity_id,
                    already_finalized=True,
                )

        if isinstance(cmd, FinalizeOpportunityCommand):
            return await self._repo.finalize_opportunity_atomic(cmd)
        return await self._repo.finalize_failure_atomic(cmd)

    async def _finalize_with_transient_retry(
        self,
        record: ClaimedRawRecord,
        cmd: FinalizeOpportunityCommand | FinalizeFailureCommand,
        lost_event: asyncio.Event,
        cancel_event: asyncio.Event,
    ) -> FinalizationReceipt | None:
        for attempt in range(1, _MAX_FINALIZE_ATTEMPTS + 1):
            self._ensure_active(record, lost_event, cancel_event)
            if cancel_event.is_set():
                return None

            try:
                return await self._finalize_single_attempt(record, cmd, attempt)
            except CleaningTransientTxError:
                if attempt >= _MAX_FINALIZE_ATTEMPTS:
                    raise
                backoff = _BASE_RETRY_DELAY_SEC * (2 ** (attempt - 1))
                delay = backoff + random.uniform(0.0, backoff)
                await asyncio.sleep(delay)
            except CleaningDbDisconnectError as err:
                cancel_event.set()
                self._breaker.record_failure(err)
                raise

        return None

    async def _maybe_notify_completion(
        self,
        progress: OperationCleaningProgress,
    ) -> None:
        if self._completion_notifier is None:
            return
        if progress.pending_or_processing_count != 0:
            return
        terminal_sum = (
            progress.complete_count + progress.incomplete_count + progress.failure_count
        )
        if progress.total_raw_records != terminal_sum:
            return

        event = OperationCleaningCompletedEvent(
            operation_id=progress.operation_id,
            total_raw_records=progress.total_raw_records,
            complete_count=progress.complete_count,
            incomplete_count=progress.incomplete_count,
            failure_count=progress.failure_count,
            completed_at=datetime.now(UTC),
        )
        try:
            await self._completion_notifier.notify_operation_completed(event)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.warning(
                "Post-commit completion notification failed operation_id=%s: %s",
                progress.operation_id,
                err,
            )
