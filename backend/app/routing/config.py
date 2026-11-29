"""Module-scoped routing provider settings and factory helpers (T-016).

Core T-007 POC-locked routing parameters (``routing_algorithm``, ``routing_cost_mode``,
``routing_close_radius_m``, ``routing_far_radius_m``, ``routing_fallback_profile``,
``routing_continuity_tolerance_m``, ``routing_provider_timeout_s``,
``routing_provider_max_retries``) live in ``app.core.config.Settings``. This module
holds external provider selection, API keys, base URLs, and retry backoff without
modifying shared ``app/core/config.py``.
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.contracts.common import ErrorCode
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.integrations.routing.models import (
    DRIVING_ACCESS_PROFILE,
    RoutingConfig,
    validate_routing_profile,
)
from app.integrations.routing.protocol import RoutingProvider
from app.integrations.routing.providers import (
    GRAPHHOPPER_DEFAULT_BASE_URL,
    ORS_DEFAULT_BASE_URL,
    FakeRoutingProvider,
    GraphHopperProvider,
    OpenRouteServiceProvider,
)

RoutingProviderName = Literal["fake", "ors", "graphhopper"]


class RoutingSettings(BaseSettings):
    """Runtime settings for external routing provider selection and credentials."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    routing_provider: RoutingProviderName = "fake"
    routing_access_profile: str = DRIVING_ACCESS_PROFILE
    routing_provider_retry_backoff_s: float = Field(default=0.25, ge=0.0, le=10.0)
    routing_provider_allow_insecure_http: bool = False

    ors_api_key: str | None = None
    ors_base_url: str = ORS_DEFAULT_BASE_URL

    graphhopper_api_key: str | None = None
    graphhopper_base_url: str = GRAPHHOPPER_DEFAULT_BASE_URL

    @field_validator("routing_provider_retry_backoff_s", mode="before")
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric routing settings.")
        return value

    @field_validator("routing_provider_retry_backoff_s", mode="after")
    @classmethod
    def _validate_retry_backoff(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0.0:
            raise ValueError("ROUTING_PROVIDER_RETRY_BACKOFF_S must be finite and >= 0.")
        return value

    @field_validator("routing_access_profile", mode="after")
    @classmethod
    def _validate_access_profile(cls, value: str) -> str:
        return validate_routing_profile(value)

    def configured_secrets(self) -> tuple[str, ...]:
        """Return configured secret strings for defense-in-depth redaction."""
        secrets: list[str] = []
        if self.ors_api_key and self.ors_api_key.strip():
            secrets.append(self.ors_api_key.strip())
        if self.graphhopper_api_key and self.graphhopper_api_key.strip():
            secrets.append(self.graphhopper_api_key.strip())
        return tuple(secrets)


@lru_cache(maxsize=1)
def get_routing_settings() -> RoutingSettings:
    """Return cached routing module settings."""
    return RoutingSettings()


def build_routing_config(
    *,
    core_settings: Settings | None = None,
    routing_settings: RoutingSettings | None = None,
) -> RoutingConfig:
    """Build immutable ``RoutingConfig`` from core T-007 locked settings and module settings."""
    resolved_core = core_settings if core_settings is not None else get_settings()
    resolved_routing = routing_settings if routing_settings is not None else get_routing_settings()
    return RoutingConfig(
        close_radius_m=resolved_core.routing_close_radius_m,
        far_radius_m=resolved_core.routing_far_radius_m,
        cost_mode=resolved_core.routing_cost_mode,
        algorithm="pgr_dijkstra",
        access_profile=resolved_routing.routing_access_profile,
        fallback_profile=resolved_core.routing_fallback_profile,
        continuity_tolerance_m=resolved_core.routing_continuity_tolerance_m,
        provider_timeout_s=resolved_core.routing_provider_timeout_s,
        provider_max_retries=resolved_core.routing_provider_max_retries,
    )


def build_routing_provider(
    *,
    routing_settings: RoutingSettings | None = None,
    core_settings: Settings | None = None,
) -> RoutingProvider:
    """Instantiate the configured external ``RoutingProvider`` adapter."""
    resolved_core = core_settings if core_settings is not None else get_settings()
    resolved_routing = routing_settings if routing_settings is not None else get_routing_settings()

    if resolved_routing.routing_provider == "fake":
        return FakeRoutingProvider()

    if resolved_routing.routing_provider == "ors":
        api_key = (resolved_routing.ors_api_key or "").strip()
        if not api_key:
            raise AppError(
                status_code=503,
                code=ErrorCode.ROUTING_PROVIDER_ERROR.value,
                message="External routing service is not configured.",
            )
        return OpenRouteServiceProvider(
            api_key=api_key,
            base_url=resolved_routing.ors_base_url,
            timeout_s=resolved_core.routing_provider_timeout_s,
            max_retries=resolved_core.routing_provider_max_retries,
            retry_backoff_s=resolved_routing.routing_provider_retry_backoff_s,
            allow_insecure_http=resolved_routing.routing_provider_allow_insecure_http,
        )

    if resolved_routing.routing_provider == "graphhopper":
        api_key = (resolved_routing.graphhopper_api_key or "").strip()
        if not api_key:
            raise AppError(
                status_code=503,
                code=ErrorCode.ROUTING_PROVIDER_ERROR.value,
                message="External routing service is not configured.",
            )
        return GraphHopperProvider(
            api_key=api_key,
            base_url=resolved_routing.graphhopper_base_url,
            timeout_s=resolved_core.routing_provider_timeout_s,
            max_retries=resolved_core.routing_provider_max_retries,
            retry_backoff_s=resolved_routing.routing_provider_retry_backoff_s,
            allow_insecure_http=resolved_routing.routing_provider_allow_insecure_http,
        )

    raise ValueError(f"Unsupported routing provider: {resolved_routing.routing_provider!r}")


__all__ = [
    "RoutingProviderName",
    "RoutingSettings",
    "build_routing_config",
    "build_routing_provider",
    "get_routing_settings",
]
