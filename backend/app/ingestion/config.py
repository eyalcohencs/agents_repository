"""Module-scoped ingestion settings and app_config snapping snapshot helpers (T-014, AC-77)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.configuration.models import (
    CONFIG_KEY_NODE_SNAP_RADIUS_M,
    CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.core.config import Settings, get_settings
from app.domain.geo.models import SnappingConfig
from app.integrations.storage.errors import InvalidStorageKeyError
from app.integrations.storage.validation import validate_storage_prefix


class IngestionSettings(BaseSettings):
    """Ingestion pipeline & batch-source settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    local_tracks_dir: str = "/data/tracks"
    local_tracks_recursive: bool = False
    batch_s3_bucket: str | None = None
    batch_s3_endpoint_url: str | None = None
    batch_s3_region: str = "us-east-1"
    batch_s3_prefix: str = ""
    ingestion_db_retry_max_attempts: int = Field(default=3, ge=1, le=20)
    ingestion_db_retry_backoff_ms: float = Field(default=50.0, ge=0.0, le=5000.0)

    @field_validator(
        "ingestion_db_retry_max_attempts",
        "ingestion_db_retry_backoff_ms",
        mode="before",
    )
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric ingestion settings.")
        return value

    @field_validator("ingestion_db_retry_backoff_ms", mode="after")
    @classmethod
    def _validate_backoff(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0.0:
            raise ValueError("INGESTION_DB_RETRY_BACKOFF_MS must be finite and non-negative.")
        return value

    @field_validator("batch_s3_prefix", mode="after")
    @classmethod
    def _normalize_s3_prefix(cls, value: str) -> str:
        stripped = value.strip().strip("/")
        if stripped:
            try:
                validate_storage_prefix(stripped)
            except InvalidStorageKeyError as exc:
                raise ValueError(exc.message) from exc
        return stripped

    @field_validator("batch_s3_endpoint_url", mode="after")
    @classmethod
    def _validate_endpoint_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("BATCH_S3_ENDPOINT_URL must start with http:// or https://.")
        if any(ch.isspace() or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in cleaned):
            raise ValueError(
                "BATCH_S3_ENDPOINT_URL must not contain whitespace or control characters."
            )
        return cleaned

    @model_validator(mode="after")
    def _validate_bucket(self) -> IngestionSettings:
        if self.batch_s3_bucket is not None:
            cleaned = self.batch_s3_bucket.strip()
            if any(ch.isspace() or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in cleaned):
                raise ValueError(
                    "BATCH_S3_BUCKET must not contain whitespace or control characters."
                )
            self.batch_s3_bucket = cleaned or None
        return self


@lru_cache(maxsize=1)
def get_ingestion_settings() -> IngestionSettings:
    """Return cached ingestion module settings."""
    return IngestionSettings()


def _coerce_finite_float(raw: Any, default: float) -> float:
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) and val > 0.0 else default
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return default
        return val if math.isfinite(val) and val > 0.0 else default
    return default


def load_snapping_config_from_db(
    session: Session,
    *,
    core_settings: Settings | None = None,
) -> SnappingConfig:
    """Load current metric snapping thresholds from ``app_config`` with canonical defaults."""
    effective_core = core_settings or get_settings()
    rows = session.execute(
        select(AppConfig.key, AppConfig.value).where(
            AppConfig.key.in_(
                (
                    CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
                    CONFIG_KEY_NODE_SNAP_RADIUS_M,
                )
            )
        )
    ).all()
    values_by_key: dict[str, Any] = {str(key): val for key, val in rows}

    default_simplification = float(
        DEFAULT_APP_CONFIG[CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M]
    )
    default_snap = float(DEFAULT_APP_CONFIG[CONFIG_KEY_NODE_SNAP_RADIUS_M])

    simplification_m = _coerce_finite_float(
        values_by_key.get(CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M),
        default_simplification,
    )
    snap_radius_m = _coerce_finite_float(
        values_by_key.get(CONFIG_KEY_NODE_SNAP_RADIUS_M),
        default_snap,
    )

    return SnappingConfig(
        point_simplification_distance_m=simplification_m,
        node_snap_radius_m=snap_radius_m,
        default_difficulty=1,
        max_upload_mb=effective_core.max_upload_mb,
        max_upload_points=effective_core.max_upload_points,
    )


def snapping_config_to_snapshot(config: SnappingConfig) -> dict[str, float]:
    """Serialize a ``SnappingConfig`` into the JSONB snapshot persisted for retries (AC-77)."""
    return {
        "point_simplification_distance_m": float(config.point_simplification_distance_m),
        "node_snap_radius_m": float(config.node_snap_radius_m),
    }


def snapping_config_from_snapshot(
    snapshot: Mapping[str, Any],
    *,
    core_settings: Settings | None = None,
) -> SnappingConfig:
    """Reconstruct ``SnappingConfig`` from a persisted JSONB ``ingestion_config_snapshot``."""
    effective_core = core_settings or get_settings()
    raw_simplification = snapshot.get(
        "point_simplification_distance_m",
        snapshot.get(CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M),
    )
    raw_snap = snapshot.get(
        "node_snap_radius_m",
        snapshot.get(CONFIG_KEY_NODE_SNAP_RADIUS_M),
    )
    default_simplification = float(
        DEFAULT_APP_CONFIG[CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M]
    )
    default_snap = float(DEFAULT_APP_CONFIG[CONFIG_KEY_NODE_SNAP_RADIUS_M])

    return SnappingConfig(
        point_simplification_distance_m=_coerce_finite_float(
            raw_simplification, default_simplification
        ),
        node_snap_radius_m=_coerce_finite_float(raw_snap, default_snap),
        default_difficulty=1,
        max_upload_mb=effective_core.max_upload_mb,
        max_upload_points=effective_core.max_upload_points,
    )


__all__ = [
    "IngestionSettings",
    "get_ingestion_settings",
    "load_snapping_config_from_db",
    "snapping_config_from_snapshot",
    "snapping_config_to_snapshot",
]
