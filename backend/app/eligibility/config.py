"""Module-scoped settings for route entitlement, reservations, and replay windows (T-015)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class EligibilitySettings(BaseSettings):
    """Runtime settings for free-allowance reservation TTL and route replay retention."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    route_reservation_ttl_s: int = Field(default=60, ge=1, le=3_600)
    route_replay_window_s: int = Field(default=600, ge=1, le=86_400)

    @field_validator("route_reservation_ttl_s", "route_replay_window_s", mode="before")
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric eligibility settings.")
        return value


@lru_cache(maxsize=1)
def get_eligibility_settings() -> EligibilitySettings:
    """Return cached eligibility module settings."""
    return EligibilitySettings()


__all__ = [
    "EligibilitySettings",
    "get_eligibility_settings",
]
