"""Standardized domain error codes and exceptions for the data cleaning pipeline."""

from typing import Any

# Standardized domain error code constants (LLD §5.3)
ERR_CLEANING_PAYLOAD_INVALID_JSON = "ERR_CLEANING_PAYLOAD_INVALID_JSON"
ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED = "ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED"
ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED = "ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED"
ERR_CLEANING_CONTRACT_VERSION_MISSING = "ERR_CLEANING_CONTRACT_VERSION_MISSING"
ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED = "ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED"
ERR_CLEANING_UNKNOWN_FIELDS = "ERR_CLEANING_UNKNOWN_FIELDS"
ERR_CLEANING_TYPE_MISMATCH = "ERR_CLEANING_TYPE_MISMATCH"
ERR_CLEANING_MISSING_SOURCE_URL = "ERR_CLEANING_MISSING_SOURCE_URL"
ERR_CLEANING_CORE_CONTENT_INVALID = "ERR_CLEANING_CORE_CONTENT_INVALID"
ERR_CLEANING_ALIAS_CONFLICT = "ERR_CLEANING_ALIAS_CONFLICT"
ERR_CLEANING_CRITICAL_FIELD_DEGRADED = "ERR_CLEANING_CRITICAL_FIELD_DEGRADED"
ERR_CLEANING_OPERATION_ALREADY_ACTIVE = "ERR_CLEANING_OPERATION_ALREADY_ACTIVE"
ERR_CLEANING_RECONCILE_SWEEP_LOCKED = "ERR_CLEANING_RECONCILE_SWEEP_LOCKED"
ERR_CLEANING_STALE_CLAIM_TOKEN = "ERR_CLEANING_STALE_CLAIM_TOKEN"
ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN = "ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN"
ERR_CLEANING_TRANSIENT_TX_FAILURE = "ERR_CLEANING_TRANSIENT_TX_FAILURE"
ERR_CLEANING_REVIEWED_RECORD_PROTECTED = "ERR_CLEANING_REVIEWED_RECORD_PROTECTED"
ERR_CLEANING_MAX_RETRIES_EXCEEDED = "ERR_CLEANING_MAX_RETRIES_EXCEEDED"

_SENSITIVE_DETAIL_KEYS = frozenset({"raw_payload", "claim_token"})


def _sanitize_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """Return a shallow copy of details without sensitive payload or token keys."""
    if not details:
        return {}
    return {k: v for k, v in details.items() if k not in _SENSITIVE_DETAIL_KEYS}


class CleaningError(Exception):
    """Base exception for all data cleaning pipeline errors."""

    def __init__(
        self,
        message: str = "Data cleaning pipeline error",
        error_code: str = "ERR_CLEANING_PIPELINE",
        phase: str = "CLEANING",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.phase = phase
        self.details: dict[str, Any] = _sanitize_details(details)

    def __str__(self) -> str:
        return self.message

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}("
            f"error_code={self.error_code!r}, "
            f"phase={self.phase!r}, "
            f"message={self.message!r})"
        )


class CleaningContentError(CleaningError):
    """Non-retryable content or contract validation error (Phase 2)."""

    def __init__(
        self,
        message: str = "Raw opportunity content failed validation",
        error_code: str = ERR_CLEANING_CORE_CONTENT_INVALID,
        phase: str = "PHASE_2",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class PayloadValidationError(CleaningContentError):
    """Raised when raw payload JSON structure, size, depth, or fields are invalid."""

    def __init__(
        self,
        message: str = "Raw payload failed structural or schema validation",
        error_code: str = ERR_CLEANING_PAYLOAD_INVALID_JSON,
        phase: str = "PHASE_2",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class ContractVersionError(CleaningContentError):
    """Raised when payload schema_version is missing or unsupported."""

    def __init__(
        self,
        message: str = "Payload contract version is missing or unsupported",
        error_code: str = ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED,
        phase: str = "PHASE_2",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class CleaningClaimLostError(CleaningError):
    """Raised when worker lease or fencing token ownership is lost."""

    def __init__(
        self,
        message: str = "Cleaning lease ownership lost due to stale claim token",
        error_code: str = ERR_CLEANING_STALE_CLAIM_TOKEN,
        phase: str = "PHASE_5",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class CleaningReviewedRecordError(CleaningError):
    """Raised when attempting to overwrite a human-reviewed opportunity record."""

    def __init__(
        self,
        message: str = "Human-reviewed opportunity record cannot be overwritten",
        error_code: str = ERR_CLEANING_REVIEWED_RECORD_PROTECTED,
        phase: str = "PHASE_5",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class CleaningInfrastructureError(CleaningError):
    """Base exception for database and infrastructure errors in cleaning."""

    def __init__(
        self,
        message: str = "Cleaning infrastructure error occurred",
        error_code: str = ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
        phase: str = "INFRASTRUCTURE",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class CleaningCircuitOpenError(CleaningInfrastructureError):
    """Raised when database readiness fails or circuit breaker is open."""

    def __init__(
        self,
        message: str = "Database unavailable; cleaning circuit breaker is open",
        error_code: str = ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
        phase: str = "PHASE_1",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class CleaningDbDisconnectError(CleaningInfrastructureError):
    """Raised when database connection drops during active cleaning processing."""

    def __init__(
        self,
        message: str = "Database connection lost during cleaning processing",
        error_code: str = ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
        phase: str = "HEARTBEAT",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )


class CleaningTransientTxError(CleaningInfrastructureError):
    """Raised on transient PostgreSQL transaction conflicts (deadlock/serialization)."""

    def __init__(
        self,
        message: str = "Transient database transaction failure; safe to retry",
        error_code: str = ERR_CLEANING_TRANSIENT_TX_FAILURE,
        phase: str = "PHASE_5",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            phase=phase,
            details=details,
        )
