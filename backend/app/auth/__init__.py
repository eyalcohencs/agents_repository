"""Authentication, multi-tab session, RBAC, password, and CSRF exports (T-010)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.auth.config import AuthSettings, get_auth_settings, normalize_origin
from app.auth.csrf import CSRFMiddleware
from app.auth.dependencies import (
    AuthenticatedSession,
    current_session,
    current_user,
    require_admin,
)
from app.auth.passwords import hash_password, needs_rehash, verify_password
from app.auth.router import router as auth_router

if TYPE_CHECKING:
    from app.users.router import router as users_router


def __getattr__(name: str) -> Any:
    if name == "users_router":
        from app.users.router import router as users_router

        return users_router
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AuthSettings",
    "AuthenticatedSession",
    "CSRFMiddleware",
    "auth_router",
    "current_session",
    "current_user",
    "get_auth_settings",
    "hash_password",
    "needs_rehash",
    "normalize_origin",
    "require_admin",
    "users_router",
    "verify_password",
]
