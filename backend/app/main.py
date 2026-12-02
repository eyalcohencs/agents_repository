from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.admin.router import router as admin_router
from app.auth.config import AuthSettings, get_auth_settings
from app.auth.csrf import CSRFMiddleware
from app.auth.router import router as auth_router
from app.configuration.router import router as configuration_router
from app.contracts.policy import CONTRACT_VERSION
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_factory
from app.core.errors import register_error_handlers
from app.core.rate_limit import (
    RateLimitMiddleware,
    RateLimitSettings,
    get_rate_limit_settings,
    register_rate_limit_exception_handler,
)
from app.eligibility.router import router as eligibility_router
from app.health.router import router as health_router
from app.ingestion.router import router as ingestion_router
from app.network.router import router as network_router
from app.ratings.router import router as ratings_router
from app.routing.router import router as routing_router
from app.search.router import router as search_router
from app.tracks.router import router as tracks_router
from app.users.router import router as users_router


def create_app(
    settings: Settings | None = None,
    *,
    auth_settings: AuthSettings | None = None,
    rate_limit_settings: RateLimitSettings | None = None,
    csrf_allowed_origins: Iterable[str] | None = None,
    enable_csrf: bool = True,
    enable_rate_limit: bool = True,
) -> FastAPI:
    """Create and configure the full OnTrack FastAPI application without import-time DB I/O."""
    resolved_settings = settings if settings is not None else get_settings()
    resolved_auth_settings = auth_settings if auth_settings is not None else get_auth_settings()
    resolved_rate_limit_settings = (
        rate_limit_settings if rate_limit_settings is not None else get_rate_limit_settings()
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active_settings = settings if settings is not None else get_settings()
        active_auth_settings = auth_settings if auth_settings is not None else get_auth_settings()
        active_rate_limit_settings = (
            rate_limit_settings if rate_limit_settings is not None else get_rate_limit_settings()
        )
        engine = create_db_engine(active_settings)
        app.state.settings = active_settings
        app.state.auth_settings = active_auth_settings
        app.state.rate_limit_settings = active_rate_limit_settings
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        try:
            yield
        finally:
            engine.dispose()

    is_production = resolved_settings.app_env == "production"

    app = FastAPI(
        title="OnTrack API",
        version=CONTRACT_VERSION,
        lifespan=lifespan,
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
    )

    # Pre-initialize app.state defaults before lifespan starts.
    app.state.settings = resolved_settings
    app.state.auth_settings = resolved_auth_settings
    app.state.rate_limit_settings = resolved_rate_limit_settings
    app.state.engine = None
    app.state.session_factory = None

    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: settings
    if auth_settings is not None:
        app.dependency_overrides[get_auth_settings] = lambda: auth_settings
    if rate_limit_settings is not None:
        app.dependency_overrides[get_rate_limit_settings] = lambda: rate_limit_settings

    # Exception handlers (consistent JSON error envelope + 429 Retry-After).
    register_error_handlers(app)
    register_rate_limit_exception_handler(app)

    # All 12 production routers covering all 23 ARCHITECTURE.md §8 HTTP operations.
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(eligibility_router)
    app.include_router(tracks_router)
    app.include_router(routing_router)
    app.include_router(search_router)
    app.include_router(ingestion_router)
    app.include_router(network_router)
    app.include_router(ratings_router)
    app.include_router(configuration_router)
    app.include_router(admin_router)

    # Middleware order (Starlette runs last-added middleware outermost):
    # 1. RateLimitMiddleware (inner) — IP limits on auth endpoints + baseline AC-88 limits.
    # 2. CSRFMiddleware (outer) — fails cross-origin unsafe probes 403 before consuming buckets.
    if enable_rate_limit:
        app.add_middleware(
            RateLimitMiddleware,
            settings=resolved_rate_limit_settings,
        )
    if enable_csrf:
        app.add_middleware(
            CSRFMiddleware,
            allowed_origins=csrf_allowed_origins,
            auth_settings=resolved_auth_settings,
        )

    return app


app = create_app()

__all__ = ["app", "create_app"]
