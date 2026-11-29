"""Module-local configuration for geocoding providers and search caching (T-030)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

GeocodingProviderName = Literal["fake", "nominatim", "photon", "ors_pelias"]


class GeocodingSettings(BaseSettings):
    """Settings for provider-independent geocoding adapters and optional TTL caching.

    Defaults to ``geocoding_provider="fake"`` so no live third-party provider is hardcoded
    prior to ``T-028`` evaluation sign-off (ARCH §4.20).
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    geocoding_provider: GeocodingProviderName = "fake"
    geocoding_timeout_s: float = Field(default=5.0, gt=0.0, le=30.0)
    geocoding_max_retries: int = Field(default=1, ge=0, le=5)
    geocoding_cache_enabled: bool = False
    geocoding_cache_ttl_s: int = Field(default=300, ge=1, le=86_400)
    geocoding_cache_max_entries: int = Field(default=512, ge=1, le=50_000)

    # Candidate provider configuration (evaluated in T-030 / T-028).
    nominatim_base_url: str = "https://nominatim.openstreetmap.org"
    nominatim_user_agent: str = "OnTrackV2-GeocodingEval/1.0"
    nominatim_email: str | None = None

    photon_base_url: str = "https://photon.komoot.io"

    ors_pelias_base_url: str = "https://api.openrouteservice.org/geocode/search"
    ors_api_key: str | None = None

    @field_validator(
        "geocoding_timeout_s",
        "geocoding_max_retries",
        "geocoding_cache_ttl_s",
        "geocoding_cache_max_entries",
        mode="before",
    )
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric geocoding settings.")
        return value

    def configured_secrets(self) -> tuple[str, ...]:
        """Return configured secret strings for defense-in-depth redaction."""
        secrets: list[str] = []
        if self.ors_api_key and self.ors_api_key.strip():
            secrets.append(self.ors_api_key.strip())
        return tuple(secrets)


@lru_cache(maxsize=1)
def get_geocoding_settings() -> GeocodingSettings:
    """Return cached geocoding settings."""
    return GeocodingSettings()


__all__ = [
    "GeocodingProviderName",
    "GeocodingSettings",
    "get_geocoding_settings",
]
