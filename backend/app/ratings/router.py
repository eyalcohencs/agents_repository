"""FastAPI router for concurrent edge difficulty ratings (T-017, ARCH §4.8, §8).

Exposes:
- ``GET /api/network/edges/{id}/rating`` (``operation_id="getEdgeRating"``)
- ``PUT /api/network/edges/{id}/rating`` (``operation_id="putEdgeRating"``)

Both endpoints authenticate strictly via ``Depends(current_user)`` (active ``regular``
or ``system`` users, zero route-entitlement check, zero upload credit) and release the
auth DB session before running isolated read/retryable write transactions.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Path, Request, status
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import current_user
from app.contracts.protocols import EdgeRatingSummary, RatingService
from app.contracts.schemas import EdgeRatingPutRequest, EdgeRatingResponse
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
from app.ratings.service import EdgeRatingService

router = APIRouter()

_EDGE_RATING_RATE_LIMITER = SlidingWindowRateLimiter()
_EDGE_RATING_CONCURRENCY_LIMITER = ConcurrencyLimiter()


def reset_ratings_limiters() -> None:
    """Reset in-process ``PUT /api/network/edges/{id}/rating`` rate and concurrency limiters."""
    _EDGE_RATING_RATE_LIMITER.reset()
    _EDGE_RATING_CONCURRENCY_LIMITER.reset()


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """Resolve the application SQLAlchemy session factory from ``app.state``."""
    return cast(sessionmaker[Session], request.app.state.session_factory)


def get_rating_service(
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    core_settings: Annotated[Settings, Depends(get_settings)],
) -> RatingService:
    """Construct the production ``RatingService`` bound to short per-tx DB sessions."""
    return EdgeRatingService(
        session_factory=session_factory,
        statement_timeout_ms=core_settings.db_statement_timeout_ms,
    )


def _authenticated_user_id(
    user: Annotated[User, Depends(current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> int:
    """Authenticate active user via ``current_user`` and close the auth DB session."""
    user_id = int(user.id)
    db.close()
    return user_id


def _enforce_edge_rating_limits(
    user: Annotated[User, Depends(current_user)],
    db: Annotated[Session, Depends(get_db)],
    rl_settings: Annotated[RateLimitSettings, Depends(get_rate_limit_settings)],
) -> Generator[int, None, None]:
    """Authenticate active user, close auth DB session, and enforce per-user rating limits."""
    user_id = int(user.id)
    # Release auth DB connection before retryable rating transactions execute.
    db.close()

    if not rl_settings.rate_limit_enabled:
        yield user_id
        return

    key = f"edge_rating:user:{user_id}"
    decision = _EDGE_RATING_RATE_LIMITER.check_and_record(
        key,
        max_requests=rl_settings.rate_limit_edge_rating_max_requests,
        window_seconds=float(rl_settings.rate_limit_edge_rating_window_seconds),
    )
    if not decision.allowed:
        raise RateLimitExceededError(retry_after_seconds=decision.retry_after_seconds)

    acquired = _EDGE_RATING_CONCURRENCY_LIMITER.try_acquire(
        key,
        max_concurrent=rl_settings.rate_limit_edge_rating_max_concurrent,
    )
    if not acquired:
        raise RateLimitExceededError(
            retry_after_seconds=1,
            message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
        )

    try:
        yield user_id
    finally:
        _EDGE_RATING_CONCURRENCY_LIMITER.release(key)


def _summary_to_response(summary: EdgeRatingSummary) -> EdgeRatingResponse:
    return EdgeRatingResponse(
        edge_id=summary.edge_id,
        avg_difficulty=summary.avg_difficulty,
        display_level=summary.display_level,
        report_count=summary.report_count,
        user_rating=summary.user_rating,
        graph_revision=summary.graph_revision,
    )


@router.get(
    "/api/network/edges/{id}/rating",
    operation_id="getEdgeRating",
    tags=["network"],
    status_code=status.HTTP_200_OK,
    response_model=EdgeRatingResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
    summary="Fetch effective edge difficulty, report count, and caller's own rating",
)
def get_edge_rating(
    id: Annotated[int, Path(ge=1, description="Stable ACTIVE trail network edge ID")],
    user_id: Annotated[int, Depends(_authenticated_user_id)],
    rating_service: Annotated[RatingService, Depends(get_rating_service)],
) -> EdgeRatingResponse:
    """Return effective edge difficulty, report count, caller's own rating, and revision."""
    summary = rating_service.get_edge_rating(id, user_id=user_id)
    return _summary_to_response(summary)


@router.put(
    "/api/network/edges/{id}/rating",
    operation_id="putEdgeRating",
    tags=["network"],
    status_code=status.HTTP_200_OK,
    response_model=EdgeRatingResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
    summary="Upsert caller's explicit difficulty rating (1..3) for an ACTIVE edge",
)
def put_edge_rating(
    id: Annotated[int, Path(ge=1, description="Stable ACTIVE trail network edge ID")],
    payload: EdgeRatingPutRequest,
    user_id: Annotated[int, Depends(_enforce_edge_rating_limits)],
    rating_service: Annotated[RatingService, Depends(get_rating_service)],
) -> EdgeRatingResponse:
    """Upsert caller's explicit difficulty rating (1..3) for an ACTIVE trail network edge."""
    summary = rating_service.upsert_edge_rating(id, user_id, payload.difficulty)
    return _summary_to_response(summary)


__all__ = [
    "get_edge_rating",
    "get_rating_service",
    "get_session_factory",
    "put_edge_rating",
    "reset_ratings_limiters",
    "router",
]
