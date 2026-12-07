"""In-memory circuit breaker protecting the cleaning pipeline from DB outages."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from src.modules.cleaning.exceptions import CleaningCircuitOpenError
from src.modules.cleaning.models import CircuitState

_DEFAULT_FAILURE_THRESHOLD = 3
_DEFAULT_RECOVERY_TIMEOUT_SECONDS = 30


class CircuitBreakerService:
    """Three-state (CLOSED, OPEN, HALF_OPEN) circuit breaker with injectable clock."""

    def __init__(
        self,
        failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
        recovery_timeout_seconds: int = _DEFAULT_RECOVERY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if recovery_timeout_seconds < 0:
            raise ValueError("recovery_timeout_seconds must be >= 0")
        self._failure_threshold = failure_threshold
        self._recovery_timeout_seconds = recovery_timeout_seconds
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._state: CircuitState = CircuitState.CLOSED
        self._failure_count: int = 0
        self._opened_at: datetime | None = None

    @property
    def state(self) -> CircuitState:
        """Current circuit breaker state."""
        return self._state

    @property
    def failure_count(self) -> int:
        """Consecutive recorded failures since last reset."""
        return self._failure_count

    def is_open(self) -> bool:
        """Return True if circuit is OPEN and recovery timeout has not elapsed."""
        if self._state != CircuitState.OPEN:
            return False
        if self._opened_at is None:
            return True
        elapsed = self._clock() - self._opened_at
        return elapsed < timedelta(seconds=self._recovery_timeout_seconds)

    async def ensure_ready(
        self,
        readiness_fn: Callable[[], Awaitable[bool]] | Callable[[], bool],
    ) -> None:
        """Gate execution via readiness_fn, managing OPEN -> HALF_OPEN -> CLOSED."""
        if self._state == CircuitState.OPEN:
            if self.is_open():
                raise CleaningCircuitOpenError(
                    "Database unavailable; cleaning circuit breaker is open"
                )
            self._state = CircuitState.HALF_OPEN

        try:
            raw_result = readiness_fn()
            ready = await raw_result if inspect.isawaitable(raw_result) else raw_result
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self.record_failure(err)
            raise CleaningCircuitOpenError(
                f"Database readiness probe failed: {err}"
            ) from err

        if ready:
            self.record_success()
            return

        self.record_failure(CleaningCircuitOpenError("Readiness probe returned False"))
        raise CleaningCircuitOpenError(
            "Database readiness probe returned False; circuit breaker opened"
        )

    def record_success(self) -> None:
        """Reset failure counter and close the circuit."""
        self._failure_count = 0
        self._opened_at = None
        self._state = CircuitState.CLOSED

    def record_failure(self, error: Exception) -> None:
        """Record a failure and open the circuit when threshold or HALF_OPEN is hit."""
        _ = error
        self._failure_count += 1
        if (
            self._state == CircuitState.HALF_OPEN
            or self._failure_count >= self._failure_threshold
        ):
            self._state = CircuitState.OPEN
            self._opened_at = self._clock()
