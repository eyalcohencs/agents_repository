"""Module-scoped settings for user track uploads, draft TTLs, and idempotency (T-015)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TracksSettings(BaseSettings):
    """Runtime settings for upload drafts, confirm idempotency, and multipart bounds."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    draft_ttl_minutes: int = Field(default=60, ge=1, le=10_080)
    idempotency_ttl_hours: int = Field(default=24, ge=1, le=720)
    multipart_overhead_bytes: int = Field(default=262_144, ge=4_096, le=4_194_304)
    multipart_max_parts: int = Field(default=16, ge=1, le=256)

    @field_validator(
        "draft_ttl_minutes",
        "idempotency_ttl_hours",
        "multipart_overhead_bytes",
        "multipart_max_parts",
        mode="before",
    )
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric tracks settings.")
        return value


@lru_cache(maxsize=1)
def get_tracks_settings() -> TracksSettings:
    """Return cached tracks module settings."""
    return TracksSettings()


__all__ = [
    "TracksSettings",
    "get_tracks_settings",
]
