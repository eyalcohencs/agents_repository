"""Authentication module settings and strict origin normalization (T-010)."""

from __future__ import annotations

import ipaddress
import json
import re
from datetime import timedelta
from functools import lru_cache
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_VALID_ORIGIN_SCHEMES = frozenset({"http", "https"})
_FORBIDDEN_HOST_CHARS = frozenset("@/\\?#")


def _has_control_or_space(value: str) -> bool:
    return any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value)


def normalize_origin(raw_origin: str) -> str | None:
    """Parse and normalize an HTTP Origin (``scheme://host[:port]``), or return ``None``.

    Enforces RFC 6454 origin syntax strictly:
    - Only ``http`` and ``https`` schemes are permitted.
    - Rejects ``null``, wildcards, whitespace, ASCII control characters, userinfo,
      paths (including trailing slashes), query strings, fragments, and invalid ports.
    - Normalizes scheme/hostname case and strips default ports (80 for http, 443 for https).
    """
    if not isinstance(raw_origin, str) or not raw_origin:
        return None
    if raw_origin.lower() == "null" or raw_origin == "*":
        return None
    if _has_control_or_space(raw_origin):
        return None
    if any(ch in raw_origin for ch in ("?", "#", "@", "\\")):
        return None

    try:
        parsed = urlsplit(raw_origin)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in _VALID_ORIGIN_SCHEMES:
        return None
    if parsed.path != "" or parsed.query != "" or parsed.fragment != "":
        return None
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.netloc.endswith(":"):
        return None

    try:
        port = parsed.port
    except ValueError:
        return None

    if port is not None and not (1 <= port <= 65535):
        return None

    hostname = parsed.hostname
    if not hostname or _has_control_or_space(hostname):
        return None
    if any(ch in _FORBIDDEN_HOST_CHARS for ch in hostname):
        return None

    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return None
        formatted_host = f"[{hostname}]"
    else:
        formatted_host = hostname

    expected_netloc = f"{formatted_host}:{port}" if port is not None else formatted_host
    if parsed.netloc.lower() != expected_netloc:
        return None

    if (scheme == "http" and port in (None, 80)) or (scheme == "https" and port in (None, 443)):
        return f"{scheme}://{formatted_host}"
    return f"{scheme}://{formatted_host}:{port}"


def build_same_origin(scheme: str, raw_host: str) -> str | None:
    """Build a normalized origin from an HTTP scheme and validated ``Host`` header."""
    normalized_scheme = scheme.lower()
    if normalized_scheme not in _VALID_ORIGIN_SCHEMES:
        return None
    if not raw_host or _has_control_or_space(raw_host):
        return None
    if any(ch in _FORBIDDEN_HOST_CHARS for ch in raw_host):
        return None
    return normalize_origin(f"{normalized_scheme}://{raw_host}")


def _parse_origins_input(value: object) -> tuple[str, ...]:
    """Parse ``CSRF_ALLOWED_ORIGINS`` from comma-separated string, JSON array, or iterable."""
    if value is None:
        return ()
    raw_items: list[str]
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ()
        if stripped.startswith("["):
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "CSRF_ALLOWED_ORIGINS must be valid JSON or comma-separated."
                ) from exc
            if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
                raise ValueError("CSRF_ALLOWED_ORIGINS JSON value must be an array of strings.")
            raw_items = [item.strip() for item in decoded if item.strip()]
        else:
            raw_items = [part.strip() for part in stripped.split(",") if part.strip()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Each CSRF_ALLOWED_ORIGINS entry must be a string.")
            cleaned = item.strip()
            if cleaned:
                raw_items.append(cleaned)
    else:
        raise ValueError("CSRF_ALLOWED_ORIGINS must be a string or sequence of origin strings.")

    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        origin = normalize_origin(item)
        if origin is None:
            raise ValueError(f"Invalid origin in CSRF_ALLOWED_ORIGINS: {item!r}.")
        if origin not in seen:
            seen.add(origin)
            normalized.append(origin)
    return tuple(normalized)


class AuthSettings(BaseSettings):
    """Module-specific authentication and session settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    session_ttl_days: int = Field(default=7, ge=1, le=365)
    session_cookie_name: str = Field(default="ontrack_session", min_length=1, max_length=64)
    csrf_allowed_origins: Annotated[tuple[str, ...], NoDecode] = ()

    @field_validator("session_ttl_days", mode="before")
    @classmethod
    def _reject_bool_ttl(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("SESSION_TTL_DAYS must be an integer, not a boolean.")
        return value

    @field_validator("session_cookie_name", mode="after")
    @classmethod
    def _validate_cookie_name(cls, value: str) -> str:
        if not _COOKIE_NAME_RE.fullmatch(value):
            raise ValueError(
                "SESSION_COOKIE_NAME must be 1 to 64 characters matching ^[A-Za-z0-9_-]+$."
            )
        return value

    @field_validator("csrf_allowed_origins", mode="before")
    @classmethod
    def _validate_csrf_allowed_origins(cls, value: object) -> tuple[str, ...]:
        return _parse_origins_input(value)

    @property
    def session_ttl(self) -> timedelta:
        """Return configured session lifetime as a ``timedelta``."""
        return timedelta(days=self.session_ttl_days)


@lru_cache(maxsize=1)
def get_auth_settings() -> AuthSettings:
    """Return cached authentication settings."""
    return AuthSettings()


__all__ = [
    "AuthSettings",
    "build_same_origin",
    "get_auth_settings",
    "normalize_origin",
]
