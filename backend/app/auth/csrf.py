"""Standalone ASGI CSRF protection middleware enforcing Origin + X-Requested-With (T-010)."""

from __future__ import annotations

from collections.abc import Iterable

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth.config import AuthSettings, build_same_origin, get_auth_settings, normalize_origin
from app.contracts.common import ErrorCode
from app.core.errors import ErrorResponse

SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_VALID_PROTOCOLS: frozenset[str] = frozenset({"http", "https"})


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in value)


def _decode_ascii_header(raw: bytes) -> str | None:
    try:
        decoded = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if _has_control_chars(decoded):
        return None
    return decoded


def _csrf_error_response() -> JSONResponse:
    payload = ErrorResponse(
        code=ErrorCode.CSRF_VALIDATION_FAILED.value,
        message="CSRF validation failed.",
    ).model_dump(exclude_none=True)
    return JSONResponse(status_code=403, content=payload)


class CSRFMiddleware:
    """Pure ASGI middleware enforcing CSRF defense-in-depth on all unsafe HTTP methods.

    For every HTTP method outside ``{GET, HEAD, OPTIONS, TRACE}`` (including ``POST``,
    ``PUT``, ``PATCH``, ``DELETE``), requires:
    1. A single non-empty ``X-Requested-With`` header without control characters.
    2. A single valid ``Origin`` header (never ``null``, never wildcard, never path/userinfo)
       matching either a configured allowed origin or the request's same-origin
       ``scheme://host[:port]`` derived from ``Host`` and (non-downgraded) reverse-proxy
       ``X-Forwarded-Proto``.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_origins: Iterable[str] | None = None,
        auth_settings: AuthSettings | None = None,
        trust_forwarded_proto: bool = True,
    ) -> None:
        self.app = app
        self.trust_forwarded_proto = trust_forwarded_proto

        if allowed_origins is not None:
            normalized: set[str] = set()
            for raw_origin in allowed_origins:
                parsed = normalize_origin(raw_origin)
                if parsed is None:
                    raise ValueError(f"Invalid CSRF allowed origin: {raw_origin!r}.")
                normalized.add(parsed)
            self._allowed_origins: frozenset[str] = frozenset(normalized)
        elif auth_settings is not None:
            self._allowed_origins = frozenset(auth_settings.csrf_allowed_origins)
        else:
            self._allowed_origins = frozenset(get_auth_settings().csrf_allowed_origins)

    @property
    def allowed_origins(self) -> frozenset[str]:
        """Return the immutable normalized set of explicitly allowed origins."""
        return self._allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "")).upper()
        if method in SAFE_HTTP_METHODS:
            await self.app(scope, receive, send)
            return

        if not self._is_request_valid(scope):
            response = _csrf_error_response()
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)

    def _is_request_valid(self, scope: Scope) -> bool:
        x_requested_with_values: list[bytes] = []
        origin_values: list[bytes] = []
        host_values: list[bytes] = []
        forwarded_proto_values: list[bytes] = []

        for raw_name, raw_value in scope.get("headers", ()):
            name = raw_name.lower()
            if name == b"x-requested-with":
                x_requested_with_values.append(raw_value)
            elif name == b"origin":
                origin_values.append(raw_value)
            elif name == b"host":
                host_values.append(raw_value)
            elif name == b"x-forwarded-proto":
                forwarded_proto_values.append(raw_value)

        # 1. Require a single non-empty X-Requested-With header.
        if len(x_requested_with_values) != 1:
            return False
        x_req_with = _decode_ascii_header(x_requested_with_values[0])
        if x_req_with is None or not x_req_with.strip():
            return False

        # 2. Require a single syntactically valid Origin header.
        if len(origin_values) != 1:
            return False
        raw_origin = _decode_ascii_header(origin_values[0])
        if raw_origin is None:
            return False
        normalized_origin = normalize_origin(raw_origin)
        if normalized_origin is None:
            return False

        # 3. Reject ambiguous/smuggled Host or X-Forwarded-Proto headers.
        if len(host_values) > 1:
            return False
        effective_scheme = self._resolve_effective_scheme(scope, forwarded_proto_values)
        if effective_scheme is None:
            return False

        expected_same_origin: str | None = None
        if len(host_values) == 1:
            raw_host = _decode_ascii_header(host_values[0])
            if raw_host is None:
                return False
            expected_same_origin = build_same_origin(effective_scheme, raw_host)
            if expected_same_origin is None:
                return False

        if normalized_origin in self._allowed_origins:
            return True

        return expected_same_origin is not None and normalized_origin == expected_same_origin

    def _resolve_effective_scheme(
        self,
        scope: Scope,
        forwarded_proto_values: list[bytes],
    ) -> str | None:
        scope_scheme = str(scope.get("scheme", "http")).lower()
        if scope_scheme not in _VALID_PROTOCOLS:
            return None

        if not self.trust_forwarded_proto or not forwarded_proto_values:
            return scope_scheme

        if len(forwarded_proto_values) != 1:
            return None

        raw_proto = _decode_ascii_header(forwarded_proto_values[0])
        if raw_proto is None:
            return None

        proto = raw_proto.strip().lower()
        if proto not in _VALID_PROTOCOLS:
            return None

        # Never permit a forwarded header to downgrade a direct HTTPS connection to HTTP.
        if scope_scheme == "https" and proto != "https":
            return "https"

        return proto


__all__ = [
    "CSRFMiddleware",
    "SAFE_HTTP_METHODS",
]
