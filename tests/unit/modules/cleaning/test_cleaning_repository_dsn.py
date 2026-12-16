"""Unit tests for CleaningRepository asyncpg DSN sanitization."""

from __future__ import annotations

from typing import Any

import pytest

from src.modules.core.database.repositories import cleaning_repository
from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
    _sanitize_asyncpg_dsn,
)


@pytest.mark.parametrize(
    ("raw_dsn", "expected_dsn"),
    [
        (
            "postgresql://user:pass@localhost:5432/afaq_db?schema=public",
            "postgresql://user:pass@localhost:5432/afaq_db",
        ),
        (
            "postgresql://user:pass@localhost:5432/afaq_db?schema=public&sslmode=require",
            "postgresql://user:pass@localhost:5432/afaq_db?sslmode=require",
        ),
        (
            "postgresql://user:pass@localhost:5432/afaq_db?sslmode=verify-full&schema=public&application_name=afaq",
            "postgresql://user:pass@localhost:5432/afaq_db?sslmode=verify-full&application_name=afaq",
        ),
        (
            "postgresql://user:pass@localhost:5432/afaq_db?sslmode=disable",
            "postgresql://user:pass@localhost:5432/afaq_db?sslmode=disable",
        ),
        (
            "postgresql://user:pass@localhost:5432/afaq_db",
            "postgresql://user:pass@localhost:5432/afaq_db",
        ),
        (
            "postgresql://user:pass@localhost:5432/afaq_db?schema=public&connection_limit=10&pool_timeout=30&pgbouncer=true&statement_cache_size=0&pool_min_size=2",
            "postgresql://user:pass@localhost:5432/afaq_db",
        ),
        (
            "postgresql://user:pass@localhost:5432/afaq_db?connection_limit=20&sslmode=require&pool_timeout=15&pgbouncer=true&application_name=afaq-ai&connect_timeout=10&ssl=prefer",
            "postgresql://user:pass@localhost:5432/afaq_db?sslmode=require&application_name=afaq-ai&connect_timeout=10&ssl=prefer",
        ),
        (
            "postgresql://user:pass@localhost:5432/afaq_db?SCHEMA=public&Connection_Limit=5&PgBouncer=true&sslmode=require",
            "postgresql://user:pass@localhost:5432/afaq_db?sslmode=require",
        ),
    ],
)
def test_sanitize_asyncpg_dsn_strips_prisma_params_and_preserves_pg_params(
    raw_dsn: str,
    expected_dsn: str,
) -> None:
    assert _sanitize_asyncpg_dsn(raw_dsn) == expected_dsn


@pytest.mark.asyncio
async def test_connect_passes_sanitized_dsn_to_asyncpg_create_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    fake_pool = object()

    async def fake_create_pool(
        *,
        dsn: str,
        min_size: int,
        max_size: int,
    ) -> object:
        captured["dsn"] = dsn
        captured["min_size"] = min_size
        captured["max_size"] = max_size
        return fake_pool

    monkeypatch.setattr(cleaning_repository.asyncpg, "create_pool", fake_create_pool)

    repo = CleaningRepository(
        dsn="postgresql://afaq_ai_app:pw@db.example.internal:5432/afaq?schema=public&connection_limit=10&pool_timeout=20&pgbouncer=true&sslmode=require"
    )
    await repo.connect()

    assert (
        captured["dsn"]
        == "postgresql://afaq_ai_app:pw@db.example.internal:5432/afaq?sslmode=require"
    )
    assert captured["min_size"] == 1
    assert captured["max_size"] == 10
    assert repo._pool is fake_pool
