"""Pydantic v2 domain models, enums, and protocols for the data cleaning pipeline."""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CleaningProcessingStatus(StrEnum):
    """Processing lifecycle states for raw grant detail cleaning."""

    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class InputClassification(StrEnum):
    """Phase 2 input payload classification outcomes."""

    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    INVALID = "INVALID"


class OpportunityCleaningStatus(StrEnum):
    """Final cleaning completeness status stored on Opportunity."""

    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"


class CleaningResultOutcome(StrEnum):
    """Terminal outcome recorded in cleaning_results."""

    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    FAILURE = "FAILURE"


class OpportunityPublicationStatus(StrEnum):
    """Publication lifecycle status for cleaned Opportunity records."""

    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"


class TriggerSource(StrEnum):
    """Origin of an internal cleaning invocation."""

    SCRAPE_COMPLETION_HOOK = "SCRAPE_COMPLETION_HOOK"
    RECONCILIATION_SCAN = "RECONCILIATION_SCAN"


class CircuitState(StrEnum):
    """Circuit breaker states for database readiness protection."""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class SweepStatus(StrEnum):
    """Outcome of a periodic reconciliation sweep cycle."""

    COMPLETED = "COMPLETED"
    SKIPPED_DB_UNAVAILABLE = "SKIPPED_DB_UNAVAILABLE"
    SKIPPED_SWEEP_LOCKED = "SKIPPED_SWEEP_LOCKED"


class FieldDiagnostic(BaseModel):
    """Structured per-field diagnostic emitted during validation, normalization, or matching."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    field_name: str
    status: str
    message: str
    error_code: str | None = None


class RawRecordMetadata(BaseModel):
    """Metadata extracted from RawGrantDetail alongside the raw payload."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    raw_grant_detail_id: UUID
    operation_id: UUID
    source_id: UUID
    source_url: str
    final_application_url: str | None = None
    link_verification_status: str | None = None
    title_language: str | None = None
    body_language: str | None = None
    opportunity_group_id: UUID | None = None


class ClaimedRawRecord(BaseModel):
    """Leased raw record returned by atomic SKIP LOCKED claim."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    metadata: RawRecordMetadata
    raw_payload: dict[str, Any] | str | None = None
    claim_token: UUID
    fencing_version: int
    lease_expires_at: datetime
    retry_count: int = 0


class ApplicationUrlDecision(BaseModel):
    """Resolution decision for an opportunity application URL."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    application_url: str | None = None
    is_valid: bool
    reason: str | None = None


class Phase2Assessment(BaseModel):
    """Output of Phase 2 payload validation and input classification."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    classification: InputClassification
    missing_fields: list[str] = Field(default_factory=list)
    error_code: str | None = None
    diagnostics: list[FieldDiagnostic] = Field(default_factory=list)
    metadata: RawRecordMetadata
    parsed_payload: dict[str, Any] | None = None
    application_url_decision: ApplicationUrlDecision | None = None


class TextNormalizationResult(BaseModel):
    """Result of deterministic plain-text normalization."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    normalized_text: str | None = None
    was_modified: bool = False
    diagnostics: list[str] = Field(default_factory=list)


class DateNormalizationResult(BaseModel):
    """Result of deterministic ISO date parsing and normalization."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    normalized_date: datetime | None = None
    status: str = "missing"
    raw_value: str | None = None


class FundingNormalizationResult(BaseModel):
    """Result of deterministic funding amount and currency normalization."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    amount: Decimal | None = None
    currency_code: str | None = None
    description: str | None = None
    status: str = "missing"


class ParsedTestRequirement(BaseModel):
    """Intermediate standardized test requirement parsed from raw text."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    raw_test_name: str
    min_score: Decimal
    alternative_group: int = 0
    is_mandatory: bool = True


class ParsedLanguageRequirement(BaseModel):
    """Intermediate language requirement parsed from raw text."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    raw_language: str
    raw_proficiency_level: str | None = None
    is_mandatory: bool = True


class NormalizedOpportunityDraft(BaseModel):
    """Normalized opportunity fields produced by Phase 3a content normalization."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    title: str | None = None
    description: str | None = None
    eligibility_text: str | None = None
    application_url: str | None = None
    source_url: str
    funding_amount: Decimal | None = None
    funding_currency_code: str | None = None
    funding_description: str | None = None
    deadline: datetime | None = None
    is_remote: bool | None = None
    provider_institution_name: str | None = None
    opportunity_type: str | None = None
    eligible_countries: list[str] = Field(default_factory=list)
    study_locations: list[str] = Field(default_factory=list)
    education_levels: list[str] = Field(default_factory=list)
    majors: list[str] = Field(default_factory=list)
    special_statuses: list[str] = Field(default_factory=list)
    language_code: str | None = None
    min_gpa_raw: Decimal | None = None
    min_gpa_scale: str | None = None
    min_gpa_normalized: Decimal | None = None
    gpa_is_strict: bool = True
    min_age: int | None = None
    max_age: int | None = None
    allowed_gender: str | None = None
    country_scope_type: str = "EITHER"
    requires_completed_degree: bool | None = None
    min_experience_months: int | None = None
    parsed_languages: list[ParsedLanguageRequirement] = Field(default_factory=list)
    parsed_tests: list[ParsedTestRequirement] = Field(default_factory=list)
    funding_type: str | None = None
    benefits: list[str] = Field(default_factory=list)
    diagnostics: list[FieldDiagnostic] = Field(default_factory=list)


class EntityMatchResult(BaseModel):
    """Outcome of matching a single raw value against reference data."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    entity_type: str
    raw_value: str
    matched_id: UUID | None = None
    matched_name: str | None = None
    confidence: float = 0.0
    status: str = "unmatched"


class MatchedOpportunityDraft(BaseModel):
    """Normalized opportunity enriched with resolved reference UUIDs from Phase 3b."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    title: str | None = None
    description: str | None = None
    eligibility_text: str | None = None
    application_url: str | None = None
    source_url: str
    funding_amount: Decimal | None = None
    funding_currency_code: str | None = None
    funding_description: str | None = None
    deadline: datetime | None = None
    is_remote: bool | None = None
    provider_institution_name: str | None = None
    opportunity_type: str | None = None
    eligible_countries: list[str] = Field(default_factory=list)
    study_locations: list[str] = Field(default_factory=list)
    education_levels: list[str] = Field(default_factory=list)
    majors: list[str] = Field(default_factory=list)
    special_statuses: list[str] = Field(default_factory=list)
    language_code: str | None = None

    language_id: UUID | None = None
    provider_institution_id: UUID | None = None
    opportunity_type_id: UUID | None = None
    eligible_country_ids: list[UUID] = Field(default_factory=list)
    study_location_ids: list[UUID] = Field(default_factory=list)
    education_level_ids: list[UUID] = Field(default_factory=list)
    major_ids: list[UUID] = Field(default_factory=list)
    special_status_ids: list[UUID] = Field(default_factory=list)

    min_gpa_raw: Decimal | None = None
    min_gpa_scale: str | None = None
    min_gpa_normalized: Decimal | None = None
    gpa_is_strict: bool = True
    min_age: int | None = None
    max_age: int | None = None
    allowed_gender: str | None = None
    country_scope_type: str = "EITHER"
    requires_completed_degree: bool | None = None
    min_experience_months: int | None = None
    required_languages: list[dict[str, Any]] | None = None
    required_tests: list[dict[str, Any]] | None = None
    funding_type: str | None = None
    benefits: list[str] = Field(default_factory=list)

    match_results: list[EntityMatchResult] = Field(default_factory=list)
    diagnostics: list[FieldDiagnostic] = Field(default_factory=list)


class ValidatedOpportunityBundle(BaseModel):
    """Final quality-gated opportunity bundle ready for atomic persistence."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    cleaning_status: OpportunityCleaningStatus
    content_hash: str | None = None
    matched_draft: MatchedOpportunityDraft
    diagnostics: list[FieldDiagnostic] = Field(default_factory=list)
    degraded_from_complete: bool = False


class ReferenceDataSnapshot(BaseModel):
    """In-memory snapshot of reference lookup tables loaded once per cleaning cycle."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    countries: list[dict[str, Any]] = Field(default_factory=list)
    cities: list[dict[str, Any]] = Field(default_factory=list)
    institutions: list[dict[str, Any]] = Field(default_factory=list)
    majors: list[dict[str, Any]] = Field(default_factory=list)
    major_categories: list[dict[str, Any]] = Field(default_factory=list)
    education_levels: list[dict[str, Any]] = Field(default_factory=list)
    opportunity_types: list[dict[str, Any]] = Field(default_factory=list)
    special_statuses: list[dict[str, Any]] = Field(default_factory=list)
    languages_master: list[dict[str, Any]] = Field(default_factory=list)
    standardized_tests: list[dict[str, Any]] = Field(default_factory=list)
    proficiency_levels: list[dict[str, Any]] = Field(default_factory=list)


class FinalizeOpportunityCommand(BaseModel):
    """Command to atomically persist a cleaned opportunity and terminal result."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    raw_grant_detail_id: UUID
    operation_id: UUID
    source_id: UUID
    claim_token: UUID
    fencing_version: int
    bundle: ValidatedOpportunityBundle
    metadata: RawRecordMetadata
    input_contract_version: str | None = "1.0"
    input_classification: InputClassification | None = None
    missing_fields: list[str] = Field(default_factory=list)
    classification_diagnostics: list[FieldDiagnostic] = Field(default_factory=list)
    assessed_at: datetime | None = None


class FinalizeFailureCommand(BaseModel):
    """Command to atomically record a terminal failure in cleaning_results."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    raw_grant_detail_id: UUID
    operation_id: UUID
    claim_token: UUID
    fencing_version: int
    error_code: str
    error_message: str
    diagnostics: list[FieldDiagnostic] = Field(default_factory=list)
    input_classification: InputClassification = InputClassification.INVALID
    input_contract_version: str | None = None
    failure_stage: str | None = None
    missing_fields: list[str] = Field(default_factory=list)
    classification_diagnostics: list[FieldDiagnostic] = Field(default_factory=list)
    assessed_at: datetime | None = None


class FinalizationReceipt(BaseModel):
    """Receipt returned after atomic finalization of a raw record."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    raw_grant_detail_id: UUID
    outcome: CleaningResultOutcome
    opportunity_id: UUID | None = None
    already_finalized: bool = False


class ExistingResultSummary(BaseModel):
    """Summary of an already-committed terminal cleaning result."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    raw_grant_detail_id: UUID
    outcome: CleaningResultOutcome
    opportunity_id: UUID | None = None
    finalized_at: datetime | None = None


class OperationCleaningProgress(BaseModel):
    """Aggregated cleaning progress counters for a scrape operation."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    operation_id: UUID
    total_raw_records: int
    complete_count: int
    incomplete_count: int
    failure_count: int
    pending_or_processing_count: int


class OperationCleaningSummary(BaseModel):
    """Summary returned by CleaningTriggerProtocol upon operation cleaning run."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    operation_id: UUID
    trigger_source: TriggerSource
    total_raw_records: int
    complete_count: int
    incomplete_count: int
    failure_count: int
    skipped_active: bool = False


class OperationCleaningCompletedEvent(BaseModel):
    """Post-commit event emitted when all raw records in an operation reach terminal state."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    operation_id: UUID
    total_raw_records: int
    complete_count: int
    incomplete_count: int
    failure_count: int
    completed_at: datetime


class ReconciliationSweepReport(BaseModel):
    """Report produced by a periodic 30-minute reconciliation sweep cycle."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    sweep_status: SweepStatus
    scanned_at: datetime
    dispatched_operation_ids: list[UUID] = Field(default_factory=list)
    skipped_active_operation_ids: list[UUID] = Field(default_factory=list)


@runtime_checkable
class EntityMatcherStrategy(Protocol):
    """Strategy interface for conservative single-entity reference matching."""

    entity_type: str

    def match(
        self, raw_value: str, snapshot: ReferenceDataSnapshot
    ) -> EntityMatchResult: ...


@runtime_checkable
class CleaningTriggerProtocol(Protocol):
    """In-process protocol for triggering cleaning of a scrape operation."""

    async def trigger_operation_cleaning(
        self,
        operation_id: UUID,
        trigger_source: TriggerSource,
    ) -> OperationCleaningSummary | None: ...


@runtime_checkable
class OperationCompletionNotifierProtocol(Protocol):
    """Post-commit notifier protocol for completed cleaning operations."""

    async def notify_operation_completed(
        self,
        event: OperationCleaningCompletedEvent,
    ) -> None: ...


@runtime_checkable
class CleaningRepositoryProtocol(Protocol):
    """Repository protocol isolating PostgreSQL/Prisma persistence from cleaning logic."""

    async def check_readiness(self) -> bool: ...

    async def get_worker_concurrency_limit(self, setting_key: str) -> int: ...

    async def try_acquire_reconciliation_sweep_lock(self) -> bool: ...

    async def release_reconciliation_sweep_lock(self) -> None: ...

    async def try_acquire_operation_lock(self, operation_id: UUID) -> bool: ...

    async def release_operation_lock(self, operation_id: UUID) -> None: ...

    async def find_unprocessed_or_stalled_operations(
        self,
        grace_period_seconds: int,
        limit: int,
    ) -> list[UUID]: ...

    async def claim_next_records(
        self,
        operation_id: UUID,
        limit: int,
        lease_seconds: int,
    ) -> list[ClaimedRawRecord]: ...

    async def renew_lease(
        self,
        raw_grant_detail_id: UUID,
        claim_token: UUID,
        fencing_version: int,
        lease_seconds: int,
    ) -> bool: ...

    async def load_reference_snapshot(self) -> ReferenceDataSnapshot: ...

    async def finalize_opportunity_atomic(
        self,
        cmd: FinalizeOpportunityCommand,
    ) -> FinalizationReceipt: ...

    async def finalize_failure_atomic(
        self,
        cmd: FinalizeFailureCommand,
    ) -> FinalizationReceipt: ...

    async def get_operation_progress(
        self,
        operation_id: UUID,
    ) -> OperationCleaningProgress: ...

    async def find_existing_result(
        self,
        raw_grant_detail_id: UUID,
    ) -> ExistingResultSummary | None: ...
