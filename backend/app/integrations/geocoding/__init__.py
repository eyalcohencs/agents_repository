"""Provider-independent geocoding adapters and evaluation tooling (T-030)."""

from __future__ import annotations

from app.contracts.protocols import GeocodingMatch, GeocodingProvider
from app.integrations.geocoding.benchmark import (
    DEFAULT_ISRAEL_BENCHMARK_QUERIES,
    BenchmarkQuerySpec,
    ProviderBenchmarkSummary,
    QueryBenchmarkRecord,
    QueryCategory,
    compute_percentiles,
    load_benchmark_queries,
    run_geocoding_benchmark,
)
from app.integrations.geocoding.config import (
    GeocodingProviderName,
    GeocodingSettings,
    get_geocoding_settings,
)
from app.integrations.geocoding.models import (
    GeocodingProviderError,
    GeocodingProviderPayloadError,
    GeocodingProviderQuotaError,
    GeocodingProviderTimeoutError,
    ProviderCapabilities,
    scrub_secrets,
)
from app.integrations.geocoding.providers import (
    FakeGeocodingProvider,
    FakeMode,
    NominatimGeocodingProvider,
    OrsPeliasGeocodingProvider,
    PhotonGeocodingProvider,
    build_geocoding_provider,
)

__all__ = [
    "BenchmarkQuerySpec",
    "DEFAULT_ISRAEL_BENCHMARK_QUERIES",
    "FakeGeocodingProvider",
    "FakeMode",
    "GeocodingMatch",
    "GeocodingProvider",
    "GeocodingProviderError",
    "GeocodingProviderName",
    "GeocodingProviderPayloadError",
    "GeocodingProviderQuotaError",
    "GeocodingProviderTimeoutError",
    "GeocodingSettings",
    "NominatimGeocodingProvider",
    "OrsPeliasGeocodingProvider",
    "PhotonGeocodingProvider",
    "ProviderBenchmarkSummary",
    "ProviderCapabilities",
    "QueryBenchmarkRecord",
    "QueryCategory",
    "build_geocoding_provider",
    "compute_percentiles",
    "get_geocoding_settings",
    "load_benchmark_queries",
    "run_geocoding_benchmark",
    "scrub_secrets",
]
