"""FastAPI router for authenticated hybrid off-road routing (`POST /api/routes`, T-016).

Matches the frozen ``app.contracts.openapi_app`` contract (``operation_id="createRoute"``,
``tags=["routes"]``, HTTP 200 ``RouteCreateResponse``) and enforces per-user sliding-window
and concurrency limits (``AC-88``) while closing the auth DB session before any external
provider I/O runs.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import AuthenticatedSession, current_session
from app.contracts.protocols import EligibilityService, RoutingProvider
from app.contracts.schemas import RouteCreateRequest, RouteCreateResponse
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.core.rate_limit import (
    DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
    ConcurrencyLimiter,
    RateLimitExceededError,
    RateLimitSettings,
    SlidingWindowRateLimiter,
    get_rate_limit_settings,
)
from app.eligibility.config import EligibilitySettings, get_eligibility_settings
from app.eligibility.service import RouteEntitlementService
from app.routing.config import (
    RoutingSettings,
    build_routing_config,
    build_routing_provider,
    get_routing_settings,
)
from app.routing.service import HybridRoutingService

router = APIRouter()

_ROUTES_RATE_LIMITER = SlidingWindowRateLimiter()
_ROUTES_CONCURRENCY_LIMITER = ConcurrencyLimiter()


@dataclass(frozen=True, slots=True)
class RoutingCallerContext:
    """Detached scalar caller identity extracted before closing the auth DB session."""

    user_id: int
    user_role: str
    session_id: UUID


def reset_routing_limiters() -> None:
    """Reset in-process ``POST /api/routes`` rate and concurrency limiters."""
    _ROUTES_RATE_LIMITER.reset()
    _ROUTES_CONCURRENCY_LIMITER.reset()


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """Resolve the application SQLAlchemy session factory from ``app.state``."""
    return cast(sessionmaker[Session], request.app.state.session_factory)


def get_routing_provider(
    routing_settings: Annotated[RoutingSettings, Depends(get_routing_settings)],
    core_settings: Annotated[Settings, Depends(get_settings)],
) -> Generator[RoutingProvider, None, None]:
    """Resolve the active external ``RoutingProvider`` and release any owned HTTP client."""
    provider = build_routing_provider(
        routing_settings=routing_settings,
        core_settings=core_settings,
    )
    try:
        yield provider
    finally:
        close_fn = getattr(provider, "close", None)
        if callable(close_fn):
            close_fn()


def get_eligibility_service(
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> EligibilityService:
    """Construct the production ``EligibilityService`` using short per-tx sessions."""
    return RouteEntitlementService(session_factory)


def get_routing_service(
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    provider: Annotated[RoutingProvider, Depends(get_routing_provider)],
    eligibility_service: Annotated[EligibilityService, Depends(get_eligibility_service)],
    core_settings: Annotated[Settings, Depends(get_settings)],
    routing_settings: Annotated[RoutingSettings, Depends(get_routing_settings)],
    eligibility_settings: Annotated[EligibilitySettings, Depends(get_eligibility_settings)],
) -> HybridRoutingService:
    """Construct ``HybridRoutingService`` bound to short DB sessions, provider, and settings."""
    config = build_routing_config(
        core_settings=core_settings,
        routing_settings=routing_settings,
    )
    return HybridRoutingService(
        session_factory=session_factory,
        provider=provider,
        eligibility_service=eligibility_service,
        config=config,
        eligibility_settings=eligibility_settings,
        statement_timeout_ms=core_settings.db_statement_timeout_ms,
    )


def _enforce_routes_limits(
    auth: Annotated[AuthenticatedSession, Depends(current_session)],
    db: Annotated[Session, Depends(get_db)],
    rl_settings: Annotated[RateLimitSettings, Depends(get_rate_limit_settings)],
) -> Generator[RoutingCallerContext, None, None]:
    """Verify active session, release its DB connection, and enforce per-user route limits."""
    caller = RoutingCallerContext(
        user_id=auth.user.id,
        user_role=auth.user.user_type,
        session_id=auth.session.session_id,
    )
    # Close the auth request session immediately so ZERO DB transaction or connection
    # remains open while external routing provider HTTP calls execute (ARCH §4.7, AC-62).
    db.close()

    if not rl_settings.rate_limit_enabled:
        yield caller
        return

    key = f"routes_create:user:{caller.user_id}"
    decision = _ROUTES_RATE_LIMITER.check_and_record(
        key,
        max_requests=rl_settings.rate_limit_routes_max_requests,
        window_seconds=float(rl_settings.rate_limit_routes_window_seconds),
    )
    if not decision.allowed:
        raise RateLimitExceededError(retry_after_seconds=decision.retry_after_seconds)

    acquired = _ROUTES_CONCURRENCY_LIMITER.try_acquire(
        key,
        max_concurrent=rl_settings.rate_limit_routes_max_concurrent,
    )
    if not acquired:
        raise RateLimitExceededError(
            retry_after_seconds=1,
            message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
        )

    try:
        yield caller
    finally:
        _ROUTES_CONCURRENCY_LIMITER.release(key)


@router.post(
    "/api/routes",
    operation_id="createRoute",
    tags=["routes"],
    status_code=status.HTTP_200_OK,
    response_model=RouteCreateResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
    summary="Calculate a continuity-verified hybrid off-road route",
)
def create_route(
    payload: RouteCreateRequest,
    caller: Annotated[RoutingCallerContext, Depends(_enforce_routes_limits)],
    routing_service: Annotated[HybridRoutingService, Depends(get_routing_service)],
) -> RouteCreateResponse:
    """Calculate a continuity-verified hybrid route with entitlement and replay enforcement."""
    return routing_service.create_route(
        user_id=caller.user_id,
        user_role=caller.user_role,
        session_id=caller.session_id,
        request=payload,
    )


__all__ = [
    "RoutingCallerContext",
    "create_route",
    "get_eligibility_service",
    "get_routing_provider",
    "get_routing_service",
    "get_session_factory",
    "reset_routing_limiters",
    "router",
]
