"""Deterministic strong ETags, RFC 9110 If-None-Match matching, and TTL cache (T-018).

Implements ARCHITECTURE.md §4.13 and SPEC AC-41, AC-86:
- Deterministic strong ETag bound strictly to ``(endpoint, graph_revision, representation_params)``.
- RFC 9110 §13.1.2 / §8.8.3.2 ``If-None-Match`` weak comparison supporting quoted strong tags,
  ``W/`` weak tags, comma-separated tag lists (quote-aware), and ``*``.
- Thread-safe bounded in-process TTL cache (600 s monotonic lifetime, LRU eviction) keyed strictly
  by ``(graph_revision, endpoint, representation_params)``.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

AdminNetworkEndpoint = Literal["edges", "nodes"]
RepresentationParams = tuple[tuple[str, str], ...]
AdminNetworkCacheKey = tuple[int, AdminNetworkEndpoint, RepresentationParams]

ADMIN_NETWORK_CACHE_TTL_SECONDS: float = 600.0
ADMIN_NETWORK_CACHE_MAX_ENTRIES: int = 16
ADMIN_NETWORK_CACHE_CONTROL: str = "private, no-cache"


def normalize_representation_params(
    params: RepresentationParams = (),
) -> RepresentationParams:
    """Return a canonical, deterministically sorted tuple of representation parameters."""
    if not params:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in params))


def build_admin_network_etag(
    endpoint: AdminNetworkEndpoint,
    graph_revision: int,
    representation_params: RepresentationParams = (),
) -> str:
    """Build a deterministic strong RFC 9110 ETag for an admin network snapshot."""
    if (
        isinstance(graph_revision, bool)
        or not isinstance(graph_revision, int)
        or graph_revision < 0
    ):
        raise ValueError("graph_revision must be a non-negative integer.")
    if endpoint not in ("edges", "nodes"):
        raise ValueError(f"Unsupported admin network endpoint: {endpoint!r}")

    normalized_params = normalize_representation_params(representation_params)
    if not normalized_params:
        return f'"admin-network-{endpoint}-v1-r{graph_revision}"'

    canonical = "&".join(f"{k}={v}" for k, v in normalized_params)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f'"admin-network-{endpoint}-v1-r{graph_revision}-p{digest}"'


def _extract_opaque_tag(token: str) -> str | None:
    """Extract the quoted opaque-tag from a single RFC 9110 entity-tag token.

    Returns ``None`` if the token is not a syntactically valid entity-tag.
    Per RFC 9110 §8.8.3, the weak indicator ``W/`` is case-sensitive.
    """
    cleaned = token.strip()
    if not cleaned:
        return None
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:]
    if len(cleaned) < 2 or not (cleaned.startswith('"') and cleaned.endswith('"')):
        return None
    inner = cleaned[1:-1]
    # RFC 9110 etagc excludes DQUOTE (0x22) and control characters (<= 0x1F, 0x7F).
    if any(ch == '"' or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in inner):
        return None
    return cleaned


def _split_etag_list(header_value: str) -> list[str] | None:
    """Split a comma-separated RFC 9110 If-None-Match header outside double quotes.

    Returns ``None`` if quotes are unbalanced.
    """
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in header_value:
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == "," and not in_quotes:
            tokens.append("".join(current))
            current = []
        else:
            current.append(ch)
    if in_quotes:
        return None
    tokens.append("".join(current))
    return tokens


def if_none_match_matches(header_value: str | None, current_etag: str) -> bool:
    """Evaluate RFC 9110 §13.1.2 ``If-None-Match`` using weak entity-tag comparison.

    Supports:
    - Wildcard ``*``
    - Exact strong ETag (``"..."``)
    - Weak ETag (``W/"..."``, case-sensitive prefix per RFC 9110 §8.8.3)
    - Comma-separated lists of strong and/or weak ETags
    """
    if header_value is None:
        return False
    stripped = header_value.strip()
    if not stripped:
        return False
    if stripped == "*":
        return True

    target_opaque = _extract_opaque_tag(current_etag)
    if target_opaque is None:
        return False

    tokens = _split_etag_list(stripped)
    if tokens is None:
        return False

    for token in tokens:
        candidate_opaque = _extract_opaque_tag(token)
        if candidate_opaque is not None and candidate_opaque == target_opaque:
            return True
    return False


@dataclass(frozen=True, slots=True)
class CachedNetworkPayload:
    """Immutable cached UTF-8 GeoJSON payload paired with its deterministic ETag."""

    etag: str
    body: bytes
    expires_at: float


class AdminNetworkCache:
    """Thread-safe bounded in-process TTL cache keyed by ``(rev, endpoint, params)``."""

    def __init__(
        self,
        *,
        ttl_seconds: float = ADMIN_NETWORK_CACHE_TTL_SECONDS,
        max_entries: int = ADMIN_NETWORK_CACHE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(ttl_seconds, bool) or ttl_seconds <= 0.0:
            raise ValueError("ttl_seconds must be a positive number.")
        if isinstance(max_entries, bool) or max_entries < 1:
            raise ValueError("max_entries must be a positive integer.")
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = int(max_entries)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[AdminNetworkCacheKey, CachedNetworkPayload] = OrderedDict()

    @property
    def ttl_seconds(self) -> float:
        """Configured maximum lifetime in seconds."""
        return self._ttl_seconds

    @property
    def max_entries(self) -> int:
        """Configured maximum number of cached entries."""
        return self._max_entries

    def _prune_expired_locked(self, now: float) -> None:
        expired_keys = [key for key, entry in self._entries.items() if entry.expires_at <= now]
        for key in expired_keys:
            self._entries.pop(key, None)

    def get(self, key: AdminNetworkCacheKey) -> CachedNetworkPayload | None:
        """Return a non-expired cached payload and refresh its LRU position, or ``None``."""
        with self._lock:
            now = self._clock()
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return entry

    def set(
        self,
        key: AdminNetworkCacheKey,
        *,
        etag: str,
        body: bytes,
    ) -> CachedNetworkPayload:
        """Insert or update a cached payload, pruning expired items and enforcing max size."""
        with self._lock:
            now = self._clock()
            self._prune_expired_locked(now)
            payload = CachedNetworkPayload(
                etag=etag,
                body=body,
                expires_at=now + self._ttl_seconds,
            )
            self._entries[key] = payload
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            return payload

    def clear(self) -> None:
        """Evict all cached entries."""
        with self._lock:
            self._entries.clear()

    def size(self) -> int:
        """Return current number of non-expired entries."""
        with self._lock:
            self._prune_expired_locked(self._clock())
            return len(self._entries)


_ADMIN_NETWORK_CACHE = AdminNetworkCache(
    ttl_seconds=ADMIN_NETWORK_CACHE_TTL_SECONDS,
    max_entries=ADMIN_NETWORK_CACHE_MAX_ENTRIES,
)


def get_admin_network_cache() -> AdminNetworkCache:
    """Return the process-wide admin network TTL cache singleton."""
    return _ADMIN_NETWORK_CACHE


def reset_admin_network_cache() -> None:
    """Clear the process-wide admin network TTL cache (for deterministic tests)."""
    _ADMIN_NETWORK_CACHE.clear()


__all__ = [
    "ADMIN_NETWORK_CACHE_CONTROL",
    "ADMIN_NETWORK_CACHE_MAX_ENTRIES",
    "ADMIN_NETWORK_CACHE_TTL_SECONDS",
    "AdminNetworkCache",
    "AdminNetworkCacheKey",
    "AdminNetworkEndpoint",
    "CachedNetworkPayload",
    "RepresentationParams",
    "build_admin_network_etag",
    "get_admin_network_cache",
    "if_none_match_matches",
    "normalize_representation_params",
    "reset_admin_network_cache",
]
