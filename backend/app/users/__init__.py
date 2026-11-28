"""User preferences and community contribution level package exports (T-010)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.users.contribution import (
    ContributionLevelInfo,
    ContributionLevelSchema,
    count_active_uploads,
    derive_contribution_level,
    get_user_contribution_level,
)

if TYPE_CHECKING:
    from app.users.router import router as users_router


def __getattr__(name: str) -> Any:
    if name == "users_router":
        from app.users.router import router as users_router

        return users_router
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ContributionLevelInfo",
    "ContributionLevelSchema",
    "count_active_uploads",
    "derive_contribution_level",
    "get_user_contribution_level",
    "users_router",
]
