"""Administrative domain package (T-018: Users directory & snapshot-consistent all-data map)."""

from __future__ import annotations

from app.admin.cache import (
    ADMIN_NETWORK_CACHE_CONTROL,
    ADMIN_NETWORK_CACHE_MAX_ENTRIES,
    ADMIN_NETWORK_CACHE_TTL_SECONDS,
    AdminNetworkCache,
    build_admin_network_etag,
    get_admin_network_cache,
    if_none_match_matches,
    reset_admin_network_cache,
)
from app.admin.router import router
from app.admin.service import (
    AdminNetworkSnapshotResult,
    fetch_admin_network_edges,
    fetch_admin_network_nodes,
    list_admin_users,
)

__all__ = [
    "ADMIN_NETWORK_CACHE_CONTROL",
    "ADMIN_NETWORK_CACHE_MAX_ENTRIES",
    "ADMIN_NETWORK_CACHE_TTL_SECONDS",
    "AdminNetworkCache",
    "AdminNetworkSnapshotResult",
    "build_admin_network_etag",
    "fetch_admin_network_edges",
    "fetch_admin_network_nodes",
    "get_admin_network_cache",
    "if_none_match_matches",
    "list_admin_users",
    "reset_admin_network_cache",
    "router",
]
