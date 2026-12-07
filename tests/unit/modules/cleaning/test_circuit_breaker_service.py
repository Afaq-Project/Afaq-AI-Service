"""Unit tests for CircuitBreakerService (UT-15)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from src.modules.cleaning.exceptions import CleaningCircuitOpenError
from src.modules.cleaning.models import CircuitState
from src.modules.cleaning.services.circuit_breaker_service import CircuitBreakerService


class _FakeClock:
    def __init__(self, initial: datetime | None = None) -> None:
        self.now = initial or datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class TestCircuitBreakerService:
    """Deterministic in-memory tests for CircuitBreakerService (UT-15)."""

    async def test_ut15_closed_to_open_to_half_open_to_closed_via_clock(self) -> None:
        clock = _FakeClock()
        breaker = CircuitBreakerService(
            failure_threshold=2,
            recovery_timeout_seconds=30,
            clock=clock,
        )

        assert breaker.state == CircuitState.CLOSED
        assert breaker.is_open() is False

        async def fail_probe() -> bool:
            return False

        with pytest.raises(CleaningCircuitOpenError):
            await breaker.ensure_ready(fail_probe)
        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 1

        with pytest.raises(CleaningCircuitOpenError):
            await breaker.ensure_ready(fail_probe)
        assert breaker.state == CircuitState.OPEN
        assert breaker.failure_count == 2
        assert breaker.is_open() is True

        probe_called = False

        async def guarded_probe() -> bool:
            nonlocal probe_called
            probe_called = True
            return True

        with pytest.raises(CleaningCircuitOpenError):
            await breaker.ensure_ready(guarded_probe)
        assert probe_called is False

        clock.advance(29)
        assert breaker.is_open() is True

        clock.advance(1)
        assert breaker.is_open() is False

        await breaker.ensure_ready(guarded_probe)
        assert probe_called is True
        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 0
        assert breaker.is_open() is False

    async def test_ut15_half_open_failure_reopens_circuit_immediately(self) -> None:
        clock = _FakeClock()
        breaker = CircuitBreakerService(
            failure_threshold=1,
            recovery_timeout_seconds=15,
            clock=clock,
        )

        def raising_probe() -> bool:
            raise ConnectionError("db connection lost")

        with pytest.raises(CleaningCircuitOpenError):
            await breaker.ensure_ready(raising_probe)
        assert breaker.state == CircuitState.OPEN

        clock.advance(15)
        assert breaker.is_open() is False

        with pytest.raises(CleaningCircuitOpenError):
            await breaker.ensure_ready(raising_probe)
        assert breaker.state == CircuitState.OPEN
        assert breaker.is_open() is True

        clock.advance(10)
        assert breaker.is_open() is True

    async def test_ut15_cancelled_error_is_propagated_without_wrapping(self) -> None:
        breaker = CircuitBreakerService(clock=_FakeClock())

        async def cancelled_probe() -> bool:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await breaker.ensure_ready(cancelled_probe)

        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 0
