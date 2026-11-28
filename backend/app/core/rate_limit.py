"""In-process abuse protection: rate/concurrency limits, draft quota & statement timeout (AC-88).

Single-VPS compatible (no Redis):
- Thread-safe ``SlidingWindowRateLimiter`` with monotonic clock injection and bounded
  stale-bucket pruning.
- Thread-safe ``ConcurrencyLimiter`` with guaranteed slot release.
- ``RateLimitMiddleware`` (pure ASGI middleware) covering all required auth and core APIs,
  plus FastAPI ``Depends`` factories ``rate_limit(...)`` and ``concurrency_limit(...)``.
- ``enforce_active_draft_limit`` (``429 ErrorCode.DRAFT_LIMIT_EXCEEDED``) locking the user row
  before counting unexpired ``DRAFT`` rows.
- ``set_local_statement_timeout`` safely issuing transaction-local PostgreSQL statement timeout.
"""

from __future__ import annotations

import ipaddress
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Receive, Scope, Send

from app.contracts.common import ErrorCode, UploadStatus
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.models import Upload, User

MAX_STATEMENT_TIMEOUT_MS = 2_147_483_647
DEFAULT_RATE_LIMIT_MESSAGE = "Too many requests. Please wait before trying again."
DEFAULT_CONCURRENCY_LIMIT_MESSAGE = (
    "Too many concurrent requests in progress. Please wait and retry."
)

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True, slots=True)
class EndpointRatePolicy:
    """Rate and optional concurrency limit policy for an HTTP endpoint."""

    name: str
    method: str
    path_pattern: re.Pattern[str]
    max_requests: int
    window_seconds: float
    max_concurrent: int | None = None
    scope: Literal["ip", "user_or_ip"] = "user_or_ip"

    def matches(self, method: str, path: str) -> bool:
        """Return ``True`` when the normalized HTTP method and path match this policy."""
        normalized_path = path.rstrip("/") or "/"
        return (
            method.upper() == self.method
            and self.path_pattern.fullmatch(normalized_path) is not None
        )


class RateLimitSettings(BaseSettings):
    """Configurable per-endpoint rate/concurrency policies and trusted proxies."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    rate_limit_enabled: bool = True
    rate_limit_trusted_proxies: str = ""
    rate_limit_max_buckets: int = Field(default=10_000, ge=100, le=1_000_000)
    rate_limit_prune_interval_seconds: int = Field(default=60, ge=1, le=3_600)
    max_active_drafts_per_user: int = Field(default=5, ge=1, le=1_000)

    # POST /api/auth/login
    rate_limit_auth_login_max_requests: int = Field(default=10, ge=1, le=100_000)
    rate_limit_auth_login_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_auth_login_max_concurrent: int = Field(default=5, ge=1, le=1_000)

    # POST /api/auth/register
    rate_limit_auth_register_max_requests: int = Field(default=5, ge=1, le=100_000)
    rate_limit_auth_register_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_auth_register_max_concurrent: int = Field(default=3, ge=1, le=1_000)

    # POST /api/routes
    rate_limit_routes_max_requests: int = Field(default=30, ge=1, le=100_000)
    rate_limit_routes_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_routes_max_concurrent: int = Field(default=4, ge=1, le=1_000)

    # GET /api/network/edges
    rate_limit_network_edges_max_requests: int = Field(default=60, ge=1, le=100_000)
    rate_limit_network_edges_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_network_edges_max_concurrent: int = Field(default=6, ge=1, le=1_000)

    # POST /api/uploads/validate
    rate_limit_uploads_validate_max_requests: int = Field(default=15, ge=1, le=100_000)
    rate_limit_uploads_validate_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_uploads_validate_max_concurrent: int = Field(default=2, ge=1, le=1_000)

    # POST /api/uploads/{id}/confirm
    rate_limit_uploads_confirm_max_requests: int = Field(default=15, ge=1, le=100_000)
    rate_limit_uploads_confirm_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_uploads_confirm_max_concurrent: int = Field(default=2, ge=1, le=1_000)

    # PUT /api/network/edges/{id}/rating
    rate_limit_edge_rating_max_requests: int = Field(default=30, ge=1, le=100_000)
    rate_limit_edge_rating_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_edge_rating_max_concurrent: int = Field(default=4, ge=1, le=1_000)

    # GET /api/map/search
    rate_limit_map_search_max_requests: int = Field(default=30, ge=1, le=100_000)
    rate_limit_map_search_window_seconds: int = Field(default=60, ge=1, le=86_400)
    rate_limit_map_search_max_concurrent: int = Field(default=4, ge=1, le=1_000)

    @field_validator(
        "rate_limit_max_buckets",
        "rate_limit_prune_interval_seconds",
        "max_active_drafts_per_user",
        "rate_limit_auth_login_max_requests",
        "rate_limit_auth_login_window_seconds",
        "rate_limit_auth_login_max_concurrent",
        "rate_limit_auth_register_max_requests",
        "rate_limit_auth_register_window_seconds",
        "rate_limit_auth_register_max_concurrent",
        "rate_limit_routes_max_requests",
        "rate_limit_routes_window_seconds",
        "rate_limit_routes_max_concurrent",
        "rate_limit_network_edges_max_requests",
        "rate_limit_network_edges_window_seconds",
        "rate_limit_network_edges_max_concurrent",
        "rate_limit_uploads_validate_max_requests",
        "rate_limit_uploads_validate_window_seconds",
        "rate_limit_uploads_validate_max_concurrent",
        "rate_limit_uploads_confirm_max_requests",
        "rate_limit_uploads_confirm_window_seconds",
        "rate_limit_uploads_confirm_max_concurrent",
        "rate_limit_edge_rating_max_requests",
        "rate_limit_edge_rating_window_seconds",
        "rate_limit_edge_rating_max_concurrent",
        "rate_limit_map_search_max_requests",
        "rate_limit_map_search_window_seconds",
        "rate_limit_map_search_max_concurrent",
        mode="before",
    )
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric rate limit settings.")
        return value

    @field_validator("rate_limit_trusted_proxies", mode="after")
    @classmethod
    def _validate_trusted_proxies(cls, value: str) -> str:
        for entry in value.split(","):
            cleaned = entry.strip()
            if cleaned:
                ipaddress.ip_network(cleaned, strict=False)
        return value

    def parsed_trusted_proxies(self) -> tuple[str, ...]:
        """Return non-empty trimmed proxy IP/CIDR entries configured for XFF extraction."""
        if not self.rate_limit_trusted_proxies.strip():
            return ()
        return tuple(
            entry.strip()
            for entry in self.rate_limit_trusted_proxies.split(",")
            if entry.strip()
        )

    def build_default_policies(self) -> tuple[EndpointRatePolicy, ...]:
        """Build default policies covering all AC-88 auth and core API endpoints."""
        return (
            EndpointRatePolicy(
                name="auth_login",
                method="POST",
                path_pattern=re.compile(r"^/api/auth/login$"),
                max_requests=self.rate_limit_auth_login_max_requests,
                window_seconds=float(self.rate_limit_auth_login_window_seconds),
                max_concurrent=self.rate_limit_auth_login_max_concurrent,
                scope="ip",
            ),
            EndpointRatePolicy(
                name="auth_register",
                method="POST",
                path_pattern=re.compile(r"^/api/auth/register$"),
                max_requests=self.rate_limit_auth_register_max_requests,
                window_seconds=float(self.rate_limit_auth_register_window_seconds),
                max_concurrent=self.rate_limit_auth_register_max_concurrent,
                scope="ip",
            ),
            EndpointRatePolicy(
                name="routes_create",
                method="POST",
                path_pattern=re.compile(r"^/api/routes$"),
                max_requests=self.rate_limit_routes_max_requests,
                window_seconds=float(self.rate_limit_routes_window_seconds),
                max_concurrent=self.rate_limit_routes_max_concurrent,
                scope="user_or_ip",
            ),
            EndpointRatePolicy(
                name="network_edges",
                method="GET",
                path_pattern=re.compile(r"^/api/network/edges$"),
                max_requests=self.rate_limit_network_edges_max_requests,
                window_seconds=float(self.rate_limit_network_edges_window_seconds),
                max_concurrent=self.rate_limit_network_edges_max_concurrent,
                scope="user_or_ip",
            ),
            EndpointRatePolicy(
                name="uploads_validate",
                method="POST",
                path_pattern=re.compile(r"^/api/uploads/validate$"),
                max_requests=self.rate_limit_uploads_validate_max_requests,
                window_seconds=float(self.rate_limit_uploads_validate_window_seconds),
                max_concurrent=self.rate_limit_uploads_validate_max_concurrent,
                scope="user_or_ip",
            ),
            EndpointRatePolicy(
                name="uploads_confirm",
                method="POST",
                path_pattern=re.compile(r"^/api/uploads/[^/]+/confirm$"),
                max_requests=self.rate_limit_uploads_confirm_max_requests,
                window_seconds=float(self.rate_limit_uploads_confirm_window_seconds),
                max_concurrent=self.rate_limit_uploads_confirm_max_concurrent,
                scope="user_or_ip",
            ),
            EndpointRatePolicy(
                name="edge_rating",
                method="PUT",
                path_pattern=re.compile(r"^/api/network/edges/[^/]+/rating$"),
                max_requests=self.rate_limit_edge_rating_max_requests,
                window_seconds=float(self.rate_limit_edge_rating_window_seconds),
                max_concurrent=self.rate_limit_edge_rating_max_concurrent,
                scope="user_or_ip",
            ),
            EndpointRatePolicy(
                name="map_search",
                method="GET",
                path_pattern=re.compile(r"^/api/map/search$"),
                max_requests=self.rate_limit_map_search_max_requests,
                window_seconds=float(self.rate_limit_map_search_window_seconds),
                max_concurrent=self.rate_limit_map_search_max_concurrent,
                scope="user_or_ip",
            ),
        )


@lru_cache(maxsize=1)
def get_rate_limit_settings() -> RateLimitSettings:
    """Return cached rate-limiting settings."""
    return RateLimitSettings()


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Result of evaluating a sliding-window rate limit for one request."""

    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


@dataclass(slots=True)
class _WindowBucket:
    timestamps: deque[float]
    window_seconds: float
    last_seen: float


class SlidingWindowRateLimiter:
    """Thread-safe in-process sliding-window rate limiter with stale-bucket pruning."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        max_buckets: int = 10_000,
        prune_interval_seconds: float = 60.0,
    ) -> None:
        if isinstance(max_buckets, bool) or not isinstance(max_buckets, int) or max_buckets <= 0:
            raise ValueError("max_buckets must be a positive integer.")
        if (
            isinstance(prune_interval_seconds, bool)
            or not math.isfinite(prune_interval_seconds)
            or prune_interval_seconds <= 0.0
        ):
            raise ValueError("prune_interval_seconds must be a finite positive number.")

        self._clock: Callable[[], float] = clock or time.monotonic
        self._max_buckets = max_buckets
        self._prune_interval_seconds = float(prune_interval_seconds)
        self._lock = threading.Lock()
        self._buckets: dict[str, _WindowBucket] = {}
        self._last_prune_at: float = self._clock()

    @property
    def bucket_count(self) -> int:
        """Return number of tracked keys currently retained in memory."""
        with self._lock:
            return len(self._buckets)

    def reset(self) -> None:
        """Clear all tracked rate-limit buckets."""
        with self._lock:
            self._buckets.clear()
            self._last_prune_at = self._clock()

    def _prune_stale_locked(self, now: float) -> None:
        expired_keys: list[str] = []
        for key, bucket in self._buckets.items():
            cutoff = now - bucket.window_seconds
            while bucket.timestamps and bucket.timestamps[0] <= cutoff:
                bucket.timestamps.popleft()
            if not bucket.timestamps:
                expired_keys.append(key)

        for key in expired_keys:
            del self._buckets[key]

        # Enforce hard bucket cap to bound memory under high-cardinality IP floods.
        if len(self._buckets) >= self._max_buckets:
            overflow = len(self._buckets) - self._max_buckets + 1
            oldest_keys = sorted(
                self._buckets.keys(),
                key=lambda k: self._buckets[k].last_seen,
            )[:overflow]
            for key in oldest_keys:
                del self._buckets[key]

        self._last_prune_at = now

    def check_and_record(
        self,
        key: str,
        *,
        max_requests: int,
        window_seconds: float,
    ) -> RateLimitDecision:
        """Evaluate ``key`` against ``max_requests`` / ``window_seconds`` and record if allowed."""
        if not isinstance(key, str) or not key:
            raise ValueError("Rate limit key must be a non-empty string.")
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests <= 0:
            raise ValueError("max_requests must be a positive integer.")
        if (
            isinstance(window_seconds, bool)
            or not math.isfinite(window_seconds)
            or window_seconds <= 0.0
        ):
            raise ValueError("window_seconds must be a finite positive number.")

        with self._lock:
            now = self._clock()
            if (
                now - self._last_prune_at >= self._prune_interval_seconds
                or len(self._buckets) >= self._max_buckets
            ):
                self._prune_stale_locked(now)

            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _WindowBucket(
                    timestamps=deque(),
                    window_seconds=float(window_seconds),
                    last_seen=now,
                )
                self._buckets[key] = bucket
            else:
                bucket.window_seconds = float(window_seconds)
                bucket.last_seen = now

            cutoff = now - float(window_seconds)
            while bucket.timestamps and bucket.timestamps[0] <= cutoff:
                bucket.timestamps.popleft()

            if len(bucket.timestamps) >= max_requests:
                wait_seconds = bucket.timestamps[0] + float(window_seconds) - now
                retry_after = max(1, math.ceil(wait_seconds))
                return RateLimitDecision(
                    allowed=False,
                    limit=max_requests,
                    remaining=0,
                    retry_after_seconds=retry_after,
                )

            bucket.timestamps.append(now)
            remaining = max(0, max_requests - len(bucket.timestamps))
            return RateLimitDecision(
                allowed=True,
                limit=max_requests,
                remaining=remaining,
                retry_after_seconds=0,
            )


class ConcurrencyLimiter:
    """Thread-safe per-key in-flight concurrency limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, int] = {}

    def try_acquire(self, key: str, *, max_concurrent: int) -> bool:
        """Attempt to acquire an in-flight slot for ``key``, returning ``False`` when full."""
        if not isinstance(key, str) or not key:
            raise ValueError("Concurrency limit key must be a non-empty string.")
        if (
            isinstance(max_concurrent, bool)
            or not isinstance(max_concurrent, int)
            or max_concurrent <= 0
        ):
            raise ValueError("max_concurrent must be a positive integer.")

        with self._lock:
            current = self._active.get(key, 0)
            if current >= max_concurrent:
                return False
            self._active[key] = current + 1
            return True

    def release(self, key: str) -> None:
        """Release one in-flight slot for ``key`` and prune empty entries."""
        with self._lock:
            current = self._active.get(key, 0)
            if current <= 1:
                self._active.pop(key, None)
            else:
                self._active[key] = current - 1

    def active_count(self, key: str) -> int:
        """Return current active in-flight count for ``key``."""
        with self._lock:
            return self._active.get(key, 0)

    def reset(self) -> None:
        """Clear all active counters."""
        with self._lock:
            self._active.clear()

    @contextmanager
    def limit(self, key: str, *, max_concurrent: int) -> Iterator[bool]:
        """Context manager acquiring a concurrency slot and guaranteeing release."""
        acquired = self.try_acquire(key, max_concurrent=max_concurrent)
        try:
            yield acquired
        finally:
            if acquired:
                self.release(key)


class RateLimitExceededError(AppError):
    """Typed HTTP 429 error carrying ``Retry-After`` metadata for dependency handlers."""

    def __init__(
        self,
        *,
        retry_after_seconds: int = 1,
        message: str = DEFAULT_RATE_LIMIT_MESSAGE,
    ) -> None:
        bounded_retry = max(1, int(retry_after_seconds))
        self.retry_after_seconds = bounded_retry
        self.headers: dict[str, str] = {"Retry-After": str(bounded_retry)}
        super().__init__(
            status_code=429,
            code=ErrorCode.RATE_LIMITED.value,
            message=message,
            details={"retry_after_seconds": bounded_retry},
        )


def build_rate_limit_response(
    retry_after_seconds: int,
    *,
    message: str = DEFAULT_RATE_LIMIT_MESSAGE,
) -> JSONResponse:
    """Build standard HTTP 429 JSON error envelope with ``Retry-After`` header."""
    bounded_retry = max(1, int(retry_after_seconds))
    return JSONResponse(
        status_code=429,
        content={
            "code": ErrorCode.RATE_LIMITED.value,
            "message": message,
            "details": {"retry_after_seconds": bounded_retry},
        },
        headers={"Retry-After": str(bounded_retry)},
    )


def register_rate_limit_exception_handler(app: FastAPI) -> None:
    """Register exception handler emitting HTTP 429 JSON envelope + ``Retry-After`` header."""

    @app.exception_handler(RateLimitExceededError)
    async def _handle_rate_limit_exceeded(
        _request: Request,
        exc: RateLimitExceededError,
    ) -> JSONResponse:
        return build_rate_limit_response(
            retry_after_seconds=exc.retry_after_seconds,
            message=exc.message,
        )


def _parse_trusted_networks(trusted_proxies: Sequence[str]) -> tuple[IPNetwork, ...]:
    networks: list[IPNetwork] = []
    for raw_entry in trusted_proxies:
        cleaned = raw_entry.strip()
        if not cleaned:
            continue
        networks.append(ipaddress.ip_network(cleaned, strict=False))
    return tuple(networks)


def _parse_ip(raw_ip: str | None) -> IPAddress | None:
    if not raw_ip:
        return None
    cleaned = raw_ip.strip()
    if not cleaned:
        return None
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _is_trusted_ip(ip: IPAddress, trusted_networks: Sequence[IPNetwork]) -> bool:
    return any(ip in network for network in trusted_networks)


def extract_client_ip(
    peer_host: str | None,
    x_forwarded_for: str | None = None,
    trusted_proxies: Sequence[str] = (),
) -> str:
    """Extract client IP safely without trusting spoofed ``X-Forwarded-For`` headers.

    ``X-Forwarded-For`` is inspected ONLY when ``peer_host`` belongs to an explicitly
    configured trusted proxy IP/CIDR. When trusted, hops are walked right-to-left and
    the first untrusted valid IP address is returned.
    """
    fallback_peer = (peer_host or "").strip() or "unknown"
    trusted_networks = _parse_trusted_networks(trusted_proxies)
    if not trusted_networks or not x_forwarded_for:
        return fallback_peer

    peer_ip = _parse_ip(peer_host)
    if peer_ip is None or not _is_trusted_ip(peer_ip, trusted_networks):
        return fallback_peer

    forwarded_ips: list[IPAddress] = []
    for raw_hop in x_forwarded_for.split(","):
        parsed = _parse_ip(raw_hop)
        if parsed is not None:
            forwarded_ips.append(parsed)

    if not forwarded_ips:
        return fallback_peer

    for candidate in reversed(forwarded_ips):
        if not _is_trusted_ip(candidate, trusted_networks):
            return str(candidate)

    return str(forwarded_ips[0])


def _extract_state_user_id(state_obj: Any) -> int | None:
    if state_obj is None:
        return None
    if isinstance(state_obj, dict):
        user_id = state_obj.get("user_id")
        if isinstance(user_id, int) and not isinstance(user_id, bool):
            return user_id
        user = state_obj.get("user")
    else:
        user_id = getattr(state_obj, "user_id", None)
        if isinstance(user_id, int) and not isinstance(user_id, bool):
            return user_id
        user = getattr(state_obj, "user", None)

    if user is not None:
        uid = getattr(user, "id", None)
        if isinstance(uid, int) and not isinstance(uid, bool):
            return uid
    return None


def _get_header_from_scope(scope: Scope, target_name: bytes) -> str | None:
    for raw_name, raw_value in scope.get("headers", ()):
        if raw_name.lower() == target_name:
            return str(raw_value.decode("latin-1"))
    return None


def _resolve_request_subject(
    request: Request,
    *,
    scope_mode: Literal["ip", "user_or_ip"] = "user_or_ip",
    trusted_proxies: Sequence[str] = (),
    key_func: Callable[[Request], str] | None = None,
) -> str:
    if key_func is not None:
        return key_func(request)

    if scope_mode == "user_or_ip":
        user_id = _extract_state_user_id(request.state)
        if user_id is not None:
            return f"user:{user_id}"

    peer_host = request.client.host if request.client is not None else None
    client_ip = extract_client_ip(
        peer_host,
        request.headers.get("x-forwarded-for"),
        trusted_proxies=trusted_proxies,
    )
    return f"ip:{client_ip}"


class RateLimitMiddleware:
    """Pure ASGI middleware enforcing per-endpoint sliding-window and concurrency limits."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: RateLimitSettings | None = None,
        policies: Sequence[EndpointRatePolicy] | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        concurrency_limiter: ConcurrencyLimiter | None = None,
        subject_resolver: Callable[[Scope, EndpointRatePolicy], str] | None = None,
    ) -> None:
        self._app = app
        self._settings = settings or get_rate_limit_settings()
        self._policies: tuple[EndpointRatePolicy, ...] = (
            tuple(policies) if policies is not None else self._settings.build_default_policies()
        )
        self._trusted_proxies = self._settings.parsed_trusted_proxies()
        self._rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            max_buckets=self._settings.rate_limit_max_buckets,
            prune_interval_seconds=float(self._settings.rate_limit_prune_interval_seconds),
        )
        self._concurrency_limiter = concurrency_limiter or ConcurrencyLimiter()
        self._subject_resolver = subject_resolver

    def _match_policy(self, method: str, path: str) -> EndpointRatePolicy | None:
        for policy in self._policies:
            if policy.matches(method, path):
                return policy
        return None

    def _resolve_subject(self, scope: Scope, policy: EndpointRatePolicy) -> str:
        if self._subject_resolver is not None:
            return self._subject_resolver(scope, policy)

        if policy.scope == "user_or_ip":
            user_id = _extract_state_user_id(scope.get("state"))
            if user_id is not None:
                return f"user:{user_id}"

        client = scope.get("client")
        peer_host = client[0] if isinstance(client, (tuple, list)) and client else None
        xff = _get_header_from_scope(scope, b"x-forwarded-for")
        client_ip = extract_client_ip(
            peer_host,
            xff,
            trusted_proxies=self._trusted_proxies,
        )
        return f"ip:{client_ip}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not self._settings.rate_limit_enabled:
            await self._app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/"))
        policy = self._match_policy(method, path)
        if policy is None:
            await self._app(scope, receive, send)
            return

        subject = self._resolve_subject(scope, policy)
        bucket_key = f"{policy.name}:{subject}"

        decision = self._rate_limiter.check_and_record(
            bucket_key,
            max_requests=policy.max_requests,
            window_seconds=policy.window_seconds,
        )
        if not decision.allowed:
            response = build_rate_limit_response(
                retry_after_seconds=decision.retry_after_seconds,
            )
            await response(scope, receive, send)
            return

        acquired = False
        if policy.max_concurrent is not None:
            acquired = self._concurrency_limiter.try_acquire(
                bucket_key,
                max_concurrent=policy.max_concurrent,
            )
            if not acquired:
                response = build_rate_limit_response(
                    retry_after_seconds=1,
                    message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
                )
                await response(scope, receive, send)
                return

        try:
            await self._app(scope, receive, send)
        except RateLimitExceededError as exc:
            response = build_rate_limit_response(
                retry_after_seconds=exc.retry_after_seconds,
                message=exc.message,
            )
            await response(scope, receive, send)
        finally:
            if acquired:
                self._concurrency_limiter.release(bucket_key)


def rate_limit(
    scope_name: str,
    *,
    max_requests: int,
    window_seconds: float,
    limiter: SlidingWindowRateLimiter | None = None,
    scope_mode: Literal["ip", "user_or_ip"] = "user_or_ip",
    key_func: Callable[[Request], str] | None = None,
    trusted_proxies: Sequence[str] = (),
) -> Callable[[Request], None]:
    """FastAPI ``Depends`` factory enforcing a sliding-window rate limit."""
    if not isinstance(scope_name, str) or not scope_name.strip():
        raise ValueError("scope_name must be a non-empty string.")
    if isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests <= 0:
        raise ValueError("max_requests must be a positive integer.")
    if (
        isinstance(window_seconds, bool)
        or not math.isfinite(window_seconds)
        or window_seconds <= 0.0
    ):
        raise ValueError("window_seconds must be a finite positive number.")

    effective_limiter = limiter if limiter is not None else SlidingWindowRateLimiter()
    proxy_tuple = tuple(trusted_proxies)

    def _dependency(request: Request) -> None:
        subject = _resolve_request_subject(
            request,
            scope_mode=scope_mode,
            trusted_proxies=proxy_tuple,
            key_func=key_func,
        )
        decision = effective_limiter.check_and_record(
            f"{scope_name}:{subject}",
            max_requests=max_requests,
            window_seconds=window_seconds,
        )
        if not decision.allowed:
            raise RateLimitExceededError(
                retry_after_seconds=decision.retry_after_seconds,
            )

    return _dependency


def concurrency_limit(
    scope_name: str,
    *,
    max_concurrent: int,
    limiter: ConcurrencyLimiter | None = None,
    scope_mode: Literal["ip", "user_or_ip"] = "user_or_ip",
    key_func: Callable[[Request], str] | None = None,
    trusted_proxies: Sequence[str] = (),
) -> Callable[[Request], Iterator[None]]:
    """FastAPI ``Depends`` factory enforcing a per-key in-flight concurrency cap."""
    if not isinstance(scope_name, str) or not scope_name.strip():
        raise ValueError("scope_name must be a non-empty string.")
    if (
        isinstance(max_concurrent, bool)
        or not isinstance(max_concurrent, int)
        or max_concurrent <= 0
    ):
        raise ValueError("max_concurrent must be a positive integer.")

    effective_limiter = limiter if limiter is not None else ConcurrencyLimiter()
    proxy_tuple = tuple(trusted_proxies)

    def _dependency(request: Request) -> Iterator[None]:
        subject = _resolve_request_subject(
            request,
            scope_mode=scope_mode,
            trusted_proxies=proxy_tuple,
            key_func=key_func,
        )
        key = f"{scope_name}:{subject}"
        if not effective_limiter.try_acquire(key, max_concurrent=max_concurrent):
            raise RateLimitExceededError(
                retry_after_seconds=1,
                message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
            )
        try:
            yield
        finally:
            effective_limiter.release(key)

    return _dependency


def enforce_active_draft_limit(
    session: Session,
    user_id: int,
    max_active_drafts: int | None = None,
    *,
    now: datetime | None = None,
) -> int:
    """Lock ``user_id`` row and enforce ``MAX_ACTIVE_DRAFTS_PER_USER`` (AC-88).

    Counts only non-expired ``DRAFT`` rows for ``user_id`` (expired drafts and
    confirmed/terminal uploads do not count). Raises ``AppError`` with HTTP ``429``
    and ``ErrorCode.DRAFT_LIMIT_EXCEEDED`` when the user is at or above the cap.
    Returns the current active draft count when below the limit.
    """
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("user_id must be a positive integer.")

    effective_limit = (
        get_rate_limit_settings().max_active_drafts_per_user
        if max_active_drafts is None
        else max_active_drafts
    )
    if (
        isinstance(effective_limit, bool)
        or not isinstance(effective_limit, int)
        or effective_limit <= 0
    ):
        raise ValueError("max_active_drafts must be a positive integer.")

    if now is None:
        effective_now = datetime.now(UTC)
    elif now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime.")
    else:
        effective_now = now.astimezone(UTC)

    # Serialize concurrent draft creations for this user inside the active transaction.
    session.execute(
        select(User.id).where(User.id == user_id).with_for_update()
    ).scalar_one_or_none()

    active_draft_count = int(
        session.scalar(
            select(func.count(Upload.id)).where(
                Upload.user_id == user_id,
                Upload.status == UploadStatus.DRAFT.value,
                or_(
                    Upload.draft_expires_at.is_(None),
                    Upload.draft_expires_at > effective_now,
                ),
            )
        )
        or 0
    )

    if active_draft_count >= effective_limit:
        raise AppError(
            status_code=429,
            code=ErrorCode.DRAFT_LIMIT_EXCEEDED.value,
            message=(
                f"Maximum of {effective_limit} active draft uploads reached. "
                "Please confirm or cancel an existing draft before uploading another file."
            ),
            details={
                "active_drafts": active_draft_count,
                "max_active_drafts": effective_limit,
            },
        )

    return active_draft_count


def set_local_statement_timeout(
    session: Session,
    timeout_ms: int | None = None,
) -> int:
    """Safely configure PostgreSQL transaction-local ``statement_timeout`` (AC-88).

    Validates ``timeout_ms`` is a strict positive integer (rejecting ``bool`` and
    non-positive values) and uses PostgreSQL's parameterized
    ``set_config('statement_timeout', :ms, true)`` (equivalent to ``SET LOCAL``).
    """
    effective_timeout = (
        get_settings().db_statement_timeout_ms if timeout_ms is None else timeout_ms
    )
    if (
        isinstance(effective_timeout, bool)
        or not isinstance(effective_timeout, int)
        or effective_timeout <= 0
        or effective_timeout > MAX_STATEMENT_TIMEOUT_MS
    ):
        raise ValueError(
            f"timeout_ms must be an integer between 1 and {MAX_STATEMENT_TIMEOUT_MS}."
        )

    session.execute(
        text("SELECT set_config('statement_timeout', :timeout_ms, true)"),
        {"timeout_ms": f"{effective_timeout}ms"},
    )
    return effective_timeout


__all__ = [
    "ConcurrencyLimiter",
    "DEFAULT_CONCURRENCY_LIMIT_MESSAGE",
    "DEFAULT_RATE_LIMIT_MESSAGE",
    "EndpointRatePolicy",
    "MAX_STATEMENT_TIMEOUT_MS",
    "RateLimitDecision",
    "RateLimitExceededError",
    "RateLimitMiddleware",
    "RateLimitSettings",
    "SlidingWindowRateLimiter",
    "build_rate_limit_response",
    "concurrency_limit",
    "enforce_active_draft_limit",
    "extract_client_ip",
    "get_rate_limit_settings",
    "rate_limit",
    "register_rate_limit_exception_handler",
    "set_local_statement_timeout",
]
