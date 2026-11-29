"""Map location search service with query sanitization and capability-gated caching (T-030)."""

from __future__ import annotations

import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Sequence

from app.contracts.common import ErrorCode, PreferredLanguage
from app.contracts.protocols import GeocodingMatch, GeocodingProvider
from app.contracts.schemas import LocationSearchResponse, LocationSearchResultSchema
from app.core.errors import AppError
from app.integrations.geocoding.config import GeocodingSettings
from app.integrations.geocoding.models import (
    GeocodingProviderError,
    GeocodingProviderQuotaError,
    ProviderCapabilities,
)

MAX_QUERY_LENGTH = 200
MAX_RESULT_LIMIT = 20

CacheKey = tuple[str, str, PreferredLanguage | None, int]


def normalize_and_validate_query(raw_query: str) -> str:
    """Validate and strip a search query, rejecting blank strings and control characters."""
    if not isinstance(raw_query, str):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Search query must be a string.",
        )

    if any(unicodedata.category(ch) == "Cc" for ch in raw_query):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Search query must not contain control characters.",
        )

    normalized = raw_query.strip()
    if not normalized:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Search query must not be blank.",
        )

    if len(normalized) > MAX_QUERY_LENGTH:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message=f"Search query must be at most {MAX_QUERY_LENGTH} characters.",
        )

    return normalized


CacheValue = tuple[float, tuple[LocationSearchResultSchema, ...]]


class SearchCache:
    """Thread-safe bounded in-process TTL cache for geocoding responses."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: OrderedDict[CacheKey, CacheValue] = OrderedDict()

    def get(self, key: CacheKey) -> tuple[LocationSearchResultSchema, ...] | None:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, results = entry
            if now >= expires_at:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return results

    def set(
        self,
        key: CacheKey,
        results: Sequence[LocationSearchResultSchema],
        *,
        ttl_seconds: int,
        max_entries: int,
    ) -> None:
        now = self._clock()
        expires_at = now + float(max(1, ttl_seconds))
        bounded_max = max(1, int(max_entries))
        frozen_results = tuple(results)

        with self._lock:
            # Prune expired entries first before evicting live entries.
            expired_keys = [k for k, (exp, _val) in self._entries.items() if now >= exp]
            for expired_key in expired_keys:
                del self._entries[expired_key]

            self._entries[key] = (expires_at, frozen_results)
            self._entries.move_to_end(key)
            while len(self._entries) > bounded_max:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._entries)


def _map_match_to_schema(match: GeocodingMatch) -> LocationSearchResultSchema:
    """Map ``GeocodingMatch`` to public API schema, omitting internal ``bbox``."""
    return LocationSearchResultSchema(
        place_id=match.provider_place_id,
        display_name=match.display_name,
        lat=match.lat,
        lng=match.lng,
        category=match.category,
        address=match.address,
    )


class SearchService:
    """Provider-independent map location search orchestrator (FR-025, AC-104..107, AC-112)."""

    def __init__(
        self,
        *,
        provider: GeocodingProvider,
        settings: GeocodingSettings,
        cache: SearchCache | None = None,
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._cache = cache if cache is not None else SearchCache()

    def _caching_permitted(self) -> bool:
        """Gate caching on BOTH ``geocoding_cache_enabled`` AND provider ``allows_caching``."""
        if not self._settings.geocoding_cache_enabled:
            return False
        caps = getattr(self._provider, "capabilities", None)
        return isinstance(caps, ProviderCapabilities) and caps.allows_caching

    def search(
        self,
        query: str,
        *,
        lang: PreferredLanguage | None = None,
        limit: int = 5,
    ) -> LocationSearchResponse:
        normalized_query = normalize_and_validate_query(query)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > MAX_RESULT_LIMIT
        ):
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message=f"limit must be between 1 and {MAX_RESULT_LIMIT}.",
            )

        use_cache = self._caching_permitted()
        cache_key: CacheKey = (
            self._provider.name,
            normalized_query.casefold(),
            lang,
            limit,
        )

        if use_cache:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return LocationSearchResponse(
                    query=normalized_query,
                    results=list(cached),
                )

        try:
            raw_matches = self._provider.search(normalized_query, lang=lang, limit=limit)
        except GeocodingProviderQuotaError as exc:
            details = (
                {"retry_after_seconds": exc.retry_after_seconds}
                if exc.retry_after_seconds is not None
                else None
            )
            raise AppError(
                status_code=429,
                code=ErrorCode.GEOCODING_PROVIDER_QUOTA.value,
                message="Location search quota temporarily exceeded. Please try again later.",
                details=details,
            ) from exc
        except GeocodingProviderError as exc:
            raise AppError(
                status_code=503,
                code=ErrorCode.GEOCODING_PROVIDER_ERROR.value,
                message=(
                    "Location search service is temporarily unavailable. "
                    "Please try again later."
                ),
            ) from exc

        results = [_map_match_to_schema(match) for match in raw_matches[:limit]]

        if use_cache:
            self._cache.set(
                cache_key,
                results,
                ttl_seconds=self._settings.geocoding_cache_ttl_s,
                max_entries=self._settings.geocoding_cache_max_entries,
            )

        return LocationSearchResponse(
            query=normalized_query,
            results=results,
        )


__all__ = [
    "CacheKey",
    "MAX_QUERY_LENGTH",
    "MAX_RESULT_LIMIT",
    "SearchCache",
    "SearchService",
    "normalize_and_validate_query",
]
