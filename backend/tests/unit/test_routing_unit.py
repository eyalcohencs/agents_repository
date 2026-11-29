"""Unit tests for T-016 (RoutingSettings, SQL exactness lock, error mapping, OpenAPI parity).

Pure-Python tests with zero Docker dependency covering:
- RoutingSettings validation, secret redaction, build_routing_config & build_routing_provider
- build_production_shortest_path_sql locked strictly to pgr_dijkstra (rejecting pgr_bdDijkstra),
  zero bbox/difficulty predicates (AC-30/AC-78), outer join to edge_difficulty & nodes, zero PII
- Provider error mapping (429 -> 429 ROUTING_PROVIDER_QUOTA, 503/timeout -> 503) & session errors
- Replay response builder forcing replayed=True and diagnostics=None
- OpenAPI parity for POST /api/routes against create_contract_openapi_app()
"""

from __future__ import annotations

import math
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.contracts.common import ErrorCode
from app.contracts.openapi_app import create_contract_openapi_app
from app.core.config import Settings
from app.core.errors import AppError
from app.integrations.routing.models import RoutingConfig, RoutingProviderError
from app.integrations.routing.providers import (
    FakeRoutingProvider,
    GraphHopperProvider,
    OpenRouteServiceProvider,
)
from app.routing.config import (
    RoutingSettings,
    build_routing_config,
    build_routing_provider,
    get_routing_settings,
)
from app.routing.graph import (
    LOCKED_ROUTING_ALGORITHM,
    build_production_shortest_path_sql,
)
from app.routing.router import router as routing_router
from app.routing.service import (
    HybridRoutingService,
    _build_replayed_response,
    _map_routing_provider_error,
    _map_session_error,
)


@pytest.fixture(autouse=True)
def _clear_routing_settings_cache() -> Any:
    get_routing_settings.cache_clear()
    yield
    get_routing_settings.cache_clear()


def test_routing_settings_validation_and_provider_factory() -> None:
    rs = RoutingSettings(_env_file=None)  # type: ignore[call-arg]
    assert rs.routing_provider == "fake"
    assert rs.routing_access_profile == "driving-car"
    assert rs.configured_secrets() == ()

    with_keys = RoutingSettings(
        _env_file=None,  # type: ignore[call-arg]
        routing_provider="ors",
        ors_api_key="  secret-ors-key  ",
        graphhopper_api_key="secret-gh-key",
    )
    assert with_keys.configured_secrets() == ("secret-ors-key", "secret-gh-key")

    for bad in (
        {"routing_provider_retry_backoff_s": True},
        {"routing_provider_retry_backoff_s": math.nan},
        {"routing_provider_retry_backoff_s": -0.5},
        {"routing_access_profile": "invalid-profile-!"},
    ):
        with pytest.raises(ValidationError):
            RoutingSettings(_env_file=None, **bad)  # type: ignore[call-arg]

    core = Settings(app_env="test", database_url="postgresql+psycopg://u:p@localhost/db")
    cfg = build_routing_config(core_settings=core, routing_settings=rs)
    assert cfg.algorithm == LOCKED_ROUTING_ALGORITHM
    assert cfg.close_radius_m == 2000.0
    assert cfg.far_radius_m == 10000.0

    # Fake, ORS, GraphHopper provider factory & missing-key 503
    fake_prov = build_routing_provider(routing_settings=rs, core_settings=core)
    assert isinstance(fake_prov, FakeRoutingProvider)
    ors = build_routing_provider(routing_settings=with_keys, core_settings=core)
    assert isinstance(ors, OpenRouteServiceProvider)
    ors.close()

    gh_settings = RoutingSettings(
        _env_file=None,  # type: ignore[call-arg]
        routing_provider="graphhopper",
        graphhopper_api_key="gh-key",
    )
    gh = build_routing_provider(routing_settings=gh_settings, core_settings=core)
    assert isinstance(gh, GraphHopperProvider)
    gh.close()

    for prov in ("ors", "graphhopper"):
        missing = RoutingSettings(
            _env_file=None,  # type: ignore[call-arg]
            routing_provider=prov,  # type: ignore[arg-type]
        )
        with pytest.raises(AppError) as exc_info:
            build_routing_provider(routing_settings=missing, core_settings=core)
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == ErrorCode.ROUTING_PROVIDER_ERROR.value


def test_production_shortest_path_sql_locks_pgr_dijkstra_and_neutrality() -> None:
    sql_dist = build_production_shortest_path_sql(cost_mode="distance")
    sql_hops = build_production_shortest_path_sql(cost_mode="hops")

    for sql in (sql_dist, sql_hops):
        assert "pgr_dijkstra(" in sql
        assert "pgr_bdDijkstra" not in sql
        assert "directed := false" in sql
        assert "LEFT JOIN edge_difficulty AS ed" in sql
        assert "LEFT JOIN nodes AS ns" in sql
        assert "LEFT JOIN nodes AS nt" in sql
        # AC-30 / AC-78 / AC-93: no bbox, no difficulty filter in inner SQL, no user PII tables
        inner = sql.split("FROM pgr_dijkstra(", 1)[1].split(") AS p", 1)[0]
        assert "ST_MakeEnvelope" not in inner
        assert "WHERE" not in inner.upper()
        assert "difficulty" not in inner.lower()
        assert "users" not in sql.lower()
        assert "uploads" not in sql.lower()

    assert "length_m::double precision AS cost" in sql_dist
    assert "1.0::double precision AS cost" in sql_hops

    # Explicitly rejects pgr_bdDijkstra
    with pytest.raises(ValueError, match="pgr_dijkstra"):
        build_production_shortest_path_sql(algorithm="pgr_bdDijkstra")

    with pytest.raises(ValueError, match="pgr_dijkstra"):
        HybridRoutingService(
            session_factory=lambda: None,  # type: ignore[arg-type,return-value]
            provider=FakeRoutingProvider(),
            config=RoutingConfig(algorithm="pgr_bdDijkstra"),
        )


def test_error_mapping_and_replayed_response_diagnostics_stripping() -> None:
    err_429 = _map_routing_provider_error(
        RoutingProviderError(
            code="RATE_LIMITED",
            status_code=429,
            retryable=True,
            message="quota",
            provider="ors",
        )
    )
    assert err_429.status_code == 429
    assert err_429.code == ErrorCode.ROUTING_PROVIDER_QUOTA.value

    err_503 = _map_routing_provider_error(
        RoutingProviderError(
            code="TIMEOUT",
            status_code=504,
            retryable=True,
            message="upstream timeout",
            provider="ors",
        )
    )
    assert err_503.status_code == 503
    assert err_503.code == ErrorCode.ROUTING_PROVIDER_ERROR.value

    assert _map_session_error(ErrorCode.SESSION_REVOKED).status_code == 401
    assert _map_session_error(ErrorCode.SESSION_EXPIRED).status_code == 401
    assert _map_session_error(ErrorCode.ACCOUNT_INACTIVE).status_code == 403

    req_id = uuid4()
    replayed = _build_replayed_response(
        req_id,
        {
            "request_id": str(req_id),
            "segments": [
                {
                    "source": "external",
                    "points": [{"lat": 32.6, "lng": 35.0}, {"lat": 32.61, "lng": 35.01}],
                    "edge_id": None,
                    "provider_profile": "cycling-mountain",
                    "avg_difficulty": None,
                    "display_level": None,
                }
            ],
            "replayed": False,
            "diagnostics": {"branch": "connected", "algorithm": "pgr_dijkstra"},
        },
    )
    assert replayed.replayed is True
    assert replayed.diagnostics is None


def test_t016_openapi_parity_with_frozen_contract() -> None:
    contract_paths = create_contract_openapi_app().openapi()["paths"]
    live_app = FastAPI()
    live_app.include_router(routing_router)
    live_paths = live_app.openapi()["paths"]

    assert "/api/routes" in live_paths
    assert "post" in live_paths["/api/routes"]
    live_op = live_paths["/api/routes"]["post"]["operationId"]
    assert live_op == contract_paths["/api/routes"]["post"]["operationId"]
