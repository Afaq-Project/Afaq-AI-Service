"""Unit tests for Phase 5 scraping completion hook (T-5.3) and FastAPI lifespan wiring (T-5.4)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI

import src.main as main_module
from src.modules.cleaning.models import (
    CleaningTriggerProtocol,
    OperationCleaningSummary,
    TriggerSource,
)
from src.modules.core.config.settings import Settings
from src.modules.scraping.models import OperationStatus
from src.modules.scraping.services.scraper_service.coordinator import (
    ScraperCoordinator,
)


class _FakeCleaningTrigger:
    """Fake CleaningTriggerProtocol recording call order and optionally raising."""

    def __init__(
        self,
        *,
        call_log: list[str],
        raise_error: Exception | None = None,
    ) -> None:
        self._call_log = call_log
        self._raise_error = raise_error
        self.calls: list[tuple[UUID, TriggerSource]] = []
        self.done_event = asyncio.Event()

    async def trigger_operation_cleaning(
        self,
        operation_id: UUID,
        trigger_source: TriggerSource,
    ) -> OperationCleaningSummary | None:
        self.calls.append((operation_id, trigger_source))
        self._call_log.append("cleaning_trigger")
        try:
            if self._raise_error is not None:
                raise self._raise_error
            return OperationCleaningSummary(
                operation_id=operation_id,
                trigger_source=trigger_source,
                total_raw_records=0,
                complete_count=0,
                incomplete_count=0,
                failure_count=0,
                skipped_active=False,
            )
        finally:
            self.done_event.set()


def _build_coordinator(
    *,
    cleaning_enabled: bool,
    locked_sources: set[str] | None = None,
    call_log: list[str] | None = None,
    trigger_error: Exception | None = None,
    provide_trigger: bool = True,
) -> tuple[ScraperCoordinator, MagicMock, MagicMock, _FakeCleaningTrigger, list[str]]:
    events = call_log if call_log is not None else []
    locked = locked_sources or set()

    repository = MagicMock()

    async def acquire_source_lock(
        source_id: str, stale_lock_threshold_minutes: int = 30
    ) -> bool:
        _ = stale_lock_threshold_minutes
        return source_id not in locked

    async def get_source(source_id: str) -> SimpleNamespace:
        return SimpleNamespace(id=source_id, url="https://example.test/grants")

    async def get_source_config(source_id: str) -> SimpleNamespace:
        _ = source_id
        return SimpleNamespace(
            max_pages_per_run=1,
            pagination_type="none",
            pagination_config={},
            rate_limit_delay_sec=0.0,
            wait_for_selector=None,
            page_timeout_sec=5,
            incremental_cutoff_enabled=True,
        )

    updated_op_obj = SimpleNamespace(id="op-result", status="completed")

    async def update_operation_progress(**kwargs: object) -> SimpleNamespace:
        if kwargs.get("completed"):
            events.append("update_operation_progress_completed")
        updated_op_obj.status = str(kwargs.get("status", "completed"))
        return updated_op_obj

    repository.acquire_source_lock = AsyncMock(side_effect=acquire_source_lock)
    repository.release_source_lock = AsyncMock(return_value=True)
    repository.get_source = AsyncMock(side_effect=get_source)
    repository.get_source_config = AsyncMock(side_effect=get_source_config)
    repository.get_pending_raw_listings = AsyncMock(return_value=[])
    repository.record_source_success = AsyncMock(return_value=None)
    repository.record_source_failure = AsyncMock(return_value=None)
    repository.update_operation_counts = AsyncMock(return_value=None)
    repository.update_operation_progress = AsyncMock(
        side_effect=update_operation_progress
    )

    crawler_service = MagicMock()
    crawler_service.crawl_page = AsyncMock(
        return_value=SimpleNamespace(
            success=True,
            html="",
            status_code=200,
            error_message=None,
        )
    )

    pagination_service = MagicMock()
    pagination_service.evaluate_step = MagicMock(
        return_value=SimpleNamespace(
            is_terminated=True,
            next_url=None,
            termination_signal="end",
        )
    )

    prioritization_service = MagicMock()
    template_engine = MagicMock()
    template_engine.get_or_synthesize_template = AsyncMock(return_value=None)

    webhook_client = MagicMock()

    async def notify_webhook(payload: object) -> None:
        _ = payload
        events.append("dispatch_webhook")

    webhook_client.notify_scrape_complete = AsyncMock(side_effect=notify_webhook)

    trigger = _FakeCleaningTrigger(call_log=events, raise_error=trigger_error)
    assert isinstance(trigger, CleaningTriggerProtocol)

    settings = Settings(cleaning_enabled=cleaning_enabled)
    coordinator = ScraperCoordinator(
        repository=repository,
        crawler_service=crawler_service,
        pagination_service=pagination_service,
        prioritization_service=prioritization_service,
        webhook_client=webhook_client,
        template_engine=template_engine,
        settings=settings,
        cleaning_trigger=trigger if provide_trigger else None,
    )
    return coordinator, repository, webhook_client, trigger, events


class TestScraperCompletionCleaningHook:
    """T-5.3 tests for ScraperCoordinator post-scrape cleaning hook."""

    async def test_t53_completed_operation_triggers_cleaning_after_progress_update(
        self,
    ) -> None:
        op_id = str(uuid4())
        source_id = str(uuid4())
        coordinator, repo, webhook_client, trigger, events = _build_coordinator(
            cleaning_enabled=True
        )

        result = await coordinator.run_scrape_operation(op_id, [source_id])
        if coordinator._background_tasks:
            await asyncio.gather(*list(coordinator._background_tasks))
            await asyncio.sleep(0)

        assert result.status == OperationStatus.COMPLETED.value
        assert trigger.calls == [(UUID(op_id), TriggerSource.SCRAPE_COMPLETION_HOOK)]
        assert events.index("update_operation_progress_completed") < events.index(
            "cleaning_trigger"
        )
        assert webhook_client.notify_scrape_complete.await_count == 1
        assert repo.update_operation_progress.await_args is not None
        assert repo.update_operation_progress.await_args.kwargs["completed"] is True
        assert coordinator._background_tasks == set()

    async def test_t53_partial_operation_also_triggers_cleaning(self) -> None:
        op_id = str(uuid4())
        source_ok = str(uuid4())
        source_locked = str(uuid4())
        coordinator, _, _, trigger, _ = _build_coordinator(
            cleaning_enabled=True,
            locked_sources={source_locked},
        )

        result = await coordinator.run_scrape_operation(
            op_id, [source_ok, source_locked]
        )
        if coordinator._background_tasks:
            await asyncio.gather(*list(coordinator._background_tasks))
            await asyncio.sleep(0)

        assert result.status == OperationStatus.PARTIAL.value
        assert trigger.calls == [(UUID(op_id), TriggerSource.SCRAPE_COMPLETION_HOOK)]
        assert coordinator._background_tasks == set()

    async def test_t53_failed_operation_or_disabled_flag_skips_cleaning(self) -> None:
        op_failed = str(uuid4())
        source_locked = str(uuid4())
        coord_failed, _, _, trigger_failed, _ = _build_coordinator(
            cleaning_enabled=True,
            locked_sources={source_locked},
        )
        res_failed = await coord_failed.run_scrape_operation(op_failed, [source_locked])
        if coord_failed._background_tasks:
            await asyncio.gather(*list(coord_failed._background_tasks))
            await asyncio.sleep(0)
        assert res_failed.status == OperationStatus.FAILED.value
        assert trigger_failed.calls == []

        op_disabled = str(uuid4())
        source_ok = str(uuid4())
        coord_disabled, _, _, trigger_disabled, _ = _build_coordinator(
            cleaning_enabled=False
        )
        res_disabled = await coord_disabled.run_scrape_operation(
            op_disabled, [source_ok]
        )
        if coord_disabled._background_tasks:
            await asyncio.gather(*list(coord_disabled._background_tasks))
            await asyncio.sleep(0)
        assert res_disabled.status == OperationStatus.COMPLETED.value
        assert trigger_disabled.calls == []

    async def test_t53_cleaning_trigger_exception_does_not_fail_batch_or_webhook(
        self,
    ) -> None:
        op_id = str(uuid4())
        source_id = str(uuid4())
        coordinator, _, webhook_client, trigger, _ = _build_coordinator(
            cleaning_enabled=True,
            trigger_error=RuntimeError("cleaning boom"),
        )

        result = await coordinator.run_scrape_operation(op_id, [source_id])
        await trigger.done_event.wait()
        if coordinator._background_tasks:
            await asyncio.gather(*list(coordinator._background_tasks))
            await asyncio.sleep(0)

        assert result.status == OperationStatus.COMPLETED.value
        assert trigger.calls == [(UUID(op_id), TriggerSource.SCRAPE_COMPLETION_HOOK)]
        assert webhook_client.notify_scrape_complete.await_count == 1
        assert coordinator._background_tasks == set()

    async def test_t53_cleaning_enabled_with_none_trigger_completes_without_error(
        self,
    ) -> None:
        op_id = str(uuid4())
        source_id = str(uuid4())
        coordinator, _, webhook_client, trigger, _ = _build_coordinator(
            cleaning_enabled=True,
            provide_trigger=False,
        )

        result = await coordinator.run_scrape_operation(op_id, [source_id])
        if coordinator._background_tasks:
            await asyncio.gather(*list(coordinator._background_tasks))
            await asyncio.sleep(0)

        assert result.status == OperationStatus.COMPLETED.value
        assert trigger.calls == []
        assert webhook_client.notify_scrape_complete.await_count == 1
        assert coordinator._background_tasks == set()

    async def test_t53_invalid_non_uuid_operation_id_resilience(self) -> None:
        source_id = str(uuid4())
        coordinator, _, webhook_client, trigger, _ = _build_coordinator(
            cleaning_enabled=True,
        )

        result = await coordinator.run_scrape_operation("not-a-valid-uuid", [source_id])
        if coordinator._background_tasks:
            await asyncio.gather(*list(coordinator._background_tasks))
            await asyncio.sleep(0)

        assert result.status == OperationStatus.COMPLETED.value
        assert trigger.calls == []
        assert webhook_client.notify_scrape_complete.await_count == 1
        assert coordinator._background_tasks == set()


class TestFastApiLifespanCleaningWiring:
    """T-5.4 tests for src/main.py lifespan startup and shutdown ordering."""

    async def test_t54_lifespan_starts_and_stops_scheduler_before_disconnect_without_task_leaks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        scheduler_started = asyncio.Event()

        class _FakeRepo:
            async def connect(self) -> None:
                events.append("cleaning_repo.connect")

            async def close(self) -> None:
                events.append("cleaning_repo.close")

        class _FakeScheduler:
            def __init__(self) -> None:
                self._stop = asyncio.Event()
                self._task: asyncio.Task[None] | None = None

            def start(self) -> None:
                events.append("scheduler.start")
                self._task = asyncio.create_task(self._loop())

            async def _loop(self) -> None:
                scheduler_started.set()
                await self._stop.wait()

            async def stop(self) -> None:
                events.append("scheduler.stop")
                self._stop.set()
                if self._task is not None:
                    await self._task
                    self._task = None

        fake_repo = _FakeRepo()
        fake_scheduler = _FakeScheduler()

        async def fake_connect() -> None:
            events.append("prisma.connect")

        async def fake_disconnect() -> None:
            events.append("prisma.disconnect")

        async def fake_close_llm_clients() -> None:
            events.append("close_llm_clients")

        monkeypatch.setattr(
            main_module,
            "get_settings",
            lambda: Settings(
                cleaning_enabled=True, cleaning_reconciliation_enabled=True
            ),
        )
        monkeypatch.setattr(main_module, "connect", fake_connect)
        monkeypatch.setattr(main_module, "disconnect", fake_disconnect)
        monkeypatch.setattr(main_module, "close_llm_clients", fake_close_llm_clients)
        monkeypatch.setattr(main_module, "get_cleaning_repository", lambda: fake_repo)
        monkeypatch.setattr(
            main_module,
            "get_reconciliation_scheduler_service",
            lambda settings: fake_scheduler,
        )

        baseline_tasks = set(asyncio.all_tasks())
        test_app = FastAPI()

        async with main_module.lifespan(test_app):
            await scheduler_started.wait()
            assert fake_scheduler._task is not None
            assert not fake_scheduler._task.done()

        assert fake_scheduler._task is None
        assert set(asyncio.all_tasks()) <= baseline_tasks
        assert events == [
            "prisma.connect",
            "cleaning_repo.connect",
            "scheduler.start",
            "scheduler.stop",
            "cleaning_repo.close",
            "close_llm_clients",
            "prisma.disconnect",
        ]
        assert events.index("scheduler.stop") < events.index("prisma.disconnect")

    async def test_t54_lifespan_stops_scheduler_before_disconnect_on_yield_exception(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []

        class _FakeRepo:
            async def connect(self) -> None:
                events.append("cleaning_repo.connect")

            async def close(self) -> None:
                events.append("cleaning_repo.close")

        class _FakeScheduler:
            def start(self) -> None:
                events.append("scheduler.start")

            async def stop(self) -> None:
                events.append("scheduler.stop")

        monkeypatch.setattr(
            main_module,
            "get_settings",
            lambda: Settings(
                cleaning_enabled=False, cleaning_reconciliation_enabled=True
            ),
        )
        monkeypatch.setattr(
            main_module,
            "connect",
            AsyncMock(side_effect=lambda: events.append("prisma.connect")),
        )
        monkeypatch.setattr(
            main_module,
            "disconnect",
            AsyncMock(side_effect=lambda: events.append("prisma.disconnect")),
        )
        monkeypatch.setattr(
            main_module,
            "close_llm_clients",
            AsyncMock(side_effect=lambda: events.append("close_llm_clients")),
        )
        monkeypatch.setattr(main_module, "get_cleaning_repository", lambda: _FakeRepo())
        monkeypatch.setattr(
            main_module,
            "get_reconciliation_scheduler_service",
            lambda settings: _FakeScheduler(),
        )

        with pytest.raises(RuntimeError, match="app runtime error"):
            async with main_module.lifespan(FastAPI()):
                raise RuntimeError("app runtime error")

        assert events == [
            "prisma.connect",
            "cleaning_repo.connect",
            "scheduler.start",
            "scheduler.stop",
            "cleaning_repo.close",
            "close_llm_clients",
            "prisma.disconnect",
        ]

    async def test_t54_lifespan_skips_cleaning_when_flags_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        get_repo_mock = MagicMock()
        get_sched_mock = MagicMock()

        monkeypatch.setattr(
            main_module,
            "get_settings",
            lambda: Settings(
                cleaning_enabled=False, cleaning_reconciliation_enabled=False
            ),
        )
        monkeypatch.setattr(
            main_module,
            "connect",
            AsyncMock(side_effect=lambda: events.append("prisma.connect")),
        )
        monkeypatch.setattr(
            main_module,
            "disconnect",
            AsyncMock(side_effect=lambda: events.append("prisma.disconnect")),
        )
        monkeypatch.setattr(
            main_module,
            "close_llm_clients",
            AsyncMock(side_effect=lambda: events.append("close_llm_clients")),
        )
        monkeypatch.setattr(main_module, "get_cleaning_repository", get_repo_mock)
        monkeypatch.setattr(
            main_module, "get_reconciliation_scheduler_service", get_sched_mock
        )

        async with main_module.lifespan(FastAPI()):
            pass

        get_repo_mock.assert_not_called()
        get_sched_mock.assert_not_called()
        assert events == ["prisma.connect", "close_llm_clients", "prisma.disconnect"]

    async def test_t54_lifespan_cleaning_enabled_without_reconciliation_connects_repo_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []

        class _FakeRepo:
            async def connect(self) -> None:
                events.append("cleaning_repo.connect")

            async def close(self) -> None:
                events.append("cleaning_repo.close")

        get_sched_mock = MagicMock()

        monkeypatch.setattr(
            main_module,
            "get_settings",
            lambda: Settings(
                cleaning_enabled=True, cleaning_reconciliation_enabled=False
            ),
        )
        monkeypatch.setattr(
            main_module,
            "connect",
            AsyncMock(side_effect=lambda: events.append("prisma.connect")),
        )
        monkeypatch.setattr(
            main_module,
            "disconnect",
            AsyncMock(side_effect=lambda: events.append("prisma.disconnect")),
        )
        monkeypatch.setattr(
            main_module,
            "close_llm_clients",
            AsyncMock(side_effect=lambda: events.append("close_llm_clients")),
        )
        monkeypatch.setattr(main_module, "get_cleaning_repository", lambda: _FakeRepo())
        monkeypatch.setattr(
            main_module, "get_reconciliation_scheduler_service", get_sched_mock
        )

        async with main_module.lifespan(FastAPI()):
            pass

        get_sched_mock.assert_not_called()
        assert events == [
            "prisma.connect",
            "cleaning_repo.connect",
            "cleaning_repo.close",
            "close_llm_clients",
            "prisma.disconnect",
        ]

    def test_t54_orchestrator_and_reconciliation_scheduler_share_circuit_breaker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.protocols as protocols_module

        monkeypatch.setattr(protocols_module, "_cleaning_circuit_breaker", None)
        monkeypatch.setattr(
            protocols_module, "get_cleaning_repository", lambda: MagicMock()
        )
        cfg = Settings(cleaning_enabled=True, cleaning_reconciliation_enabled=True)
        orchestrator = protocols_module.get_cleaning_orchestrator_service(settings=cfg)
        scheduler = protocols_module.get_reconciliation_scheduler_service(settings=cfg)

        assert orchestrator._breaker is scheduler._breaker
        assert scheduler._orchestrator._breaker is scheduler._breaker
