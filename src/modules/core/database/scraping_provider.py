"""Factory provider for ScrapingRepository to keep API layer decoupled from repositories."""

from __future__ import annotations

from src.modules.core.database.prisma_client import get_client
from src.modules.core.database.repositories.scraping_repository import (
    ScrapingRepository,
)


def create_scraping_repository() -> ScrapingRepository:
    """Create a new ScrapingRepository instance bound to the active Prisma client."""
    return ScrapingRepository(db=get_client())
