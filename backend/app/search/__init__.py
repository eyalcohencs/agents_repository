"""Backend map location search package (T-030)."""

from __future__ import annotations

from app.search.router import (
    get_geocoding_provider,
    get_search_service,
    reset_search_limiters,
    router,
    search_map_locations,
)
from app.search.service import (
    MAX_QUERY_LENGTH,
    MAX_RESULT_LIMIT,
    SearchCache,
    SearchService,
    normalize_and_validate_query,
)

__all__ = [
    "MAX_QUERY_LENGTH",
    "MAX_RESULT_LIMIT",
    "SearchCache",
    "SearchService",
    "get_geocoding_provider",
    "get_search_service",
    "normalize_and_validate_query",
    "reset_search_limiters",
    "router",
    "search_map_locations",
]
