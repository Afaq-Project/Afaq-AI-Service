"""Unit tests for ApiKeyService TTL caching, fail-closed expiry, and last_used_at debouncing."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.modules.core.auth.api_key_auth as api_key_auth_module
from src.modules.core.auth.api_key_auth import ApiKeyService


def _make_mock_db(record: SimpleNamespace | None) -> MagicMock:
    db = MagicMock()
    db.apikey = MagicMock()
    db.apikey.find_unique = AsyncMock(return_value=record)
    db.apikey.update = AsyncMock(return_value=record)
    return db


@pytest.mark.asyncio
async def test_api_key_cache_hit_avoids_repeated_find_unique(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validates repeated requests within TTL hit the in-memory cache instead of querying DB."""
    now_mono = 100.0
    monkeypatch.setattr(api_key_auth_module.time, "monotonic", lambda: now_mono)

    record = SimpleNamespace(
        id="key-1",
        name="partner-a",
        is_active=True,
        expires_at=None,
    )
    db = _make_mock_db(record)
    service = ApiKeyService(
        db,
        cache_maxsize=16,
        cache_ttl_seconds=60.0,
        last_used_update_interval_seconds=300.0,
    )

    first = await service.validate("raw-secret-key")
    second = await service.validate("raw-secret-key")
    await asyncio.sleep(0)

    assert first is not None
    assert second is not None
    assert first.id == "key-1"
    assert second.name == "partner-a"
    db.apikey.find_unique.assert_awaited_once()

    # Once TTL elapses, next validation queries the database again.
    now_mono = 161.0
    third = await service.validate("raw-secret-key")
    await asyncio.sleep(0)

    assert third is not None
    assert db.apikey.find_unique.await_count == 2


@pytest.mark.asyncio
async def test_api_key_cached_entry_rejects_fail_closed_when_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validates a cached key whose expires_at has passed is rejected fail-closed."""
    base_utc = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    current_utc = base_utc
    now_mono = 100.0

    class _FakeDateTime:
        @staticmethod
        def now(_tz: object = None) -> datetime:
            return current_utc

    monkeypatch.setattr(api_key_auth_module, "datetime", _FakeDateTime)
    monkeypatch.setattr(api_key_auth_module.time, "monotonic", lambda: now_mono)

    record = SimpleNamespace(
        id="key-exp",
        name="expiring-partner",
        is_active=True,
        expires_at=base_utc + timedelta(seconds=10),
    )
    db = _make_mock_db(record)
    service = ApiKeyService(
        db,
        cache_ttl_seconds=60.0,
        last_used_update_interval_seconds=300.0,
    )

    valid_res = await service.validate("expiring-raw-key")
    await asyncio.sleep(0)
    assert valid_res is not None
    assert db.apikey.find_unique.await_count == 1

    # Advance wall-clock time past expires_at while monotonic cache TTL is still active.
    current_utc = base_utc + timedelta(seconds=20)
    now_mono = 110.0

    expired_res = await service.validate("expiring-raw-key")
    assert expired_res is None
    # Rejected directly from cached metadata without extra DB read.
    assert db.apikey.find_unique.await_count == 1


@pytest.mark.asyncio
async def test_api_key_last_used_update_is_debounced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validates last_used_at updates are debounced across repeated calls within interval."""
    now_mono = 50.0
    monkeypatch.setattr(api_key_auth_module.time, "monotonic", lambda: now_mono)

    record = SimpleNamespace(
        id="key-debounce",
        name="partner-debounce",
        is_active=True,
        expires_at=None,
    )
    db = _make_mock_db(record)
    service = ApiKeyService(
        db,
        cache_ttl_seconds=60.0,
        last_used_update_interval_seconds=300.0,
    )

    await service.validate("debounce-key")
    await service.validate("debounce-key")
    await service.validate("debounce-key")
    await asyncio.sleep(0)

    assert db.apikey.update.await_count == 1

    # Advance monotonic clock past debounce interval and validate again.
    now_mono = 351.0
    await service.validate("debounce-key")
    await asyncio.sleep(0)

    assert db.apikey.update.await_count == 2
