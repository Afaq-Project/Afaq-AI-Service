"""Unit tests for CleaningRepository v1.1 snapshot loading and atomic persistence."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from src.modules.cleaning.models import (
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


class _RecordingConn:
    def __init__(
        self,
        *,
        fetch_responses: dict[str, list[dict[str, Any]]] | None = None,
        existing_opp: dict[str, Any] | None = None,
    ) -> None:
        self.fetch_responses = fetch_responses or {}
        self.existing_opp = existing_opp
        self.fetch_queries: list[str] = []
        self.execute_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fetchval_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.new_opp_id = uuid4()
        self.claim_token = None
        self.fencing_version = 1

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        _ = args
        self.fetch_queries.append(query)
        for table, rows in self.fetch_responses.items():
            if f"FROM {table}" in query:
                return rows
        return []

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        _ = args
        if "FROM opportunity_cleaning_states" in query:
            return {
                "claim_token": self.claim_token,
                "fencing_version": self.fencing_version,
                "processing_status": "PROCESSING",
                "lease_valid": True,
            }
        if "FROM cleaning_results" in query:
            return None
        if "FROM opportunities" in query:
            return self.existing_opp
        return None

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.fetchval_calls.append((query, args))
        return self.new_opp_id

    async def execute(self, query: str, *args: Any) -> str:
        self.execute_calls.append((query, args))
        return "OK"


class _RecordingPool:
    def __init__(self, conn: _RecordingConn) -> None:
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


def _build_command(
    *,
    raw_id: Any,
    claim_token: Any,
    required_languages: list[dict[str, Any]] | None,
    required_tests: list[dict[str, Any]] | None,
) -> FinalizeOpportunityCommand:
    op_id = uuid4()
    source_id = uuid4()
    draft = MatchedOpportunityDraft(
        title="Afaq V1.1 Scholarship",
        description="Structured requirements test scholarship.",
        eligibility_text="Display only text.",
        application_url="https://apply.example.edu/form",
        source_url="https://portal.example.org/grants/v11",
        deadline=datetime(2027, 6, 1, 12, 0, tzinfo=UTC),
        min_gpa_raw=Decimal("3.50"),
        min_gpa_scale="OUT_OF_4",
        min_gpa_normalized=Decimal("87.50"),
        gpa_is_strict=False,
        min_age=18,
        max_age=30,
        allowed_gender="FEMALE",
        country_scope_type="NATIONALITY_ONLY",
        requires_completed_degree=True,
        min_experience_months=24,
        required_languages=required_languages,
        required_tests=required_tests,
        funding_type="FULL",
        benefits=["STIPEND", "TUITION"],
    )
    bundle = ValidatedOpportunityBundle(
        cleaning_status=OpportunityCleaningStatus.COMPLETE,
        content_hash="b" * 64,
        matched_draft=draft,
    )
    return FinalizeOpportunityCommand(
        raw_grant_detail_id=raw_id,
        operation_id=op_id,
        source_id=source_id,
        claim_token=claim_token,
        fencing_version=1,
        bundle=bundle,
        metadata=RawRecordMetadata(
            raw_grant_detail_id=raw_id,
            operation_id=op_id,
            source_id=source_id,
            source_url="https://portal.example.org/grants/v11",
            final_application_url="https://apply.example.edu/form",
            link_verification_status="valid",
        ),
        input_contract_version="1.1",
        input_classification=InputClassification.COMPLETE,
    )


@pytest.mark.asyncio
async def test_load_reference_snapshot_loads_tests_and_proficiency_levels() -> None:
    ielts_id = uuid4()
    adv_id = uuid4()
    conn = _RecordingConn(
        fetch_responses={
            "standardized_tests": [
                {
                    "id": ielts_id,
                    "name_en": "IELTS",
                    "name_ar": "آيلتس",
                    "min_score": Decimal("0"),
                    "max_score": Decimal("9"),
                    "score_step": Decimal("0.5"),
                }
            ],
            "proficiency_levels": [
                {
                    "id": adv_id,
                    "name_en": "Advanced",
                    "name_ar": "متقدم",
                    "sort_order": 3,
                }
            ],
        }
    )
    repo = CleaningRepository(pool=_RecordingPool(conn))  # type: ignore[arg-type]

    snapshot = await repo.load_reference_snapshot()

    assert len(snapshot.standardized_tests) == 1
    assert snapshot.standardized_tests[0]["id"] == ielts_id
    assert len(snapshot.proficiency_levels) == 1
    assert snapshot.proficiency_levels[0]["id"] == adv_id
    assert any("FROM standardized_tests" in q for q in conn.fetch_queries)
    assert any("FROM proficiency_levels" in q for q in conn.fetch_queries)


@pytest.mark.asyncio
async def test_finalize_opportunity_atomic_insert_persists_all_v1_1_columns() -> None:
    raw_id = uuid4()
    claim_token = uuid4()
    lang_items = [
        {
            "language_id": str(uuid4()),
            "min_proficiency_level_id": str(uuid4()),
            "is_mandatory": True,
        }
    ]
    test_items = [
        {
            "test_id": str(uuid4()),
            "min_score": 6.5,
            "alternative_group": 1,
            "is_mandatory": True,
        }
    ]
    conn = _RecordingConn(existing_opp=None)
    conn.claim_token = claim_token
    repo = CleaningRepository(pool=_RecordingPool(conn))  # type: ignore[arg-type]

    cmd = _build_command(
        raw_id=raw_id,
        claim_token=claim_token,
        required_languages=lang_items,
        required_tests=test_items,
    )
    receipt = await repo.finalize_opportunity_atomic(cmd)

    assert receipt.already_finalized is False
    assert len(conn.fetchval_calls) == 1
    insert_sql, args = conn.fetchval_calls[0]
    assert "min_gpa_raw" in insert_sql
    assert '::"GpaScale"' in insert_sql
    assert '::"Gender"' in insert_sql
    assert "::country_scope_type" in insert_sql
    assert "::funding_type" in insert_sql
    assert "::jsonb" in insert_sql
    assert "::text[]" in insert_sql
    assert len(args) == 32
    assert args[18:] == (
        Decimal("3.50"),
        "OUT_OF_4",
        Decimal("87.50"),
        False,
        18,
        30,
        "FEMALE",
        "NATIONALITY_ONLY",
        True,
        24,
        json.dumps(lang_items),
        json.dumps(test_items),
        "FULL",
        ["STIPEND", "TUITION"],
    )


@pytest.mark.asyncio
async def test_finalize_opportunity_atomic_update_persists_all_v1_1_columns() -> None:
    raw_id = uuid4()
    claim_token = uuid4()
    existing_id = uuid4()
    conn = _RecordingConn(
        existing_opp={"id": existing_id, "is_human_reviewed": False}
    )
    conn.claim_token = claim_token
    repo = CleaningRepository(pool=_RecordingPool(conn))  # type: ignore[arg-type]

    cmd = _build_command(
        raw_id=raw_id,
        claim_token=claim_token,
        required_languages=None,
        required_tests=None,
    )
    receipt = await repo.finalize_opportunity_atomic(cmd)

    assert receipt.opportunity_id == existing_id
    update_sql, args = conn.execute_calls[0]
    assert "UPDATE opportunities" in update_sql
    assert 'min_gpa_scale = $20::"GpaScale"' in update_sql
    assert 'allowed_gender = $25::"Gender"' in update_sql
    assert "country_scope_type = $26::country_scope_type" in update_sql
    assert "funding_type = $31::funding_type" in update_sql
    assert "benefits = $32::text[]" in update_sql
    assert len(args) == 32
    assert args[0] == existing_id
    assert args[28] is None
    assert args[29] is None
    assert args[31] == ["STIPEND", "TUITION"]
