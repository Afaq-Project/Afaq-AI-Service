"""Factory provider for CleaningRepository to keep API layer decoupled from repositories."""

from __future__ import annotations

from src.modules.core.database.repositories.cleaning_repository import (
    CleaningRepository,
)

_cleaning_repository: CleaningRepository | None = None


def get_cleaning_repository() -> CleaningRepository:
    """Return the shared CleaningRepository instance."""
    global _cleaning_repository
    if _cleaning_repository is None:
        _cleaning_repository = CleaningRepository()
    return _cleaning_repository


def reset_cleaning_repository() -> None:
    """Reset the shared CleaningRepository singleton."""
    global _cleaning_repository
    _cleaning_repository = None
