"""Unit tests for CleaningRepository advisory-lock cancellation cleanup."""

import asyncio
from typing import Any
from uuid import uuid4

import pytest

from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
)


class _FakeConn:
    """Minimal fake asyncpg connection for advisory-lock tests."""

    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome

    async def fetchval(self, query: str, *args: Any) -> Any:
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class _FakePool:
    """Minimal fake asyncpg pool tracking acquired and released connections."""

    def __init__(self, conns: list[_FakeConn]) -> None:
        self._conns = list(conns)
        self.released: list[_FakeConn] = []

    async def acquire(self) -> _FakeConn:
        return self._conns.pop(0)

    async def release(self, conn: _FakeConn) -> None:
        self.released.append(conn)


@pytest.mark.asyncio
async def test_sweep_lock_releases_conn_and_clears_pending_on_cancelled_error() -> None:
    """CancelledError during sweep lock fetchval propagates, releases conn, and clears pending."""
    cancelled_conn = _FakeConn(asyncio.CancelledError())
    success_conn = _FakeConn(True)
    pool = _FakePool([cancelled_conn, success_conn])
    repo = CleaningRepository(pool=pool)  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        await repo.try_acquire_reconciliation_sweep_lock()

    assert pool.released == [cancelled_conn]
    assert await repo.try_acquire_reconciliation_sweep_lock() is True


@pytest.mark.asyncio
async def test_operation_lock_releases_conn_and_clears_pending_on_cancelled_error() -> (
    None
):
    """CancelledError during operation lock fetchval propagates, releases conn, and clears pending."""
    op_id = uuid4()
    cancelled_conn = _FakeConn(asyncio.CancelledError())
    success_conn = _FakeConn(True)
    pool = _FakePool([cancelled_conn, success_conn])
    repo = CleaningRepository(pool=pool)  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        await repo.try_acquire_operation_lock(op_id)

    assert pool.released == [cancelled_conn]
    assert await repo.try_acquire_operation_lock(op_id) is True
