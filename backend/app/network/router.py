"""FastAPI router for validated viewport trail network edges (T-017, ARCH §4.12, §8).

Exposes ``GET /api/network/edges?bbox=...&zoom=...`` (``operation_id="getNetworkEdges"``,
``tags=["network"]``) authenticated via ``Depends(current_user)`` (no route-entitlement
check) with per-user sliding-window and concurrency rate limits.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import current_user
from app.contracts.schemas import NetworkEdgesViewportResponse
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.core.models import User
from app.core.rate_limit import (
    DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
    ConcurrencyLimiter,
    RateLimitExceededError,
    RateLimitSettings,
    SlidingWindowRateLimiter,
    get_rate_limit_settings,
)
from app.network.config import NetworkSettings, get_network_settings
from app.network.service import NetworkViewportService

router = APIRouter()

_NETWORK_EDGES_RATE_LIMITER = SlidingWindowRateLimiter()
_NETWORK_EDGES_CONCURRENCY_LIMITER = ConcurrencyLimiter()


def reset_network_limiters() -> None:
    """Reset in-process ``GET /api/network/edges`` rate and concurrency limiters."""
    _NETWORK_EDGES_RATE_LIMITER.reset()
    _NETWORK_EDGES_CONCURRENCY_LIMITER.reset()


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """Resolve the application SQLAlchemy session factory from ``app.state``."""
    return cast(sessionmaker[Session], request.app.state.session_factory)


def get_network_service(
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    core_settings: Annotated[Settings, Depends(get_settings)],
    network_settings: Annotated[NetworkSettings, Depends(get_network_settings)],
) -> NetworkViewportService:
    """Construct ``NetworkViewportService`` bound to short read-only DB snapshots."""
    return NetworkViewportService(
        session_factory=session_factory,
        min_zoom=core_settings.network_layer_min_zoom,
        network_settings=network_settings,
    )


def _enforce_network_edges_limits(
    user: Annotated[User, Depends(current_user)],
    db: Annotated[Session, Depends(get_db)],
    rl_settings: Annotated[RateLimitSettings, Depends(get_rate_limit_settings)],
) -> Generator[int, None, None]:
    """Authenticate active user, close auth DB session, and enforce viewport rate limits."""
    user_id = int(user.id)
    # Release auth DB connection before opening fresh REPEATABLE READ READ ONLY snapshot.
    db.close()

    if not rl_settings.rate_limit_enabled:
        yield user_id
        return

    key = f"network_edges:user:{user_id}"
    decision = _NETWORK_EDGES_RATE_LIMITER.check_and_record(
        key,
        max_requests=rl_settings.rate_limit_network_edges_max_requests,
        window_seconds=float(rl_settings.rate_limit_network_edges_window_seconds),
    )
    if not decision.allowed:
        raise RateLimitExceededError(retry_after_seconds=decision.retry_after_seconds)

    acquired = _NETWORK_EDGES_CONCURRENCY_LIMITER.try_acquire(
        key,
        max_concurrent=rl_settings.rate_limit_network_edges_max_concurrent,
    )
    if not acquired:
        raise RateLimitExceededError(
            retry_after_seconds=1,
            message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
        )

    try:
        yield user_id
    finally:
        _NETWORK_EDGES_CONCURRENCY_LIMITER.release(key)


@router.get(
    "/api/network/edges",
    operation_id="getNetworkEdges",
    tags=["network"],
    status_code=status.HTTP_200_OK,
    response_model=NetworkEdgesViewportResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
    summary="Fetch ACTIVE selectable network edges inside a validated viewport",
)
def get_network_edges(
    bbox: Annotated[
        str,
        Query(
            description="Viewport bounding box formatted as min_lng,min_lat,max_lng,max_lat",
        ),
    ],
    zoom: Annotated[int, Query(ge=1, le=22, description="Current map zoom level")],
    _user_id: Annotated[int, Depends(_enforce_network_edges_limits)],
    network_service: Annotated[NetworkViewportService, Depends(get_network_service)],
) -> NetworkEdgesViewportResponse:
    """Fetch ACTIVE selectable network edges inside a validated bounding box."""
    return network_service.get_edges_in_viewport(raw_bbox=bbox, zoom=zoom)


__all__ = [
    "get_network_edges",
    "get_network_service",
    "get_session_factory",
    "reset_network_limiters",
    "router",
]
