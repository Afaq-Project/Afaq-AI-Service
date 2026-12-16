import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api.errors import register_global_error_handlers
from src.api.protocols import (
    close_singleton_scraper_service,
    get_language_classifier_service,
    get_reconciliation_scheduler_service,
)

# [OMA-W001-T005] Route registration
# [OMA-W006-T001] Include scrape router
from src.api.routes.v1 import health, scrape, security, webhook
from src.modules.cleaning.services import ReconciliationSchedulerService
from src.modules.core.config.settings import get_settings
from src.modules.core.database.cleaning_provider import get_cleaning_repository
from src.modules.core.database.prisma_client import connect, disconnect
from src.modules.infrastructure.llm.providers import close_llm_clients
from src.modules.scraping.services.scraper_service.coordinator import (
    drain_post_scrape_cleaning_tasks,
)

settings = get_settings()

logging.basicConfig(level=settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """يفتح اتصال قاعدة البيانات عند الإقلاع ويغلقه عند الإيقاف."""
    runtime_settings = get_settings()
    await connect()
    try:
        classifier = await get_language_classifier_service()
        classifier.warm_up()
    except Exception:
        logger.warning(
            "LanguageClassifier warm-up failed during startup", exc_info=True
        )
    cleaning_repo = None
    scheduler: ReconciliationSchedulerService | None = None
    if (
        runtime_settings.cleaning_enabled
        or runtime_settings.cleaning_reconciliation_enabled
    ):
        cleaning_repo = get_cleaning_repository()
        await cleaning_repo.connect()
    if runtime_settings.cleaning_reconciliation_enabled:
        scheduler = get_reconciliation_scheduler_service(settings=runtime_settings)
        scheduler.start()
    logger.info("Service started in %s mode", runtime_settings.environment)
    try:
        yield
    finally:
        if scheduler is not None:
            await scheduler.stop()
        await drain_post_scrape_cleaning_tasks()
        await close_singleton_scraper_service()
        if cleaning_repo is not None:
            await cleaning_repo.close()
        await close_llm_clients()
        await disconnect()


app = FastAPI(
    title="Levora Python Service",
    version="0.1.0",
    lifespan=lifespan,
)

register_global_error_handlers(app)

app.include_router(health.router)
app.include_router(webhook.router)
# [OMA-W001-T005] Include security diagnostic router
app.include_router(security.router)
# [OMA-W006-T001] Canonical entrypoint mount for scrape router
app.include_router(scrape.router)
