"""Module-scoped settings for durable file storage and orphan/draft quotas (T-011)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.integrations.storage.errors import InvalidStorageKeyError
from app.integrations.storage.validation import validate_storage_prefix


class StorageSettings(BaseSettings):
    """Storage backend and upload retention settings loaded from environment variables.

    Shared core settings (``upload_storage_dir``, ``db_statement_timeout_ms``) continue to
    live in ``app.core.config.Settings``.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    storage_backend: Literal["local", "s3"] = "local"
    s3_bucket: str | None = None
    s3_endpoint_url: str | None = None
    s3_region: str = "us-east-1"
    s3_prefix: str = ""
    orphan_file_grace_minutes: int = Field(default=30, ge=0, le=43_200)
    max_active_drafts_per_user: int = Field(default=5, ge=1, le=1_000)

    @field_validator("orphan_file_grace_minutes", "max_active_drafts_per_user", mode="before")
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric storage settings.")
        return value

    @field_validator("s3_prefix", mode="after")
    @classmethod
    def _normalize_s3_prefix(cls, value: str) -> str:
        stripped = value.strip().strip("/")
        if stripped:
            try:
                validate_storage_prefix(stripped)
            except InvalidStorageKeyError as exc:
                raise ValueError(exc.message) from exc
        return stripped

    @field_validator("s3_endpoint_url", mode="after")
    @classmethod
    def _validate_endpoint_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("S3_ENDPOINT_URL must start with http:// or https://.")
        if any(ch.isspace() or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in cleaned):
            raise ValueError("S3_ENDPOINT_URL must not contain whitespace or control characters.")
        return cleaned

    @model_validator(mode="after")
    def _validate_s3_requirements(self) -> StorageSettings:
        if self.s3_bucket is not None:
            bucket = self.s3_bucket.strip()
            if any(ch.isspace() or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in bucket):
                raise ValueError("S3_BUCKET must not contain whitespace or control characters.")
            self.s3_bucket = bucket or None

        if self.storage_backend == "s3" and not self.s3_bucket:
            raise ValueError("S3_BUCKET must be set when STORAGE_BACKEND='s3'.")
        return self


@lru_cache(maxsize=1)
def get_storage_settings() -> StorageSettings:
    """Return cached storage module settings."""
    return StorageSettings()


__all__ = [
    "StorageSettings",
    "get_storage_settings",
]
