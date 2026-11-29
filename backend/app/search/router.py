"""FastAPI router for authenticated map location search (`GET /api/map/search`, T-030)."""

from __future__ import annotations

from collections.abc import Generator
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.auth.dependencies import current_user
from app.contracts.common import PreferredLanguage
from app.contracts.protocols import GeocodingProvider
from app.contracts.schemas import LocationSearchResponse
from app.core.models import User
from app.core.rate_limit import (
    DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
    ConcurrencyLimiter,
    RateLimitExceededError,
    RateLimitSettings,
    SlidingWindowRateLimiter,
    get_rate_limit_settings,
)
from app.integrations.geocoding.config import GeocodingSettings, get_geocoding_settings
from app.integrations.geocoding.providers import build_geocoding_provider
from app.search.service import SearchCache, SearchService

router = APIRouter(prefix="/api/map", tags=["map"])

_SEARCH_RATE_LIMITER = SlidingWindowRateLimiter()
_SEARCH_CONCURRENCY_LIMITER = ConcurrencyLimiter()
_SEARCH_CACHE = SearchCache()


def reset_search_limiters() -> None:
    """Reset in-process map search rate/concurrency limiters and search cache."""
    _SEARCH_RATE_LIMITER.reset()
    _SEARCH_CONCURRENCY_LIMITER.reset()
    _SEARCH_CACHE.clear()


def get_geocoding_provider(
    settings: Annotated[GeocodingSettings, Depends(get_geocoding_settings)],
) -> GeocodingProvider:
    """Resolve the active provider-independent ``GeocodingProvider``."""
    return build_geocoding_provider(settings)


def get_search_service(
    provider: Annotated[GeocodingProvider, Depends(get_geocoding_provider)],
    settings: Annotated[GeocodingSettings, Depends(get_geocoding_settings)],
) -> SearchService:
    """Construct ``SearchService`` bound to the resolved provider, settings, and shared cache."""
    return SearchService(
        provider=provider,
        settings=settings,
        cache=_SEARCH_CACHE,
    )


def _enforce_map_search_limits(
    user: Annotated[User, Depends(current_user)],
    rl_settings: Annotated[RateLimitSettings, Depends(get_rate_limit_settings)],
) -> Generator[User, None, None]:
    """Authenticate active user (no route-entitlement check) and enforce per-user limits."""
    if not rl_settings.rate_limit_enabled:
        yield user
        return

    key = f"map_search:user:{user.id}"
    decision = _SEARCH_RATE_LIMITER.check_and_record(
        key,
        max_requests=rl_settings.rate_limit_map_search_max_requests,
        window_seconds=float(rl_settings.rate_limit_map_search_window_seconds),
    )
    if not decision.allowed:
        raise RateLimitExceededError(retry_after_seconds=decision.retry_after_seconds)

    acquired = _SEARCH_CONCURRENCY_LIMITER.try_acquire(
        key,
        max_concurrent=rl_settings.rate_limit_map_search_max_concurrent,
    )
    if not acquired:
        raise RateLimitExceededError(
            retry_after_seconds=1,
            message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
        )

    try:
        yield user
    finally:
        _SEARCH_CONCURRENCY_LIMITER.release(key)


@router.get(
    "/search",
    operation_id="searchMapLocations",
    status_code=status.HTTP_200_OK,
    response_model=LocationSearchResponse,
    summary="Search Hebrew or English map locations via provider-independent geocoding",
)
def search_map_locations(
    q: Annotated[str, Query(min_length=1, max_length=200, description="Location query string")],
    _user: Annotated[User, Depends(_enforce_map_search_limits)],
    search_service: Annotated[SearchService, Depends(get_search_service)],
    lang: Annotated[
        PreferredLanguage | None,
        Query(description="Optional preferred result language ('he' or 'en')"),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=20, description="Maximum number of search results"),
    ] = 5,
) -> LocationSearchResponse:
    """Search map locations in Hebrew or English for any active authenticated user."""
    return search_service.search(q, lang=lang, limit=limit)


__all__ = [
    "get_geocoding_provider",
    "get_search_service",
    "reset_search_limiters",
    "router",
    "search_map_locations",
]
