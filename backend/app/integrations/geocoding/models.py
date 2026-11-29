"""Capability metadata, typed provider exceptions, and secret scrubbing (T-030)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.contracts.common import ErrorCode


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """Structured provider capabilities and terms metadata (ARCH §4.20)."""

    allows_caching: bool
    supports_autocomplete: bool
    requires_api_key: bool
    attribution_required: bool
    terms_notes: str

    def to_dict(self) -> dict[str, object]:
        return {
            "allows_caching": self.allows_caching,
            "supports_autocomplete": self.supports_autocomplete,
            "requires_api_key": self.requires_api_key,
            "attribution_required": self.attribution_required,
            "terms_notes": self.terms_notes,
        }


def scrub_secrets(message: str, secrets: Sequence[str]) -> str:
    """Redact any configured API keys/secrets from error messages or CLI output."""
    cleaned = message
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "<redacted>")
    return cleaned


class GeocodingProviderError(RuntimeError):
    """Base error raised when an external geocoding provider fails (maps to 503)."""

    http_status: int = 503
    error_code: ErrorCode = ErrorCode.GEOCODING_PROVIDER_ERROR

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        status_code: int | None = None,
        secrets: Sequence[str] = (),
    ) -> None:
        safe_message = scrub_secrets(message, secrets)
        super().__init__(safe_message)
        self.provider = provider
        self.status_code = status_code
        self.safe_message = safe_message


class GeocodingProviderTimeoutError(GeocodingProviderError):
    """Raised when a geocoding request exceeds the bounded timeout (maps to 503)."""


class GeocodingProviderPayloadError(GeocodingProviderError):
    """Raised when a geocoding provider returns malformed or out-of-range data (maps to 503)."""


class GeocodingProviderQuotaError(GeocodingProviderError):
    """Raised when a geocoding provider returns HTTP 429 quota/rate limit (maps to 429)."""

    http_status: int = 429
    error_code: ErrorCode = ErrorCode.GEOCODING_PROVIDER_QUOTA

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        status_code: int | None = 429,
        retry_after_seconds: int | None = None,
        secrets: Sequence[str] = (),
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            status_code=status_code,
            secrets=secrets,
        )
        self.retry_after_seconds = retry_after_seconds


__all__ = [
    "GeocodingProviderError",
    "GeocodingProviderPayloadError",
    "GeocodingProviderQuotaError",
    "GeocodingProviderTimeoutError",
    "ProviderCapabilities",
    "scrub_secrets",
]
