"""PostgreSQL repository for Feature 3 (Data Cleaning Pipeline) using asyncpg."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

import asyncpg

from src.modules.cleaning.exceptions import (
    ERR_CLEANING_MAX_RETRIES_EXCEEDED,
    CleaningClaimLostError,
    CleaningDbDisconnectError,
    CleaningError,
    CleaningInfrastructureError,
    CleaningReviewedRecordError,
    CleaningTransientTxError,
)
from src.modules.cleaning.models import (
    ClaimedRawRecord,
    CleaningResultOutcome,
    ExistingResultSummary,
    FinalizationReceipt,
    FinalizeFailureCommand,
    FinalizeOpportunityCommand,
    OperationCleaningProgress,
    RawRecordMetadata,
    ReferenceDataSnapshot,
)
from src.modules.core.config.settings import get_settings

logger = logging.getLogger(__name__)

_DEFAULT_CONCURRENCY_LIMIT = 4
_MIN_CONCURRENCY_LIMIT = 1
_MAX_CONCURRENCY_LIMIT = 32

_TRANSIENT_SQLSTATES = frozenset({"40P01", "40001"})
_CONNECTION_ERROR_CLASSES = (
    OSError,
    TimeoutError,
    asyncpg.InterfaceError,
    asyncpg.PostgresConnectionError,
    asyncpg.ConnectionDoesNotExistError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
)


def _translate_db_error(
    exc: BaseException,
    phase: str,
) -> CleaningInfrastructureError:
    """Translate asyncpg / OS exceptions into domain infrastructure exceptions.

    Never includes raw_payload, claim_token, or raw SQL text.
    """
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate in _TRANSIENT_SQLSTATES or isinstance(
        exc,
        (asyncpg.DeadlockDetectedError, asyncpg.SerializationError),
    ):
        return CleaningTransientTxError(
            message="Transient database transaction failure; safe to retry",
            phase=phase,
            details={"sqlstate": sqlstate} if sqlstate else None,
        )

    if isinstance(exc, _CONNECTION_ERROR_CLASSES) or (
        isinstance(sqlstate, str) and sqlstate.startswith(("08", "57P"))
    ):
        return CleaningDbDisconnectError(
            message="Database connection error during cleaning operation",
            phase=phase,
            details={"sqlstate": sqlstate} if sqlstate else None,
        )

    return CleaningInfrastructureError(
        message="Database infrastructure error during cleaning operation",
        phase=phase,
        details={"sqlstate": sqlstate} if sqlstate else None,
    )


def _parse_concurrency_limit(raw_value: Any) -> int:
    """Parse and clamp worker concurrency limit to [1, 32], defaulting to 4."""
    if raw_value is None:
        return _DEFAULT_CONCURRENCY_LIMIT

    parsed: Any = raw_value
    if isinstance(parsed, str):
        stripped = parsed.strip()
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = stripped

    if isinstance(parsed, dict) and "value" in parsed:
        parsed = parsed["value"]

    if isinstance(parsed, bool):
        return _DEFAULT_CONCURRENCY_LIMIT

    value: int | None = None
    if isinstance(parsed, int):
        value = parsed
    elif isinstance(parsed, str):
        try:
            value = int(parsed.strip())
        except ValueError:
            value = None

    if value is None:
        return _DEFAULT_CONCURRENCY_LIMIT

    return max(_MIN_CONCURRENCY_LIMIT, min(_MAX_CONCURRENCY_LIMIT, value))


def _decode_raw_payload(raw_value: Any) -> dict[str, Any] | str | None:
    """Decode JSONB raw_payload into a dict when possible, preserving str fallback."""
    if raw_value is None or isinstance(raw_value, dict):
        return raw_value
    if isinstance(raw_value, str):
        if len(raw_value.encode("utf-8")) > 5_242_880:
            return raw_value
        try:
            decoded = json.loads(raw_value)
        except (json.JSONDecodeError, RecursionError):
            return raw_value
        return decoded if isinstance(decoded, dict) else raw_value
    return str(raw_value)


def _dedupe_uuids(ids: list[UUID]) -> list[UUID]:
    """Return unique UUIDs preserving input order."""
    return list(dict.fromkeys(ids))


_PRISMA_ONLY_DSN_PARAMS = frozenset(
    {
        "schema",
        "connection_limit",
        "pool_timeout",
        "pgbouncer",
        "statement_cache_size",
        "pool_min_size",
        "socket_timeout",
        "sslaccept",
        "sslidentity",
        "sslpassword",
    }
)


def _sanitize_asyncpg_dsn(dsn: str) -> str:
    """Strip Prisma-only query parameters before passing a DSN to asyncpg."""
    parsed = urlsplit(dsn)
    filtered_params = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _PRISMA_ONLY_DSN_PARAMS
    ]
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(filtered_params),
            parsed.fragment,
        )
    )


class CleaningRepository:
    """Asyncpg-backed PostgreSQL repository for Feature 3 data cleaning."""

    def __init__(
        self,
        dsn: str | None = None,
        pool: asyncpg.Pool | None = None,
        worker_id: str | None = None,
    ) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = pool
        self._owns_pool: bool = pool is None
        default_worker = f"{socket.gethostname()}:{os.getpid()}"
        self._worker_id = (worker_id or default_worker)[:128]
        self._sweep_lock_conn: asyncpg.Connection | None = None
        self._sweep_lock_pending: bool = False
        self._operation_lock_conns: dict[UUID, asyncpg.Connection] = {}
        self._pending_operation_locks: set[UUID] = set()
        self._lock_guard = asyncio.Lock()

    async def connect(self) -> None:
        """Initialize the asyncpg connection pool if not already created."""
        if self._pool is not None:
            return
        dsn = self._dsn or get_settings().database_url
        if not dsn:
            raise CleaningDbDisconnectError(
                message="Database URL is not configured for cleaning repository",
                phase="CONNECT",
            )
        sanitized_dsn = _sanitize_asyncpg_dsn(dsn)
        try:
            self._pool = await asyncpg.create_pool(
                dsn=sanitized_dsn, min_size=1, max_size=10
            )
            self._owns_pool = True
        except Exception as exc:
            raise _translate_db_error(exc, phase="CONNECT") from None

    async def close(self) -> None:
        """Release any held advisory lock connections and close owned pool."""
        async with self._lock_guard:
            pool = self._pool
            owns_pool = self._owns_pool
            sweep_conn = self._sweep_lock_conn
            self._sweep_lock_conn = None
            op_conns = list(self._operation_lock_conns.items())
            self._operation_lock_conns.clear()

        if pool is not None:
            if sweep_conn is not None:
                await self._safe_release_lock_connection(
                    pool,
                    sweep_conn,
                    "SELECT pg_advisory_unlock(hashtextextended('cleaning_reconciliation_sweep', 0))",
                )

            for op_id, conn in op_conns:
                await self._safe_release_lock_connection(
                    pool,
                    conn,
                    "SELECT pg_advisory_unlock(hashtextextended('cleaning_op:' || $1::text, 0))",
                    str(op_id),
                )

            if owns_pool:
                await pool.close()
                async with self._lock_guard:
                    if self._pool is pool:
                        self._pool = None

    async def _safe_release_lock_connection(
        self,
        pool: asyncpg.Pool,
        conn: asyncpg.Connection,
        unlock_sql: str,
        *args: Any,
    ) -> None:
        try:
            if not conn.is_closed():
                await conn.fetchval(unlock_sql, *args)
        except Exception:
            logger.debug("Failed to unlock advisory lock during close", exc_info=True)
        finally:
            try:
                await pool.release(conn)
            except Exception:
                logger.debug(
                    "Failed to release lock connection during close", exc_info=True
                )

    async def _ensure_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            await self.connect()
        assert self._pool is not None
        return self._pool

    async def check_readiness(self) -> bool:
        """Verify database connectivity via SELECT 1."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                result = await conn.fetchval("SELECT 1")
            return result == 1
        except CleaningDbDisconnectError:
            raise
        except Exception as exc:
            translated = _translate_db_error(exc, phase="PHASE_1")
            if isinstance(translated, CleaningDbDisconnectError):
                raise translated from exc
            raise CleaningDbDisconnectError(
                message="Database readiness check failed",
                phase="PHASE_1",
            ) from exc

    async def get_worker_concurrency_limit(self, setting_key: str) -> int:
        """Read and clamp worker concurrency limit from system_settings."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT value FROM system_settings WHERE key = $1",
                    setting_key,
                )
            if row is None:
                return _DEFAULT_CONCURRENCY_LIMIT
            return _parse_concurrency_limit(row["value"])
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_1") from exc

    async def try_acquire_reconciliation_sweep_lock(self) -> bool:
        """Acquire session-level advisory lock for the 30-minute reconciliation sweep."""
        pool = await self._ensure_pool()
        async with self._lock_guard:
            if self._sweep_lock_conn is not None or self._sweep_lock_pending:
                return False
            self._sweep_lock_pending = True

        conn: asyncpg.Connection | None = None
        acquired = False
        try:
            conn = await pool.acquire()
            acquired = bool(
                await conn.fetchval(
                    "SELECT pg_try_advisory_lock(hashtextextended('cleaning_reconciliation_sweep', 0))"
                )
            )
            if acquired:
                async with self._lock_guard:
                    self._sweep_lock_conn = conn
                    self._sweep_lock_pending = False
                return True
            await pool.release(conn)
            async with self._lock_guard:
                self._sweep_lock_pending = False
            return False
        except BaseException as exc:
            if conn is not None and not acquired:
                try:
                    await pool.release(conn)
                except Exception:
                    pass
            async with self._lock_guard:
                self._sweep_lock_pending = False
            if isinstance(exc, Exception):
                raise _translate_db_error(exc, phase="RECONCILIATION") from exc
            raise

    async def release_reconciliation_sweep_lock(self) -> None:
        """Release the session-level reconciliation sweep advisory lock."""
        pool = await self._ensure_pool()
        async with self._lock_guard:
            conn = self._sweep_lock_conn
            if conn is None:
                return
            self._sweep_lock_conn = None

        try:
            await conn.fetchval(
                "SELECT pg_advisory_unlock(hashtextextended('cleaning_reconciliation_sweep', 0))"
            )
        except Exception as exc:
            raise _translate_db_error(exc, phase="RECONCILIATION") from exc
        finally:
            try:
                await pool.release(conn)
            except Exception:
                pass

    async def try_acquire_operation_lock(self, operation_id: UUID) -> bool:
        """Acquire session-level advisory lock for a specific scrape operation."""
        pool = await self._ensure_pool()
        async with self._lock_guard:
            if (
                operation_id in self._operation_lock_conns
                or operation_id in self._pending_operation_locks
            ):
                return False
            self._pending_operation_locks.add(operation_id)

        conn: asyncpg.Connection | None = None
        acquired = False
        try:
            conn = await pool.acquire()
            acquired = bool(
                await conn.fetchval(
                    "SELECT pg_try_advisory_lock(hashtextextended('cleaning_op:' || $1::text, 0))",
                    str(operation_id),
                )
            )
            if acquired:
                async with self._lock_guard:
                    self._operation_lock_conns[operation_id] = conn
                    self._pending_operation_locks.discard(operation_id)
                return True
            await pool.release(conn)
            async with self._lock_guard:
                self._pending_operation_locks.discard(operation_id)
            return False
        except BaseException as exc:
            if conn is not None and not acquired:
                try:
                    await pool.release(conn)
                except Exception:
                    pass
            async with self._lock_guard:
                self._pending_operation_locks.discard(operation_id)
            if isinstance(exc, Exception):
                raise _translate_db_error(exc, phase="PHASE_1") from exc
            raise

    async def release_operation_lock(self, operation_id: UUID) -> None:
        """Release the session-level operation advisory lock."""
        pool = await self._ensure_pool()
        async with self._lock_guard:
            conn = self._operation_lock_conns.pop(operation_id, None)
            if conn is None:
                return

        try:
            await conn.fetchval(
                "SELECT pg_advisory_unlock(hashtextextended('cleaning_op:' || $1::text, 0))",
                str(operation_id),
            )
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_1") from exc
        finally:
            try:
                await pool.release(conn)
            except Exception:
                pass

    async def load_reference_snapshot(self) -> ReferenceDataSnapshot:
        """Load active reference table rows into an in-memory snapshot."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                countries = await conn.fetch("""
                    SELECT id, name_en, name_ar, nationality_name_en,
                           nationality_name_ar, iso_code, iso_code2
                    FROM countries
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                cities = await conn.fetch("""
                    SELECT id, name_en, name_ar, country_id
                    FROM cities
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                institutions = await conn.fetch("""
                    SELECT id, name_en, name_ar, short_name_en,
                           short_name_ar, country_id, city_id, type
                    FROM institutions
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                majors = await conn.fetch("""
                    SELECT id, name_en, name_ar, category_id
                    FROM majors
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                major_categories = await conn.fetch("""
                    SELECT id, name_en, name_ar
                    FROM major_categories
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                education_levels = await conn.fetch("""
                    SELECT id, code, name_en, name_ar
                    FROM education_levels
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                opportunity_types = await conn.fetch("""
                    SELECT id, code, name_en, name_ar
                    FROM opportunity_types
                    WHERE is_active = TRUE
                    ORDER BY name_en ASC
                    """)
                special_statuses = await conn.fetch("""
                    SELECT id, name_en, name_ar
                    FROM special_statuses
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                languages_master = await conn.fetch("""
                    SELECT id, iso_code, name_en, name_ar
                    FROM languages_master
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                standardized_tests = await conn.fetch("""
                    SELECT id, name_en, name_ar, min_score, max_score, score_step
                    FROM standardized_tests
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)
                proficiency_levels = await conn.fetch("""
                    SELECT id, name_en, name_ar, sort_order
                    FROM proficiency_levels
                    WHERE is_active = TRUE
                    ORDER BY sort_order ASC, name_en ASC
                    """)

            return ReferenceDataSnapshot(
                countries=[dict(r) for r in countries],
                cities=[dict(r) for r in cities],
                institutions=[dict(r) for r in institutions],
                majors=[dict(r) for r in majors],
                major_categories=[dict(r) for r in major_categories],
                education_levels=[dict(r) for r in education_levels],
                opportunity_types=[dict(r) for r in opportunity_types],
                special_statuses=[dict(r) for r in special_statuses],
                languages_master=[dict(r) for r in languages_master],
                standardized_tests=[dict(r) for r in standardized_tests],
                proficiency_levels=[dict(r) for r in proficiency_levels],
            )
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_3B") from exc

    async def claim_next_records(
        self,
        operation_id: UUID,
        limit: int,
        lease_seconds: int,
    ) -> list[ClaimedRawRecord]:
        """Atomically seed state rows and claim eligible records with SKIP LOCKED."""
        if limit <= 0:
            return []

        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                async with conn.transaction(isolation="read_committed"):
                    await conn.execute(
                        """
                        INSERT INTO opportunity_cleaning_states (
                            raw_grant_detail_id,
                            processing_status
                        )
                        SELECT id, 'PENDING'::cleaning_processing_status
                        FROM raw_grant_details
                        WHERE operation_id = $1
                        ON CONFLICT (raw_grant_detail_id) DO NOTHING
                        """,
                        operation_id,
                    )

                    await self._finalize_exhausted_retries(conn, operation_id)

                    selected = await conn.fetch(
                        """
                        SELECT
                            ocs.id AS state_id,
                            ocs.raw_grant_detail_id,
                            rgd.operation_id,
                            rgd.source_id,
                            rgd.source_url,
                            rgd.final_application_url,
                            rgd.link_verification_status,
                            rgd.title_language,
                            rgd.body_language,
                            rgd.opportunity_group_id,
                            rgd.raw_payload
                        FROM opportunity_cleaning_states ocs
                        JOIN raw_grant_details rgd
                          ON rgd.id = ocs.raw_grant_detail_id
                        WHERE rgd.operation_id = $1
                          AND NOT EXISTS (
                              SELECT 1
                              FROM cleaning_results cr
                              WHERE cr.raw_grant_detail_id = ocs.raw_grant_detail_id
                          )
                          AND ocs.retry_count < ocs.max_retries
                          AND (
                              ocs.processing_status = 'PENDING'::cleaning_processing_status
                              OR (
                                  ocs.processing_status = 'PROCESSING'::cleaning_processing_status
                                  AND ocs.lease_expires_at < NOW()
                              )
                          )
                        ORDER BY ocs.created_at ASC
                        LIMIT $2
                        FOR UPDATE OF ocs SKIP LOCKED
                        """,
                        operation_id,
                        limit,
                    )

                    if not selected:
                        return []

                    state_ids = [row["state_id"] for row in selected]
                    updated = await conn.fetch(
                        """
                        UPDATE opportunity_cleaning_states
                        SET processing_status = 'PROCESSING'::cleaning_processing_status,
                            claim_token = gen_random_uuid(),
                            fencing_version = fencing_version + 1,
                            lease_owner = $2,
                            lease_expires_at = NOW() + ($3 * INTERVAL '1 second'),
                            heartbeat_at = NOW(),
                            started_at = COALESCE(started_at, NOW()),
                            retry_count = retry_count + 1,
                            updated_at = NOW()
                        WHERE id = ANY($1::uuid[])
                        RETURNING
                            raw_grant_detail_id,
                            claim_token,
                            fencing_version,
                            lease_expires_at,
                            retry_count
                        """,
                        state_ids,
                        self._worker_id,
                        lease_seconds,
                    )

            lease_by_raw_id = {row["raw_grant_detail_id"]: row for row in updated}
            claimed: list[ClaimedRawRecord] = []
            for row in selected:
                lease = lease_by_raw_id[row["raw_grant_detail_id"]]
                claimed.append(
                    ClaimedRawRecord(
                        metadata=RawRecordMetadata(
                            raw_grant_detail_id=row["raw_grant_detail_id"],
                            operation_id=row["operation_id"],
                            source_id=row["source_id"],
                            source_url=row["source_url"],
                            final_application_url=row["final_application_url"],
                            link_verification_status=row["link_verification_status"],
                            title_language=row["title_language"],
                            body_language=row["body_language"],
                            opportunity_group_id=row["opportunity_group_id"],
                        ),
                        raw_payload=_decode_raw_payload(row["raw_payload"]),
                        claim_token=lease["claim_token"],
                        fencing_version=lease["fencing_version"],
                        lease_expires_at=lease["lease_expires_at"],
                        retry_count=lease["retry_count"],
                    )
                )
            return claimed
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_1") from exc

    @staticmethod
    async def _finalize_exhausted_retries(
        conn: asyncpg.Connection,
        operation_id: UUID,
    ) -> None:
        """Dead-letter expired PROCESSING records that exhausted max_retries."""
        await conn.execute(
            """
            WITH exhausted AS (
                SELECT ocs.id
                FROM opportunity_cleaning_states ocs
                JOIN raw_grant_details rgd
                  ON rgd.id = ocs.raw_grant_detail_id
                WHERE rgd.operation_id = $1
                  AND ocs.processing_status = 'PROCESSING'::cleaning_processing_status
                  AND ocs.lease_expires_at < NOW()
                  AND ocs.retry_count >= ocs.max_retries
                  AND NOT EXISTS (
                      SELECT 1
                      FROM cleaning_results cr
                      WHERE cr.raw_grant_detail_id = ocs.raw_grant_detail_id
                  )
                FOR UPDATE OF ocs SKIP LOCKED
            ),
            updated_ocs AS (
                UPDATE opportunity_cleaning_states ocs
                SET processing_status = 'FAILED'::cleaning_processing_status,
                    last_error_code = COALESCE(ocs.last_error_code, $2),
                    last_error_message = COALESCE(ocs.last_error_message, $3),
                    claim_token = NULL,
                    lease_expires_at = NULL,
                    completed_at = NOW(),
                    updated_at = NOW()
                FROM exhausted e
                WHERE ocs.id = e.id
                RETURNING
                    ocs.raw_grant_detail_id,
                    ocs.last_error_code,
                    ocs.last_error_message
            )
            INSERT INTO cleaning_results (
                raw_grant_detail_id,
                completed_opportunity_id,
                outcome,
                failure_code,
                failure_stage,
                error_reasons,
                diagnostics,
                completed_at
            )
            SELECT
                u.raw_grant_detail_id,
                NULL,
                'FAILURE'::cleaning_result_outcome,
                u.last_error_code,
                'PHASE_5',
                jsonb_build_array(
                    jsonb_build_object(
                        'error_code', u.last_error_code,
                        'message', u.last_error_message
                    )
                ),
                '[]'::jsonb,
                NOW()
            FROM updated_ocs u
            ON CONFLICT (raw_grant_detail_id) DO NOTHING
            """,
            operation_id,
            ERR_CLEANING_MAX_RETRIES_EXCEEDED,
            "Record exhausted max_retries after lease expiration",
        )

    async def renew_lease(
        self,
        raw_grant_detail_id: UUID,
        claim_token: UUID,
        fencing_version: int,
        lease_seconds: int,
    ) -> bool:
        """Atomically renew an active worker lease using fencing CAS."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    UPDATE opportunity_cleaning_states
                    SET lease_expires_at = NOW() + ($4 * INTERVAL '1 second'),
                        heartbeat_at = NOW(),
                        updated_at = NOW()
                    WHERE raw_grant_detail_id = $1
                      AND processing_status = 'PROCESSING'::cleaning_processing_status
                      AND claim_token = $2
                      AND fencing_version = $3
                      AND lease_expires_at > NOW()
                    RETURNING id
                    """,
                    raw_grant_detail_id,
                    claim_token,
                    fencing_version,
                    lease_seconds,
                )
            return row is not None
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="HEARTBEAT") from exc

    async def _verify_fencing_claim(
        self,
        conn: asyncpg.Connection,
        raw_grant_detail_id: UUID,
        claim_token: UUID,
        fencing_version: int,
    ) -> None:
        state_row = await conn.fetchrow(
            """
            SELECT
                claim_token,
                fencing_version,
                processing_status,
                (lease_expires_at > NOW()) AS lease_valid
            FROM opportunity_cleaning_states
            WHERE raw_grant_detail_id = $1
            FOR UPDATE
            """,
            raw_grant_detail_id,
        )
        if (
            state_row is None
            or state_row["processing_status"] != "PROCESSING"
            or state_row["claim_token"] != claim_token
            or state_row["fencing_version"] != fencing_version
            or not state_row["lease_valid"]
        ):
            raise CleaningClaimLostError(
                details={
                    "raw_grant_detail_id": str(raw_grant_detail_id),
                    "fencing_version": fencing_version,
                }
            )

    async def finalize_opportunity_atomic(
        self,
        cmd: FinalizeOpportunityCommand,
    ) -> FinalizationReceipt:
        """Atomically persist cleaned opportunity, junction rows, and result."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await self._verify_fencing_claim(
                        conn,
                        cmd.raw_grant_detail_id,
                        cmd.claim_token,
                        cmd.fencing_version,
                    )

                    existing_result = await conn.fetchrow(
                        """
                        SELECT outcome, completed_opportunity_id
                        FROM cleaning_results
                        WHERE raw_grant_detail_id = $1
                        """,
                        cmd.raw_grant_detail_id,
                    )
                    if existing_result is not None:
                        existing_outcome = CleaningResultOutcome(
                            existing_result["outcome"]
                        )
                        target_status = (
                            "FAILED"
                            if existing_outcome == CleaningResultOutcome.FAILURE
                            else "COMPLETED"
                        )
                        await conn.execute(
                            """
                            UPDATE opportunity_cleaning_states
                            SET processing_status = $2::cleaning_processing_status,
                                claim_token = NULL,
                                lease_expires_at = NULL,
                                completed_at = COALESCE(completed_at, NOW()),
                                updated_at = NOW()
                            WHERE raw_grant_detail_id = $1
                            """,
                            cmd.raw_grant_detail_id,
                            target_status,
                        )
                        return FinalizationReceipt(
                            raw_grant_detail_id=cmd.raw_grant_detail_id,
                            outcome=existing_outcome,
                            opportunity_id=existing_result["completed_opportunity_id"],
                            already_finalized=True,
                        )

                    existing_opp = await conn.fetchrow(
                        """
                        SELECT id, is_human_reviewed
                        FROM opportunities
                        WHERE raw_grant_detail_id = $1
                        FOR UPDATE
                        """,
                        cmd.raw_grant_detail_id,
                    )
                    if existing_opp is not None and existing_opp["is_human_reviewed"]:
                        raise CleaningReviewedRecordError(
                            details={
                                "raw_grant_detail_id": str(cmd.raw_grant_detail_id)
                            }
                        )

                    draft = cmd.bundle.matched_draft
                    required_languages_json = (
                        json.dumps(draft.required_languages)
                        if draft.required_languages is not None
                        else None
                    )
                    required_tests_json = (
                        json.dumps(draft.required_tests)
                        if draft.required_tests is not None
                        else None
                    )
                    opportunity_fields = (
                        cmd.source_id,
                        cmd.metadata.opportunity_group_id,
                        draft.language_id,
                        draft.provider_institution_id,
                        draft.opportunity_type_id,
                        draft.title,
                        draft.description,
                        draft.eligibility_text,
                        draft.application_url,
                        draft.source_url,
                        draft.funding_amount,
                        draft.funding_currency_code,
                        draft.funding_description,
                        draft.deadline,
                        draft.is_remote,
                        cmd.bundle.cleaning_status.value,
                        cmd.bundle.content_hash,
                        draft.min_gpa_raw,
                        draft.min_gpa_scale,
                        draft.min_gpa_normalized,
                        draft.gpa_is_strict,
                        draft.min_age,
                        draft.max_age,
                        draft.allowed_gender,
                        draft.country_scope_type,
                        draft.requires_completed_degree,
                        draft.min_experience_months,
                        required_languages_json,
                        required_tests_json,
                        draft.funding_type,
                        list(draft.benefits),
                    )
                    if existing_opp is not None:
                        opportunity_id = existing_opp["id"]
                        await conn.execute(
                            """
                            UPDATE opportunities
                            SET source_id = $2,
                                opportunity_group_id = $3,
                                language_id = $4,
                                provider_institution_id = $5,
                                opportunity_type_id = $6,
                                title = $7,
                                description = $8,
                                eligibility_text = $9,
                                application_url = $10,
                                source_url = $11,
                                funding_amount = $12,
                                funding_currency_code = $13,
                                funding_description = $14,
                                deadline = $15,
                                is_remote = $16,
                                cleaning_status = $17::opportunity_cleaning_status,
                                content_hash = $18,
                                min_gpa_raw = $19,
                                min_gpa_scale = $20::"GpaScale",
                                min_gpa_normalized = $21,
                                gpa_is_strict = $22,
                                min_age = $23,
                                max_age = $24,
                                allowed_gender = $25::"Gender",
                                country_scope_type = $26::country_scope_type,
                                requires_completed_degree = $27,
                                min_experience_months = $28,
                                required_languages = $29::jsonb,
                                required_tests = $30::jsonb,
                                funding_type = $31::funding_type,
                                benefits = $32::text[],
                                updated_at = NOW()
                            WHERE id = $1
                            """,
                            opportunity_id,
                            *opportunity_fields,
                        )
                        await self._delete_junction_rows(
                            conn,
                            opportunity_id=opportunity_id,
                        )
                    else:
                        opportunity_id = await conn.fetchval(
                            """
                            INSERT INTO opportunities (
                                raw_grant_detail_id,
                                source_id,
                                opportunity_group_id,
                                language_id,
                                provider_institution_id,
                                opportunity_type_id,
                                title,
                                description,
                                eligibility_text,
                                application_url,
                                source_url,
                                funding_amount,
                                funding_currency_code,
                                funding_description,
                                deadline,
                                is_remote,
                                cleaning_status,
                                content_hash,
                                min_gpa_raw,
                                min_gpa_scale,
                                min_gpa_normalized,
                                gpa_is_strict,
                                min_age,
                                max_age,
                                allowed_gender,
                                country_scope_type,
                                requires_completed_degree,
                                min_experience_months,
                                required_languages,
                                required_tests,
                                funding_type,
                                benefits
                            )
                            VALUES (
                                $1, $2, $3, $4, $5, $6,
                                $7, $8, $9, $10, $11,
                                $12, $13, $14, $15, $16,
                                $17::opportunity_cleaning_status, $18,
                                $19, $20::"GpaScale", $21, $22,
                                $23, $24, $25::"Gender", $26::country_scope_type,
                                $27, $28, $29::jsonb, $30::jsonb,
                                $31::funding_type, $32::text[]
                            )
                            RETURNING id
                            """,
                            cmd.raw_grant_detail_id,
                            *opportunity_fields,
                        )

                    await self._insert_junction_rows(
                        conn,
                        opportunity_id=opportunity_id,
                        country_ids=draft.eligible_country_ids,
                        city_ids=draft.study_location_ids,
                        education_level_ids=draft.education_level_ids,
                        major_ids=draft.major_ids,
                        special_status_ids=draft.special_status_ids,
                    )

                    diagnostics_json = json.dumps(
                        [d.model_dump(mode="json") for d in cmd.bundle.diagnostics]
                    )
                    classification_diag_json = json.dumps(
                        [
                            d.model_dump(mode="json")
                            for d in cmd.classification_diagnostics
                        ]
                    )
                    input_classification_value = (
                        cmd.input_classification.value
                        if cmd.input_classification is not None
                        else None
                    )
                    outcome_value = cmd.bundle.cleaning_status.value
                    await conn.execute(
                        """
                        INSERT INTO cleaning_results (
                            raw_grant_detail_id,
                            completed_opportunity_id,
                            outcome,
                            input_contract_version,
                            diagnostics,
                            completed_at
                        )
                        VALUES (
                            $1,
                            $2,
                            $3::cleaning_result_outcome,
                            $4,
                            $5::jsonb,
                            NOW()
                        )
                        """,
                        cmd.raw_grant_detail_id,
                        opportunity_id,
                        outcome_value,
                        cmd.input_contract_version,
                        diagnostics_json,
                    )

                    await conn.execute(
                        """
                        UPDATE opportunity_cleaning_states
                        SET processing_status = 'COMPLETED'::cleaning_processing_status,
                            input_classification = COALESCE($2::input_classification, input_classification),
                            missing_fields = $3::text[],
                            classification_diagnostics = $4::jsonb,
                            assessed_at = COALESCE($5, assessed_at),
                            claim_token = NULL,
                            lease_expires_at = NULL,
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE raw_grant_detail_id = $1
                        """,
                        cmd.raw_grant_detail_id,
                        input_classification_value,
                        cmd.missing_fields,
                        classification_diag_json,
                        cmd.assessed_at,
                    )

                    return FinalizationReceipt(
                        raw_grant_detail_id=cmd.raw_grant_detail_id,
                        outcome=CleaningResultOutcome(outcome_value),
                        opportunity_id=opportunity_id,
                        already_finalized=False,
                    )
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_5") from exc

    async def _delete_junction_rows(
        self,
        conn: asyncpg.Connection,
        *,
        opportunity_id: UUID,
    ) -> None:
        """Delete existing junction rows for an opportunity before re-inserting."""
        for table_name in (
            "opportunity_countries",
            "opportunity_cities",
            "opportunity_education_levels",
            "opportunity_majors",
            "opportunity_special_statuses",
        ):
            await conn.execute(
                f"DELETE FROM {table_name} WHERE opportunity_id = $1",
                opportunity_id,
            )

    async def _insert_junction_rows(
        self,
        conn: asyncpg.Connection,
        *,
        opportunity_id: UUID,
        country_ids: list[UUID],
        city_ids: list[UUID],
        education_level_ids: list[UUID],
        major_ids: list[UUID],
        special_status_ids: list[UUID],
    ) -> None:
        junction_specs: list[tuple[str, str, list[UUID]]] = [
            ("opportunity_countries", "country_id", country_ids),
            ("opportunity_cities", "city_id", city_ids),
            (
                "opportunity_education_levels",
                "education_level_id",
                education_level_ids,
            ),
            ("opportunity_majors", "major_id", major_ids),
            (
                "opportunity_special_statuses",
                "special_status_id",
                special_status_ids,
            ),
        ]
        for table_name, fk_column, raw_ids in junction_specs:
            unique_ids = _dedupe_uuids(raw_ids)
            if not unique_ids:
                continue
            await conn.execute(
                f"""
                INSERT INTO {table_name} (opportunity_id, {fk_column})
                SELECT $1, unnest($2::uuid[])
                ON CONFLICT DO NOTHING
                """,
                opportunity_id,
                unique_ids,
            )

    async def finalize_failure_atomic(
        self,
        cmd: FinalizeFailureCommand,
    ) -> FinalizationReceipt:
        """Atomically record a terminal FAILURE in cleaning_results and state."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await self._verify_fencing_claim(
                        conn,
                        cmd.raw_grant_detail_id,
                        cmd.claim_token,
                        cmd.fencing_version,
                    )

                    existing_result = await conn.fetchrow(
                        """
                        SELECT outcome, completed_opportunity_id
                        FROM cleaning_results
                        WHERE raw_grant_detail_id = $1
                        """,
                        cmd.raw_grant_detail_id,
                    )
                    if existing_result is not None:
                        existing_outcome = CleaningResultOutcome(
                            existing_result["outcome"]
                        )
                        target_status = (
                            "FAILED"
                            if existing_outcome == CleaningResultOutcome.FAILURE
                            else "COMPLETED"
                        )
                        await conn.execute(
                            """
                            UPDATE opportunity_cleaning_states
                            SET processing_status = $2::cleaning_processing_status,
                                claim_token = NULL,
                                lease_expires_at = NULL,
                                completed_at = COALESCE(completed_at, NOW()),
                                updated_at = NOW()
                            WHERE raw_grant_detail_id = $1
                            """,
                            cmd.raw_grant_detail_id,
                            target_status,
                        )
                        return FinalizationReceipt(
                            raw_grant_detail_id=cmd.raw_grant_detail_id,
                            outcome=existing_outcome,
                            opportunity_id=existing_result["completed_opportunity_id"],
                            already_finalized=True,
                        )

                    diagnostics_json = json.dumps(
                        [d.model_dump(mode="json") for d in cmd.diagnostics]
                    )
                    error_reasons_json = json.dumps(
                        [
                            {
                                "error_code": cmd.error_code,
                                "message": cmd.error_message,
                            }
                        ]
                    )
                    classification_diag_json = json.dumps(
                        [
                            d.model_dump(mode="json")
                            for d in cmd.classification_diagnostics
                        ]
                    )
                    await conn.execute(
                        """
                        INSERT INTO cleaning_results (
                            raw_grant_detail_id,
                            completed_opportunity_id,
                            outcome,
                            failure_code,
                            failure_stage,
                            input_contract_version,
                            error_reasons,
                            diagnostics,
                            completed_at
                        )
                        VALUES (
                            $1,
                            NULL,
                            'FAILURE'::cleaning_result_outcome,
                            $2,
                            $3,
                            $4,
                            $5::jsonb,
                            $6::jsonb,
                            NOW()
                        )
                        """,
                        cmd.raw_grant_detail_id,
                        cmd.error_code[:64],
                        cmd.failure_stage[:32] if cmd.failure_stage else None,
                        cmd.input_contract_version,
                        error_reasons_json,
                        diagnostics_json,
                    )

                    await conn.execute(
                        """
                        UPDATE opportunity_cleaning_states
                        SET processing_status = 'FAILED'::cleaning_processing_status,
                            input_classification = $2::input_classification,
                            missing_fields = $3::text[],
                            classification_diagnostics = $4::jsonb,
                            assessed_at = COALESCE($5, assessed_at),
                            last_error_code = $6,
                            last_error_message = $7,
                            claim_token = NULL,
                            lease_expires_at = NULL,
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE raw_grant_detail_id = $1
                        """,
                        cmd.raw_grant_detail_id,
                        cmd.input_classification.value,
                        cmd.missing_fields,
                        classification_diag_json,
                        cmd.assessed_at,
                        cmd.error_code[:64],
                        cmd.error_message[:512],
                    )

                    return FinalizationReceipt(
                        raw_grant_detail_id=cmd.raw_grant_detail_id,
                        outcome=CleaningResultOutcome.FAILURE,
                        opportunity_id=None,
                        already_finalized=False,
                    )
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_5") from exc

    async def find_existing_result(
        self,
        raw_grant_detail_id: UUID,
    ) -> ExistingResultSummary | None:
        """Look up an already-committed terminal cleaning result."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT
                        raw_grant_detail_id,
                        outcome,
                        completed_opportunity_id,
                        completed_at
                    FROM cleaning_results
                    WHERE raw_grant_detail_id = $1
                    """,
                    raw_grant_detail_id,
                )
            if row is None:
                return None
            return ExistingResultSummary(
                raw_grant_detail_id=row["raw_grant_detail_id"],
                outcome=CleaningResultOutcome(row["outcome"]),
                opportunity_id=row["completed_opportunity_id"],
                finalized_at=row["completed_at"],
            )
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_5") from exc

    async def get_operation_progress(
        self,
        operation_id: UUID,
    ) -> OperationCleaningProgress:
        """Aggregate cleaning outcome counts for a scrape operation."""
        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT
                        COUNT(rgd.id)::int AS total_raw_records,
                        COUNT(cr.id) FILTER (WHERE cr.outcome = 'COMPLETE')::int AS complete_count,
                        COUNT(cr.id) FILTER (WHERE cr.outcome = 'INCOMPLETE')::int AS incomplete_count,
                        COUNT(cr.id) FILTER (WHERE cr.outcome = 'FAILURE')::int AS failure_count,
                        COUNT(rgd.id) FILTER (WHERE cr.id IS NULL)::int AS pending_or_processing_count
                    FROM raw_grant_details rgd
                    LEFT JOIN cleaning_results cr
                      ON cr.raw_grant_detail_id = rgd.id
                    WHERE rgd.operation_id = $1
                    """,
                    operation_id,
                )
            return OperationCleaningProgress(
                operation_id=operation_id,
                total_raw_records=row["total_raw_records"] if row else 0,
                complete_count=row["complete_count"] if row else 0,
                incomplete_count=row["incomplete_count"] if row else 0,
                failure_count=row["failure_count"] if row else 0,
                pending_or_processing_count=(
                    row["pending_or_processing_count"] if row else 0
                ),
            )
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="PHASE_5") from exc

    async def find_unprocessed_or_stalled_operations(
        self,
        grace_period_seconds: int,
        limit: int,
    ) -> list[UUID]:
        """Find completed/partial operations eligible for reconciliation sweep."""
        if limit <= 0:
            return []

        pool = await self._ensure_pool()
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT so.id
                    FROM scrape_operations so
                    WHERE so.status IN ('completed', 'partial')
                      AND so.completed_at IS NOT NULL
                      AND so.completed_at <= NOW() - ($1 * INTERVAL '1 second')
                      AND EXISTS (
                          SELECT 1
                          FROM raw_grant_details rgd
                          LEFT JOIN cleaning_results cr
                            ON cr.raw_grant_detail_id = rgd.id
                          LEFT JOIN opportunity_cleaning_states ocs
                            ON ocs.raw_grant_detail_id = rgd.id
                          WHERE rgd.operation_id = so.id
                            AND cr.id IS NULL
                            AND (
                                ocs.id IS NULL
                                OR (
                                    ocs.processing_status = 'PENDING'::cleaning_processing_status
                                    AND ocs.retry_count < ocs.max_retries
                                )
                                OR (
                                    ocs.processing_status = 'PROCESSING'::cleaning_processing_status
                                    AND ocs.lease_expires_at < NOW()
                                )
                            )
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM raw_grant_details rgd_active
                          JOIN opportunity_cleaning_states ocs_active
                            ON ocs_active.raw_grant_detail_id = rgd_active.id
                          WHERE rgd_active.operation_id = so.id
                            AND ocs_active.processing_status = 'PROCESSING'::cleaning_processing_status
                            AND ocs_active.lease_expires_at > NOW()
                      )
                    ORDER BY so.completed_at ASC
                    LIMIT $2
                    """,
                    grace_period_seconds,
                    limit,
                )
            return [row["id"] for row in rows]
        except CleaningError:
            raise
        except Exception as exc:
            raise _translate_db_error(exc, phase="RECONCILIATION") from exc
