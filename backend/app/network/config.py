"""Module-scoped network viewport protection settings (T-017, ARCH §4.12).

``network_layer_min_zoom`` lives in shared ``app.core.config.Settings`` (default ``12``).
This module defines viewport bbox extent/area caps, max returned edges, and query statement
timeout without modifying ``app/core/config.py``.
"""

from __future__ import annotations

import math
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class NetworkSettings(BaseSettings):
    """Server-side viewport protection limits for ``GET /api/network/edges``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    network_layer_max_bbox_span_deg: float = Field(
        default=0.5,
        gt=0.0,
        le=360.0,
        allow_inf_nan=False,
    )
    network_layer_max_bbox_area_deg2: float = Field(
        default=0.25,
        gt=0.0,
        le=64_800.0,
        allow_inf_nan=False,
    )
    network_layer_max_edges: int = Field(default=2000, ge=1, le=50_000)
    network_query_statement_timeout_ms: int = Field(default=5000, ge=100, le=300_000)

    @field_validator(
        "network_layer_max_bbox_span_deg",
        "network_layer_max_bbox_area_deg2",
        "network_layer_max_edges",
        "network_query_statement_timeout_ms",
        mode="before",
    )
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric network settings.")
        return value

    @field_validator(
        "network_layer_max_bbox_span_deg",
        "network_layer_max_bbox_area_deg2",
        mode="after",
    )
    @classmethod
    def _validate_finite_positive_float(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError("Viewport float limits must be finite and strictly positive.")
        return value


@lru_cache(maxsize=1)
def get_network_settings() -> NetworkSettings:
    """Return cached network viewport protection settings."""
    return NetworkSettings()


__all__ = [
    "NetworkSettings",
    "get_network_settings",
]
