"""Fixtures and fail-closed local *_test PostgreSQL harness for Feature 3."""

from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import asyncpg
import pytest

from src.modules.cleaning.models import (
    FieldDiagnostic,
    FinalizeFailureCommand,
    FinalizeOpportunityCommand,
    InputClassification,
    MatchedOpportunityDraft,
    OpportunityCleaningStatus,
    RawRecordMetadata,
    ValidatedOpportunityBundle,
)
from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
)

DEFAULT_TEST_DATABASE_URL = "postgresql://postgres:postgres@localhost:5436/afaq_test"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_local_test_database_url(database_url: str) -> str:
    """Validate that DATABASE_URL points to a local *_test PostgreSQL database.

    Raises RuntimeError (fail-closed) for remote hosts or non-*_test databases.
    Returns an asyncpg-compatible DSN string.
    """
    if not database_url:
        raise RuntimeError(
            "Safety gate triggered: DATABASE_URL is empty. "
            "Refusing to run cleaning integration tests."
        )

    try:
        parsed = urlsplit(database_url)
        host = parsed.hostname
        database_name = unquote(parsed.path.removeprefix("/"))
    except ValueError as exc:
        raise RuntimeError(
            "Safety gate triggered: DATABASE_URL is not a valid PostgreSQL URL."
        ) from exc

    if parsed.scheme not in {"postgres", "postgresql"} or not host:
        raise RuntimeError(
            "Safety gate triggered: DATABASE_URL must be a PostgreSQL URL with an explicit host."
        )

    if host.lower() not in _LOOPBACK_HOSTS:
        raise RuntimeError(
            f"Safety gate triggered: DATABASE_URL host '{host}' is not localhost/127.0.0.1/::1."
        )

    if (
        not database_name
        or "/" in database_name
        or not re.fullmatch(r"[A-Za-z0-9_-]+_test", database_name, re.IGNORECASE)
    ):
        raise RuntimeError(
            f"Safety gate triggered: database '{database_name}' must end with '_test'."
        )

    filtered_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key == "schema":
            if value != "public":
                raise RuntimeError(
                    "Safety gate triggered: non-public schema parameter is not supported."
                )
            continue
        filtered_params.append((key, value))

    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(filtered_params),
            parsed.fragment,
        )
    )


TEST_DATABASE_DSN = validate_local_test_database_url(
    os.environ.get("DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
)


class CleaningIntegrationHarness:
    """Tracks per-test PostgreSQL rows and restores/cleans up in finally."""

    def __init__(self, pool: asyncpg.Pool, dsn: str) -> None:
        self.pool = pool
        self.dsn = dsn
        self.created_source_ids: list[UUID] = []
        self.created_operation_ids: list[UUID] = []
        self.created_raw_ids: list[UUID] = []
        self._saved_settings: dict[str, tuple[bool, Any, str | None]] = {}
        self._repos: list[CleaningRepository] = []

    def make_repo(self, worker_id: str = "it-worker") -> CleaningRepository:
        """Create a CleaningRepository tracked for automatic close on teardown."""
        repo = CleaningRepository(dsn=self.dsn, worker_id=worker_id)
        self._repos.append(repo)
        return repo

    async def create_source(self, name_prefix: str = "cleaning-it") -> UUID:
        """Insert a unique isolated source row."""
        source_id = uuid4()
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO sources (id, url, name, is_active, created_at, updated_at)
                VALUES ($1, $2, $3, TRUE, NOW(), NOW())
                """,
                source_id,
                f"https://{name_prefix}-{source_id}.example.test/grants",
                f"{name_prefix}-{str(source_id)[:8]}",
            )
        self.created_source_ids.append(source_id)
        return source_id

    async def create_operation(
        self,
        *,
        status: str = "completed",
        completed_at: datetime | None = None,
        started_at: datetime | None = None,
        source_ids: list[UUID] | None = None,
        total_details_extracted: int = 0,
    ) -> UUID:
        """Insert an isolated scrape_operations row."""
        op_id = uuid4()
        now = datetime.now(UTC)
        resolved_started = started_at or (now - timedelta(minutes=20))
        resolved_completed = (
            completed_at
            if status in {"completed", "partial", "failed"} and completed_at is not None
            else (
                now - timedelta(minutes=10)
                if status in {"completed", "partial"}
                else completed_at
            )
        )
        attempted = [str(sid) for sid in (source_ids or [])]
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO scrape_operations (
                    id, idempotency_key, status, triggered_by,
                    sources_attempted, sources_succeeded, sources_failed,
                    total_listings_found, total_details_extracted, total_files_downloaded,
                    error_summary, started_at, completed_at
                )
                VALUES (
                    $1, $2, $3, 'admin_api',
                    $4, $4, '{}',
                    $5, $5, 0,
                    '{}'::jsonb, $6::timestamptz, $7::timestamptz
                )
                """,
                op_id,
                f"cleaning-it-{op_id}",
                status,
                attempted,
                total_details_extracted,
                resolved_started,
                resolved_completed,
            )
        self.created_operation_ids.append(op_id)
        return op_id

    async def create_raw_grant_detail(
        self,
        *,
        operation_id: UUID,
        source_id: UUID,
        raw_payload: dict[str, Any] | None = None,
        source_url: str | None = None,
        final_application_url: str | None = "https://apply.example.test/form",
        link_verification_status: str = "valid",
        title_language: str = "en",
        body_language: str = "en",
        opportunity_group_id: UUID | None = None,
        created_at: datetime | None = None,
    ) -> UUID:
        """Insert an isolated raw_grant_details row."""
        raw_id = uuid4()
        resolved_source_url = (
            source_url or f"https://portal.example.test/grants/{raw_id}"
        )
        payload = (
            raw_payload
            if raw_payload is not None
            else {
                "schema_version": "1.0",
                "title": f"Test Scholarship {str(raw_id)[:8]}",
                "description": "Integration test scholarship description.",
                "provider_institution_name": "University of Oxford",
                "source_url": resolved_source_url,
            }
        )
        ts = created_at or datetime.now(UTC)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO raw_grant_details (
                    id, operation_id, source_id, opportunity_group_id,
                    source_url, template_version, raw_payload,
                    title_language, body_language, language_confidence,
                    link_verification_status, final_application_url,
                    status, scraped_at, created_at
                )
                VALUES (
                    $1, $2, $3, $4,
                    $5, 1, $6::jsonb,
                    $7, $8, 0.99,
                    $9, $10,
                    'extracted', $11::timestamptz, $11::timestamptz
                )
                """,
                raw_id,
                operation_id,
                source_id,
                opportunity_group_id,
                resolved_source_url,
                json.dumps(payload),
                title_language,
                body_language,
                link_verification_status,
                final_application_url,
                ts,
            )
        self.created_raw_ids.append(raw_id)
        return raw_id

    async def insert_cleaning_state(
        self,
        *,
        raw_grant_detail_id: UUID,
        processing_status: str = "PENDING",
        retry_count: int = 0,
        max_retries: int = 3,
        claim_token: UUID | None = None,
        fencing_version: int = 0,
        lease_owner: str | None = None,
        lease_expires_at: datetime | None = None,
    ) -> UUID:
        """Insert or update an opportunity_cleaning_states row."""
        state_id = uuid4()
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO opportunity_cleaning_states (
                    id, raw_grant_detail_id, processing_status,
                    retry_count, max_retries, claim_token,
                    fencing_version, lease_owner, lease_expires_at,
                    created_at, updated_at
                )
                VALUES (
                    $1, $2, $3::cleaning_processing_status,
                    $4, $5, $6,
                    $7, $8, $9,
                    NOW(), NOW()
                )
                ON CONFLICT (raw_grant_detail_id) DO UPDATE SET
                    processing_status = EXCLUDED.processing_status,
                    retry_count = EXCLUDED.retry_count,
                    max_retries = EXCLUDED.max_retries,
                    claim_token = EXCLUDED.claim_token,
                    fencing_version = EXCLUDED.fencing_version,
                    lease_owner = EXCLUDED.lease_owner,
                    lease_expires_at = EXCLUDED.lease_expires_at,
                    updated_at = NOW()
                """,
                state_id,
                raw_grant_detail_id,
                processing_status,
                retry_count,
                max_retries,
                claim_token,
                fencing_version,
                lease_owner,
                lease_expires_at,
            )
        return state_id

    async def set_system_setting(self, key: str, value: Any) -> None:
        """Set a system_settings key while saving its original state for teardown."""
        async with self.pool.acquire() as conn:
            if key not in self._saved_settings:
                existing = await conn.fetchrow(
                    "SELECT value, description FROM system_settings WHERE key = $1",
                    key,
                )
                if existing is None:
                    self._saved_settings[key] = (False, None, None)
                else:
                    self._saved_settings[key] = (
                        True,
                        existing["value"],
                        existing["description"],
                    )

            await conn.execute(
                """
                INSERT INTO system_settings (key, value, description, updated_at)
                VALUES ($1, $2::jsonb, 'integration test override', NOW())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = NOW()
                """,
                key,
                json.dumps(value),
            )

    async def delete_system_setting(self, key: str) -> None:
        """Delete a system_settings key while saving its original state for teardown."""
        async with self.pool.acquire() as conn:
            if key not in self._saved_settings:
                existing = await conn.fetchrow(
                    "SELECT value, description FROM system_settings WHERE key = $1",
                    key,
                )
                if existing is None:
                    self._saved_settings[key] = (False, None, None)
                else:
                    self._saved_settings[key] = (
                        True,
                        existing["value"],
                        existing["description"],
                    )
            await conn.execute("DELETE FROM system_settings WHERE key = $1", key)

    async def cleanup(self) -> None:
        """Close tracked repositories, restore system_settings, and delete test rows."""
        for repo in self._repos:
            try:
                await repo.close()
            except Exception:
                pass
        self._repos.clear()

        async with self.pool.acquire() as conn:
            for key, (existed, orig_value, orig_desc) in self._saved_settings.items():
                if existed:
                    await conn.execute(
                        """
                        INSERT INTO system_settings (key, value, description, updated_at)
                        VALUES ($1, $2::jsonb, $3, NOW())
                        ON CONFLICT (key) DO UPDATE SET
                            value = EXCLUDED.value,
                            description = EXCLUDED.description,
                            updated_at = NOW()
                        """,
                        key,
                        orig_value,
                        orig_desc,
                    )
                else:
                    await conn.execute(
                        "DELETE FROM system_settings WHERE key = $1", key
                    )
            self._saved_settings.clear()

            if self.created_raw_ids:
                await conn.execute(
                    "DELETE FROM cleaning_results WHERE raw_grant_detail_id = ANY($1::uuid[])",
                    self.created_raw_ids,
                )
                await conn.execute(
                    "DELETE FROM opportunities WHERE raw_grant_detail_id = ANY($1::uuid[])",
                    self.created_raw_ids,
                )
                await conn.execute(
                    "DELETE FROM opportunity_cleaning_states WHERE raw_grant_detail_id = ANY($1::uuid[])",
                    self.created_raw_ids,
                )

            if self.created_operation_ids:
                await conn.execute(
                    "DELETE FROM raw_grant_details WHERE operation_id = ANY($1::uuid[])",
                    self.created_operation_ids,
                )
                await conn.execute(
                    "DELETE FROM scrape_operations WHERE id = ANY($1::uuid[])",
                    self.created_operation_ids,
                )

            if self.created_source_ids:
                await conn.execute(
                    "DELETE FROM raw_grant_details WHERE source_id = ANY($1::uuid[])",
                    self.created_source_ids,
                )
                await conn.execute(
                    "DELETE FROM sources WHERE id = ANY($1::uuid[])",
                    self.created_source_ids,
                )


def build_finalize_opportunity_command(
    *,
    raw_grant_detail_id: UUID,
    operation_id: UUID,
    source_id: UUID,
    claim_token: UUID,
    fencing_version: int,
    title: str | None = "Test Opportunity Title",
    description: str | None = "Cleaned opportunity description.",
    cleaning_status: OpportunityCleaningStatus = OpportunityCleaningStatus.COMPLETE,
    language_id: UUID | None = None,
    provider_institution_id: UUID | None = None,
    opportunity_type_id: UUID | None = None,
    eligible_country_ids: list[UUID] | None = None,
    study_location_ids: list[UUID] | None = None,
    education_level_ids: list[UUID] | None = None,
    major_ids: list[UUID] | None = None,
    special_status_ids: list[UUID] | None = None,
    funding_amount: Decimal | None = Decimal("15000.00"),
    funding_currency_code: str | None = "USD",
) -> FinalizeOpportunityCommand:
    """Build a valid FinalizeOpportunityCommand for integration tests."""
    source_url = f"https://portal.example.test/grants/{raw_grant_detail_id}"
    application_url = (
        f"https://apply.example.test/{raw_grant_detail_id}"
        if cleaning_status == OpportunityCleaningStatus.COMPLETE
        else None
    )
    metadata = RawRecordMetadata(
        raw_grant_detail_id=raw_grant_detail_id,
        operation_id=operation_id,
        source_id=source_id,
        source_url=source_url,
        final_application_url=application_url,
        link_verification_status="valid" if application_url else "unverified",
        title_language="en",
        body_language="en",
    )
    draft = MatchedOpportunityDraft(
        title=title,
        description=description,
        eligibility_text="Open to eligible applicants.",
        application_url=application_url,
        source_url=source_url,
        funding_amount=funding_amount,
        funding_currency_code=funding_currency_code,
        funding_description="Tuition and living stipend",
        deadline=datetime(2027, 6, 1, 12, 0, tzinfo=UTC),
        is_remote=False,
        language_id=language_id,
        provider_institution_id=provider_institution_id,
        opportunity_type_id=opportunity_type_id,
        eligible_country_ids=eligible_country_ids or [],
        study_location_ids=study_location_ids or [],
        education_level_ids=education_level_ids or [],
        major_ids=major_ids or [],
        special_status_ids=special_status_ids or [],
    )
    bundle = ValidatedOpportunityBundle(
        cleaning_status=cleaning_status,
        content_hash="a" * 64,
        matched_draft=draft,
        diagnostics=[
            FieldDiagnostic(
                field_name="title",
                status="normalized",
                message="Title trimmed and sanitized",
            )
        ],
    )
    return FinalizeOpportunityCommand(
        raw_grant_detail_id=raw_grant_detail_id,
        operation_id=operation_id,
        source_id=source_id,
        claim_token=claim_token,
        fencing_version=fencing_version,
        bundle=bundle,
        metadata=metadata,
    )


def build_finalize_failure_command(
    *,
    raw_grant_detail_id: UUID,
    operation_id: UUID,
    claim_token: UUID,
    fencing_version: int,
    error_code: str = "ERR_CLEANING_CORE_CONTENT_INVALID",
    error_message: str = "Core description failed minimum length check",
    input_classification: InputClassification = InputClassification.INVALID,
) -> FinalizeFailureCommand:
    """Build a valid FinalizeFailureCommand for integration tests."""
    return FinalizeFailureCommand(
        raw_grant_detail_id=raw_grant_detail_id,
        operation_id=operation_id,
        claim_token=claim_token,
        fencing_version=fencing_version,
        error_code=error_code,
        error_message=error_message,
        diagnostics=[
            FieldDiagnostic(
                field_name="description",
                status="invalid",
                message=error_message,
                error_code=error_code,
            )
        ],
        input_classification=input_classification,
    )


@pytest.fixture
async def db_pool() -> AsyncGenerator[asyncpg.Pool, None]:
    """Create an isolated asyncpg pool against the local *_test PostgreSQL DB."""
    dsn = validate_local_test_database_url(
        os.environ.get("DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    )
    pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=8)
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
async def cleaning_harness(
    db_pool: asyncpg.Pool,
) -> AsyncGenerator[CleaningIntegrationHarness, None]:
    """Provide an isolated harness that cleans up all created test data."""
    harness = CleaningIntegrationHarness(pool=db_pool, dsn=TEST_DATABASE_DSN)
    try:
        yield harness
    finally:
        await harness.cleanup()


@pytest.fixture
async def cleaning_repo(
    cleaning_harness: CleaningIntegrationHarness,
) -> CleaningRepository:
    """Provide a connected CleaningRepository bound to the local *_test DB."""
    repo = cleaning_harness.make_repo(worker_id="it-worker-primary")
    await repo.connect()
    return repo
