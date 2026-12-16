"""Unit tests for Phase 2 cleaning exceptions, boundary exports, and settings defaults."""

import ast
import os
from pathlib import Path

import pytest

import src.modules.cleaning as cleaning
from src.modules.cleaning import exceptions as cleaning_exceptions
from src.modules.cleaning import models as cleaning_models
from src.modules.cleaning.exceptions import (
    ERR_CLEANING_ALIAS_CONFLICT,
    ERR_CLEANING_CONTRACT_VERSION_MISSING,
    ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED,
    ERR_CLEANING_CORE_CONTENT_INVALID,
    ERR_CLEANING_CRITICAL_FIELD_DEGRADED,
    ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
    ERR_CLEANING_MISSING_SOURCE_URL,
    ERR_CLEANING_OPERATION_ALREADY_ACTIVE,
    ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED,
    ERR_CLEANING_PAYLOAD_INVALID_JSON,
    ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED,
    ERR_CLEANING_RECONCILE_SWEEP_LOCKED,
    ERR_CLEANING_REVIEWED_RECORD_PROTECTED,
    ERR_CLEANING_STALE_CLAIM_TOKEN,
    ERR_CLEANING_TRANSIENT_TX_FAILURE,
    ERR_CLEANING_TYPE_MISMATCH,
    ERR_CLEANING_UNKNOWN_FIELDS,
    CleaningCircuitOpenError,
    CleaningClaimLostError,
    CleaningContentError,
    CleaningDbDisconnectError,
    CleaningError,
    CleaningInfrastructureError,
    CleaningReviewedRecordError,
    CleaningTransientTxError,
    ContractVersionError,
    PayloadValidationError,
)
from src.modules.core.config.settings import Settings

EXPECTED_ERROR_CODES = {
    "ERR_CLEANING_PAYLOAD_INVALID_JSON": ERR_CLEANING_PAYLOAD_INVALID_JSON,
    "ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED": ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED,
    "ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED": ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED,
    "ERR_CLEANING_CONTRACT_VERSION_MISSING": ERR_CLEANING_CONTRACT_VERSION_MISSING,
    "ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED": ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED,
    "ERR_CLEANING_UNKNOWN_FIELDS": ERR_CLEANING_UNKNOWN_FIELDS,
    "ERR_CLEANING_TYPE_MISMATCH": ERR_CLEANING_TYPE_MISMATCH,
    "ERR_CLEANING_MISSING_SOURCE_URL": ERR_CLEANING_MISSING_SOURCE_URL,
    "ERR_CLEANING_CORE_CONTENT_INVALID": ERR_CLEANING_CORE_CONTENT_INVALID,
    "ERR_CLEANING_ALIAS_CONFLICT": ERR_CLEANING_ALIAS_CONFLICT,
    "ERR_CLEANING_CRITICAL_FIELD_DEGRADED": ERR_CLEANING_CRITICAL_FIELD_DEGRADED,
    "ERR_CLEANING_OPERATION_ALREADY_ACTIVE": ERR_CLEANING_OPERATION_ALREADY_ACTIVE,
    "ERR_CLEANING_RECONCILE_SWEEP_LOCKED": ERR_CLEANING_RECONCILE_SWEEP_LOCKED,
    "ERR_CLEANING_STALE_CLAIM_TOKEN": ERR_CLEANING_STALE_CLAIM_TOKEN,
    "ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN": ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
    "ERR_CLEANING_TRANSIENT_TX_FAILURE": ERR_CLEANING_TRANSIENT_TX_FAILURE,
    "ERR_CLEANING_REVIEWED_RECORD_PROTECTED": ERR_CLEANING_REVIEWED_RECORD_PROTECTED,
}

EXCEPTION_DEFAULTS = [
    (
        CleaningError,
        "ERR_CLEANING_PIPELINE",
        "CLEANING",
        "Data cleaning pipeline error",
    ),
    (
        CleaningContentError,
        ERR_CLEANING_CORE_CONTENT_INVALID,
        "PHASE_2",
        "Raw opportunity content failed validation",
    ),
    (
        PayloadValidationError,
        ERR_CLEANING_PAYLOAD_INVALID_JSON,
        "PHASE_2",
        "Raw payload failed structural or schema validation",
    ),
    (
        ContractVersionError,
        ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED,
        "PHASE_2",
        "Payload contract version is missing or unsupported",
    ),
    (
        CleaningClaimLostError,
        ERR_CLEANING_STALE_CLAIM_TOKEN,
        "PHASE_5",
        "Cleaning lease ownership lost due to stale claim token",
    ),
    (
        CleaningReviewedRecordError,
        ERR_CLEANING_REVIEWED_RECORD_PROTECTED,
        "PHASE_5",
        "Human-reviewed opportunity record cannot be overwritten",
    ),
    (
        CleaningInfrastructureError,
        ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
        "INFRASTRUCTURE",
        "Cleaning infrastructure error occurred",
    ),
    (
        CleaningCircuitOpenError,
        ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
        "PHASE_1",
        "Database unavailable; cleaning circuit breaker is open",
    ),
    (
        CleaningDbDisconnectError,
        ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN,
        "HEARTBEAT",
        "Database connection lost during cleaning processing",
    ),
    (
        CleaningTransientTxError,
        ERR_CLEANING_TRANSIENT_TX_FAILURE,
        "PHASE_5",
        "Transient database transaction failure; safe to retry",
    ),
]

FORBIDDEN_IMPORT_PREFIXES = (
    "prisma",
    "src.api",
    "src.modules.scraping",
    "httpx",
    "playwright",
    "crawl4ai",
)

EXPECTED_CLEANING_SETTINGS_DEFAULTS: dict[str, object] = {
    "cleaning_enabled": False,
    "cleaning_reconciliation_enabled": False,
    "cleaning_reconciliation_interval_sec": 1800,
    "cleaning_reconciliation_grace_period_sec": 120,
    "cleaning_reconciliation_max_ops_per_sweep": 20,
    "cleaning_lease_seconds": 300,
    "cleaning_heartbeat_interval_sec": 60,
    "cleaning_circuit_breaker_threshold": 3,
    "cleaning_circuit_breaker_recovery_sec": 30,
    "cleaning_max_payload_bytes": 5_242_880,
    "cleaning_max_json_depth": 10,
    "cleaning_default_worker_concurrency": 4,
    "cleaning_worker_concurrency_setting_key": "cleaning_worker_concurrency",
}


def test_error_code_constants_match_expected_identifiers() -> None:
    """Verify all 17 standardized domain error code constants match LLD §5.3."""
    assert len(EXPECTED_ERROR_CODES) == 17
    for name, value in EXPECTED_ERROR_CODES.items():
        assert value == name


def test_exception_hierarchy_matches_lld() -> None:
    """Verify exception inheritance tree and branch isolation per LLD §9.1."""
    assert issubclass(CleaningError, Exception)

    assert issubclass(CleaningContentError, CleaningError)
    assert issubclass(PayloadValidationError, CleaningContentError)
    assert issubclass(ContractVersionError, CleaningContentError)

    assert issubclass(CleaningClaimLostError, CleaningError)
    assert issubclass(CleaningReviewedRecordError, CleaningError)

    assert issubclass(CleaningInfrastructureError, CleaningError)
    assert issubclass(CleaningCircuitOpenError, CleaningInfrastructureError)
    assert issubclass(CleaningDbDisconnectError, CleaningInfrastructureError)
    assert issubclass(CleaningTransientTxError, CleaningInfrastructureError)

    # Branch separation: non-retryable content, lease/review, and infra errors stay distinct.
    assert not issubclass(CleaningClaimLostError, CleaningContentError)
    assert not issubclass(CleaningClaimLostError, CleaningInfrastructureError)
    assert not issubclass(CleaningReviewedRecordError, CleaningContentError)
    assert not issubclass(CleaningReviewedRecordError, CleaningInfrastructureError)
    assert not issubclass(CleaningContentError, CleaningInfrastructureError)
    assert not issubclass(CleaningInfrastructureError, CleaningContentError)


@pytest.mark.parametrize(
    ("exc_cls", "expected_code", "expected_phase", "expected_message"),
    EXCEPTION_DEFAULTS,
)
def test_exception_defaults_and_formatting(
    exc_cls: type[CleaningError],
    expected_code: str,
    expected_phase: str,
    expected_message: str,
) -> None:
    """Verify default error_code, phase, message, str(), and repr() for every exception."""
    exc = exc_cls()
    assert exc.error_code == expected_code
    assert exc.phase == expected_phase
    assert exc.message == expected_message
    assert exc.details == {}
    assert str(exc) == expected_message
    assert repr(exc) == (
        f"{exc_cls.__name__}("
        f"error_code={expected_code!r}, "
        f"phase={expected_phase!r}, "
        f"message={expected_message!r})"
    )


@pytest.mark.parametrize(("exc_cls", "_", "__", "___"), EXCEPTION_DEFAULTS)
def test_exception_sanitizes_raw_payload_and_claim_token(
    exc_cls: type[CleaningError],
    _: str,
    __: str,
    ___: str,
) -> None:
    """Ensure raw_payload and claim_token are stripped from details, str(), and repr()."""
    raw_details = {
        "raw_payload": {"title": "SensitivePayloadBody"},
        "claim_token": "secret-claim-token-value",
        "raw_grant_detail_id": "00000000-0000-0000-0000-000000000001",
        "field_name": "deadline",
    }
    exc = exc_cls(message="Safe diagnostic message", details=raw_details)

    assert "raw_payload" not in exc.details
    assert "claim_token" not in exc.details
    assert exc.details == {
        "raw_grant_detail_id": "00000000-0000-0000-0000-000000000001",
        "field_name": "deadline",
    }

    # Mutating caller dict must not affect exception details.
    raw_details["mutated_after"] = "should-not-appear"
    assert "mutated_after" not in exc.details

    rendered = f"{str(exc)} | {repr(exc)}"
    for forbidden_fragment in (
        "raw_payload",
        "SensitivePayloadBody",
        "claim_token",
        "secret-claim-token-value",
    ):
        assert forbidden_fragment not in rendered


def test_exception_custom_error_code_and_phase_overrides() -> None:
    """Verify subclasses allow explicit error_code and phase overrides."""
    payload_err = PayloadValidationError(
        message="Payload exceeds limit",
        error_code=ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED,
        phase="PHASE_2_SIZE_CHECK",
        details={"max_bytes": 5_242_880},
    )
    assert isinstance(payload_err, CleaningContentError)
    assert payload_err.error_code == ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED
    assert payload_err.phase == "PHASE_2_SIZE_CHECK"
    assert payload_err.details == {"max_bytes": 5_242_880}

    contract_err = ContractVersionError(
        message="Missing schema_version",
        error_code=ERR_CLEANING_CONTRACT_VERSION_MISSING,
    )
    assert isinstance(contract_err, CleaningContentError)
    assert contract_err.error_code == ERR_CLEANING_CONTRACT_VERSION_MISSING
    assert contract_err.phase == "PHASE_2"


def test_cleaning_package_exports_are_complete_and_unique() -> None:
    """Verify src.modules.cleaning.__all__ exports every public exception, constant, and model."""
    exported = cleaning.__all__
    assert len(exported) == len(set(exported))

    for symbol_name in exported:
        assert hasattr(cleaning, symbol_name)

    expected_exception_symbols = {
        name
        for name in dir(cleaning_exceptions)
        if name.startswith("ERR_CLEANING_")
        or (
            isinstance(getattr(cleaning_exceptions, name), type)
            and issubclass(getattr(cleaning_exceptions, name), CleaningError)
        )
    }
    for name in expected_exception_symbols:
        assert name in exported
        assert getattr(cleaning, name) is getattr(cleaning_exceptions, name)

    expected_model_symbols = {
        name
        for name, obj in vars(cleaning_models).items()
        if not name.startswith("_")
        and getattr(obj, "__module__", None) == cleaning_models.__name__
    }
    assert expected_model_symbols
    for name in expected_model_symbols:
        assert name in exported
        assert getattr(cleaning, name) is getattr(cleaning_models, name)


def _extract_imports(source_path: Path) -> list[str]:
    """Return all imported module paths declared in a Python source file."""
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module:
                imports.append(module)
                for alias in node.names:
                    imports.append(f"{module}.{alias.name}")
    return imports


def test_cleaning_module_boundary_isolation_and_root_layout() -> None:
    """Enforce ARCH-009 root file layout and prohibit forbidden dependency imports."""
    cleaning_dir = Path(cleaning.__file__).resolve().parent

    root_files = {p.name for p in cleaning_dir.iterdir() if p.is_file()}
    assert root_files == {"__init__.py", "models.py", "exceptions.py"}

    py_files = sorted(cleaning_dir.rglob("*.py"))
    assert py_files

    for py_file in py_files:
        for imported in _extract_imports(py_file):
            for forbidden in FORBIDDEN_IMPORT_PREFIXES:
                assert imported != forbidden and not imported.startswith(
                    f"{forbidden}."
                ), f"{py_file.name} imports forbidden module {imported!r}"


def test_settings_cleaning_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all 13 cleaning_* Settings fields exist with exact defaults."""
    for env_key in list(os.environ):
        if env_key.startswith("CLEANING_"):
            monkeypatch.delenv(env_key, raising=False)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    cleaning_fields = [
        name for name in Settings.model_fields if name.startswith("cleaning_")
    ]
    assert len(cleaning_fields) == 13
    assert set(cleaning_fields) == set(EXPECTED_CLEANING_SETTINGS_DEFAULTS)

    for field_name, expected_default in EXPECTED_CLEANING_SETTINGS_DEFAULTS.items():
        actual = getattr(settings, field_name)
        assert actual == expected_default
        assert type(actual) is type(expected_default)


def test_settings_existing_core_defaults_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure adding cleaning_* fields did not alter existing Settings defaults."""
    for env_key in (
        "ENVIRONMENT",
        "LOG_LEVEL",
        "API_KEY_HEADER_NAME",
        "WEBHOOK_TIMEOUT",
        "AI_TIMEOUT_SECONDS",
        "AI_MAX_RETRIES",
        "CRAWLER_MAX_CONCURRENT_CRAWLS",
        "CRAWLER_MAX_CONCURRENT_BROWSER_PAGES",
        "CRAWLER_MAX_CONCURRENT_SOURCES",
        "CRAWLER_PAGE_TIMEOUT_SEC",
        "CRAWLER_MAX_OPERATION_TIMEOUT_SEC",
        "CRAWLER_DEFAULT_RATE_LIMIT_DELAY_SEC",
        "CRAWLER_BROWSER_RECYCLE_PAGES",
        "CRAWLER_HTTP_FIRST_ENABLED",
        "CRAWLER_RENDERER_PROCESS_LIMIT",
        "S3_ATTACHMENTS_BUCKET",
        "AWS_REGION",
    ):
        monkeypatch.delenv(env_key, raising=False)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.environment == "development"
    assert settings.log_level == "INFO"
    assert settings.api_key_header_name == "X-API-Key"
    assert settings.webhook_timeout == 15.0
    assert settings.ai_timeout_seconds == 60.0
    assert settings.ai_max_retries == 2
    assert settings.crawler_max_concurrent_crawls == 8
    assert settings.crawler_max_concurrent_browser_pages == 2
    assert settings.crawler_max_concurrent_sources == 4
    assert settings.crawler_page_timeout_sec == 30
    assert settings.crawler_max_operation_timeout_sec == 1200
    assert settings.crawler_default_rate_limit_delay_sec == 1.0
    assert settings.crawler_browser_recycle_pages == 250
    assert settings.crawler_http_first_enabled is True
    assert settings.crawler_renderer_process_limit == 2
    assert settings.s3_attachments_bucket == "afaq-attachments"
    assert settings.aws_region == "us-east-1"


def test_settings_cleaning_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify cleaning_* Settings fields can be overridden via environment variables."""
    monkeypatch.setenv("CLEANING_ENABLED", "true")
    monkeypatch.setenv("CLEANING_RECONCILIATION_ENABLED", "true")
    monkeypatch.setenv("CLEANING_MAX_PAYLOAD_BYTES", "1048576")
    monkeypatch.setenv("CLEANING_LEASE_SECONDS", "600")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.cleaning_enabled is True
    assert settings.cleaning_reconciliation_enabled is True
    assert settings.cleaning_max_payload_bytes == 1_048_576
    assert settings.cleaning_lease_seconds == 600
