import asyncio
import hashlib
import logging
import time
import weakref
from collections import OrderedDict
from datetime import UTC, datetime

from prisma import Prisma

from .models import ApiKeyInfo

logger = logging.getLogger(__name__)

DEFAULT_CACHE_MAXSIZE = 1024
DEFAULT_CACHE_TTL_SECONDS = 60.0
DEFAULT_LAST_USED_UPDATE_INTERVAL_SECONDS = 300.0

_LIVE_INSTANCES: weakref.WeakSet["ApiKeyService"] = weakref.WeakSet()


def hash_key(raw_key: str) -> str:
    """Hash a raw API key into a SHA-256 hex digest for lookup and caching."""
    return hashlib.sha256(raw_key.encode()).hexdigest()


def clear_cache() -> None:
    """Clear cached API key state across all live ApiKeyService instances."""
    for instance in list(_LIVE_INSTANCES):
        instance.clear_cache()


class ApiKeyService:
    """Validates API keys against the database with bounded TTL caching."""

    def __init__(
        self,
        db: Prisma,
        *,
        cache_maxsize: int = DEFAULT_CACHE_MAXSIZE,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        last_used_update_interval_seconds: float = (
            DEFAULT_LAST_USED_UPDATE_INTERVAL_SECONDS
        ),
    ) -> None:
        self._db = db
        self._cache_maxsize = cache_maxsize
        self._cache_ttl_seconds = cache_ttl_seconds
        self._last_used_update_interval_seconds = last_used_update_interval_seconds
        self._cache: OrderedDict[str, tuple[ApiKeyInfo, float]] = OrderedDict()
        self._last_used_updated_at: dict[str, float] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()
        _LIVE_INSTANCES.add(self)

    @property
    def db(self) -> Prisma:
        """Return the underlying Prisma client bound to this service."""
        return self._db

    def clear_cache(self) -> None:
        """Clear cached valid API key entries and last-used debounce timestamps."""
        self._cache.clear()
        self._last_used_updated_at.clear()

    @staticmethod
    def _is_active_and_unexpired(
        *,
        name: str,
        is_active: bool,
        expires_at: datetime | None,
        now_utc: datetime,
    ) -> bool:
        if not is_active:
            logger.warning("Inactive API key used: %s", name)
            return False
        if expires_at is not None and expires_at < now_utc:
            logger.warning("Expired API key used: %s", name)
            return False
        return True

    def _store_in_cache(self, key_hash: str, info: ApiKeyInfo, now_mono: float) -> None:
        if self._cache_maxsize <= 0 or self._cache_ttl_seconds <= 0:
            return
        self._cache[key_hash] = (info, now_mono)
        self._cache.move_to_end(key_hash)
        while len(self._cache) > self._cache_maxsize:
            self._cache.popitem(last=False)

    def _maybe_schedule_last_used_update(self, key_id: str, now_mono: float) -> None:
        last_updated = self._last_used_updated_at.get(key_id)
        if (
            last_updated is not None
            and (now_mono - last_updated) < self._last_used_update_interval_seconds
        ):
            return
        self._last_used_updated_at[key_id] = now_mono
        if len(self._last_used_updated_at) > max(self._cache_maxsize * 2, 1):
            cutoff = now_mono - self._last_used_update_interval_seconds
            stale_ids = [
                cached_id
                for cached_id, ts in self._last_used_updated_at.items()
                if ts <= cutoff
            ]
            for cached_id in stale_ids:
                del self._last_used_updated_at[cached_id]
        task = asyncio.create_task(self._update_last_used(key_id))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _update_last_used(self, key_id: str) -> None:
        try:
            await self._db.apikey.update(
                where={"id": key_id},
                data={"last_used_at": datetime.now(UTC)},
            )
        except Exception:
            logger.warning(
                "Failed to update last_used_at for API key %s",
                key_id,
                exc_info=True,
            )

    async def validate(self, raw_key: str) -> ApiKeyInfo | None:
        """Return ApiKeyInfo when the key is valid, active, and unexpired; else None."""
        if not raw_key:
            return None

        key_hash = hash_key(raw_key)
        now_mono = time.monotonic()
        now_utc = datetime.now(UTC)

        cached = self._cache.get(key_hash)
        if cached is not None:
            cached_info, cached_at = cached
            if (now_mono - cached_at) < self._cache_ttl_seconds:
                if not self._is_active_and_unexpired(
                    name=cached_info.name,
                    is_active=cached_info.is_active,
                    expires_at=cached_info.expires_at,
                    now_utc=now_utc,
                ):
                    self._cache.pop(key_hash, None)
                    return None
                self._cache.move_to_end(key_hash)
                self._maybe_schedule_last_used_update(cached_info.id, now_mono)
                return cached_info
            self._cache.pop(key_hash, None)

        record = await self._db.apikey.find_unique(where={"key": key_hash})

        if record is None:
            return None

        now_utc = datetime.now(UTC)
        if not self._is_active_and_unexpired(
            name=record.name,
            is_active=record.is_active,
            expires_at=record.expires_at,
            now_utc=now_utc,
        ):
            return None

        info = ApiKeyInfo(
            id=record.id,
            name=record.name,
            is_active=record.is_active,
            expires_at=record.expires_at,
        )
        now_mono = time.monotonic()
        self._store_in_cache(key_hash, info, now_mono)
        self._maybe_schedule_last_used_update(info.id, now_mono)
        return info
