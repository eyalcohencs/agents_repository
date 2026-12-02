"""Lightweight unit tests for T-018 Admin APIs, Config Service, ETag & TTL Cache."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from app.admin.cache import (
    ADMIN_NETWORK_CACHE_CONTROL,
    ADMIN_NETWORK_CACHE_TTL_SECONDS,
    AdminNetworkCache,
    AdminNetworkCacheKey,
    build_admin_network_etag,
    get_admin_network_cache,
    if_none_match_matches,
    reset_admin_network_cache,
)
from app.admin.router import get_session_factory
from app.admin.router import router as admin_router
from app.admin.service import (
    build_admin_edges_geojson_bytes,
    build_admin_nodes_geojson_bytes,
    fetch_admin_network_edges,
    fetch_admin_network_nodes,
    list_admin_users,
)
from app.auth.dependencies import require_admin
from app.configuration.models import (
    CANONICAL_APP_CONFIG_KEYS,
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    CONFIG_KEY_MIN_REQUIRED_TRACKS,
    CONFIG_KEY_NODE_SNAP_RADIUS_M,
    CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
    CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS,
    AppConfig,
)
from app.configuration.router import router as config_router
from app.configuration.service import get_admin_config, update_admin_config
from app.contracts.common import ErrorCode, UserRole
from app.contracts.openapi_app import create_contract_openapi_app
from app.contracts.schemas import AdminConfigUpdateRequest
from app.core.db import get_db
from app.core.errors import AppError, register_error_handlers
from app.core.models import User

# ---------------------------------------------------------------------------
# ETag & RFC 9110 If-None-Match tests
# ---------------------------------------------------------------------------


def test_build_admin_network_etag_deterministic_and_distinct() -> None:
    edges_r0 = build_admin_network_etag("edges", 0)
    edges_r5 = build_admin_network_etag("edges", 5)
    nodes_r5 = build_admin_network_etag("nodes", 5)
    edges_r5_param = build_admin_network_etag("edges", 5, (("format", "compact"),))
    edges_r5_param_reordered = build_admin_network_etag(
        "edges", 5, (("b", "2"), ("a", "1"))
    )
    edges_r5_param_sorted = build_admin_network_etag(
        "edges", 5, (("a", "1"), ("b", "2"))
    )

    assert edges_r0 == '"admin-network-edges-v1-r0"'
    assert edges_r5 == '"admin-network-edges-v1-r5"'
    assert nodes_r5 == '"admin-network-nodes-v1-r5"'
    assert edges_r5 != nodes_r5
    assert edges_r5 != edges_r5_param
    assert edges_r5_param_reordered == edges_r5_param_sorted

    with pytest.raises(ValueError):
        build_admin_network_etag("edges", -1)
    with pytest.raises(ValueError):
        build_admin_network_etag("edges", True)


@pytest.mark.parametrize(
    ("header", "etag", "expected"),
    [
        ('"admin-network-edges-v1-r5"', '"admin-network-edges-v1-r5"', True),
        ('W/"admin-network-edges-v1-r5"', '"admin-network-edges-v1-r5"', True),
        ('w/"admin-network-edges-v1-r5"', '"admin-network-edges-v1-r5"', False),
        ('*', '"admin-network-edges-v1-r5"', True),
        ('  *  ', '"admin-network-edges-v1-r5"', True),
        ('"other", W/"admin-network-edges-v1-r5", "third"', '"admin-network-edges-v1-r5"', True),
        (', "a" , "admin-network-edges-v1-r5" ,', '"admin-network-edges-v1-r5"', True),
        ('"admin-network-edges-v1-r4"', '"admin-network-edges-v1-r5"', False),
        ('admin-network-edges-v1-r5', '"admin-network-edges-v1-r5"', False),
        ('""', '"admin-network-edges-v1-r5"', False),
        ('"unclosed', '"admin-network-edges-v1-r5"', False),
        ('   ', '"admin-network-edges-v1-r5"', False),
        (None, '"admin-network-edges-v1-r5"', False),
    ],
)
def test_if_none_match_rfc9110_matching(
    header: str | None,
    etag: str,
    expected: bool,
) -> None:
    assert if_none_match_matches(header, etag) is expected


# ---------------------------------------------------------------------------
# Thread-safe TTL Cache tests
# ---------------------------------------------------------------------------


def test_admin_network_cache_ttl_lru_and_reset() -> None:
    now = [1000.0]
    cache = AdminNetworkCache(
        ttl_seconds=ADMIN_NETWORK_CACHE_TTL_SECONDS,
        max_entries=2,
        clock=lambda: now[0],
    )

    k1: AdminNetworkCacheKey = (1, "edges", ())
    k2: AdminNetworkCacheKey = (1, "nodes", ())
    k3: AdminNetworkCacheKey = (2, "edges", ())

    cache.set(k1, etag='"e1"', body=b'{"r":1}')
    cache.set(k2, etag='"n1"', body=b'{"n":1}')
    assert cache.size() == 2

    # Touch k1 so k2 becomes LRU
    hit = cache.get(k1)
    assert hit is not None
    assert hit.body == b'{"r":1}'

    # Adding k3 evicts k2 (LRU)
    cache.set(k3, etag='"e2"', body=b'{"r":2}')
    assert cache.get(k2) is None
    assert cache.get(k1) is not None
    assert cache.get(k3) is not None

    # Advance monotonic clock past 600s TTL
    now[0] += 600.0
    assert cache.get(k1) is None
    assert cache.get(k3) is None
    assert cache.size() == 0

    # Global cache singleton reset helper
    global_cache = get_admin_network_cache()
    global_cache.set((99, "edges", ()), etag='"e99"', body=b"{}")
    assert global_cache.size() >= 1
    reset_admin_network_cache()
    assert global_cache.size() == 0


def test_admin_network_cache_thread_safety() -> None:
    cache = AdminNetworkCache(ttl_seconds=60.0, max_entries=8)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for rev in range(50):
                key: AdminNetworkCacheKey = ((idx + rev) % 12, "edges", ())
                cache.set(key, etag=f'"r{rev}"', body=b"{}")
                _ = cache.get(key)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert cache.size() <= 8


# ---------------------------------------------------------------------------
# Configuration service & validation tests (FR-022, AC-46..47, AC-77)
# ---------------------------------------------------------------------------


def test_admin_config_validation_rejects_invalid_values() -> None:
    valid = AdminConfigUpdateRequest(
        min_required_tracks=2,
        point_simplification_distance_m=15.5,
        node_snap_radius_m=12.0,
        free_route_creations=3,
        rejected_track_grace_period_hours=12.0,
    )
    assert valid.min_required_tracks == 2

    invalid_payloads: list[dict[str, Any]] = [
        {"min_required_tracks": 0},
        {"min_required_tracks": -1},
        {"min_required_tracks": "abc"},
        {"min_required_tracks": True},
        {"free_route_creations": -2},
        {"free_route_creations": False},
        {"point_simplification_distance_m": 0.0},
        {"point_simplification_distance_m": -5.0},
        {"point_simplification_distance_m": math.nan},
        {"point_simplification_distance_m": math.inf},
        {"node_snap_radius_m": 0.0},
        {"node_snap_radius_m": -1.0},
        {"rejected_track_grace_period_hours": -0.5},
        {"extra_secret_key": "injected"},
    ]
    base: dict[str, Any] = {
        "min_required_tracks": 1,
        "point_simplification_distance_m": 20.0,
        "node_snap_radius_m": 20.0,
        "free_route_creations": 0,
        "rejected_track_grace_period_hours": 24.0,
    }
    for override in invalid_payloads:
        payload = {**base, **override}
        with pytest.raises(ValidationError):
            AdminConfigUpdateRequest.model_validate(payload)


def test_get_admin_config_defaults_and_latest_metadata() -> None:
    mock_db = MagicMock()
    mock_db.execute.return_value.scalars.return_value.all.return_value = []

    res = get_admin_config(mock_db)
    assert res.min_required_tracks == 1
    assert res.free_route_creations == 0
    assert res.rejected_track_grace_period_hours == 24.0
    assert res.point_simplification_distance_m == 20.0
    assert res.node_snap_radius_m == 20.0
    assert res.updated_at is None
    assert res.updated_by is None

    t1 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=5)
    rows = [
        AppConfig(
            key=CONFIG_KEY_MIN_REQUIRED_TRACKS,
            value=3,
            updated_by=10,
            updated_at=t1,
        ),
        AppConfig(
            key=CONFIG_KEY_FREE_ROUTE_CREATIONS,
            value=2,
            updated_by=11,
            updated_at=t2,
        ),
        AppConfig(
            key=CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS,
            value=12.5,
            updated_by=11,
            updated_at=t2,
        ),
        AppConfig(
            key=CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
            value=10.0,
            updated_by=11,
            updated_at=t2,
        ),
        AppConfig(
            key=CONFIG_KEY_NODE_SNAP_RADIUS_M,
            value=15.0,
            updated_by=11,
            updated_at=t2,
        ),
    ]
    mock_db.execute.return_value.scalars.return_value.all.return_value = rows
    res2 = get_admin_config(mock_db)
    assert res2.min_required_tracks == 3
    assert res2.free_route_creations == 2
    assert res2.rejected_track_grace_period_hours == 12.5
    assert res2.point_simplification_distance_m == 10.0
    assert res2.node_snap_radius_m == 15.0
    assert res2.updated_at == t2
    assert res2.updated_by == 11


def test_update_admin_config_executes_sorted_scalar_upserts() -> None:
    executed_keys: list[str] = []
    executed_values: dict[str, Any] = {}

    class _FakeDb:
        def __init__(self) -> None:
            self.flushed = False

        def execute(self, stmt: Any) -> None:
            compiled = stmt.compile()
            params = compiled.params
            key = params["key"]
            val = params["value"]
            executed_keys.append(key)
            executed_values[key] = val

        def flush(self) -> None:
            self.flushed = True

    fake_db = _FakeDb()
    fixed_now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    payload = AdminConfigUpdateRequest(
        min_required_tracks=4,
        point_simplification_distance_m=12.5,
        node_snap_radius_m=8.0,
        free_route_creations=5,
        rejected_track_grace_period_hours=6.0,
    )

    resp = update_admin_config(
        fake_db,  # type: ignore[arg-type]
        payload,
        updated_by=42,
        now=fixed_now,
    )

    assert fake_db.flushed is True
    assert executed_keys == sorted(CANONICAL_APP_CONFIG_KEYS)
    assert type(executed_values[CONFIG_KEY_MIN_REQUIRED_TRACKS]) is int
    assert type(executed_values[CONFIG_KEY_FREE_ROUTE_CREATIONS]) is int
    assert type(executed_values[CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M]) is float
    assert type(executed_values[CONFIG_KEY_NODE_SNAP_RADIUS_M]) is float
    assert type(executed_values[CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS]) is float
    assert executed_values[CONFIG_KEY_MIN_REQUIRED_TRACKS] == 4
    assert executed_values[CONFIG_KEY_FREE_ROUTE_CREATIONS] == 5
    assert resp.updated_by == 42
    assert resp.updated_at == fixed_now


# ---------------------------------------------------------------------------
# Admin users & GeoJSON builders + Snapshot service tests
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FakeUserRow:
    id: int
    username: str
    first_name: str
    last_name: str
    email: str
    user_type: str


def test_list_admin_users_projects_only_safe_columns() -> None:
    mock_db = MagicMock()
    mock_db.execute.return_value.all.return_value = [
        _FakeUserRow(1, "admin", "Ada", "Lovelace", "ada@example.com", "system"),
        _FakeUserRow(2, "rider", "Dan", "Cohen", "dan@example.com", "regular"),
    ]

    result = list_admin_users(mock_db)
    dumped = result.model_dump()
    assert len(dumped["users"]) == 2
    assert set(dumped["users"][0].keys()) == {
        "id",
        "username",
        "first_name",
        "last_name",
        "email",
        "user_type",
    }
    assert "password_hash" not in dumped["users"][0]
    assert "created_at" not in dumped["users"][0]
    assert "preferred_language" not in dumped["users"][0]


def test_geojson_builders_format_edges_and_nodes_without_pii() -> None:
    edges_session = MagicMock()
    edges_session.execute.return_value.mappings.return_value.all.return_value = [
        {
            "edge_id": 10,
            "length_m": 125.5,
            "initial_difficulty": 1,
            "avg_difficulty": 2.5,
            "display_level": 3,
            "report_count": 2,
            "geom_geojson": '{"type":"LineString","coordinates":[[34.8,32.1],[34.81,32.11]]}',
        }
    ]
    edges_bytes = build_admin_edges_geojson_bytes(edges_session, graph_revision=7)
    edges_json = json.loads(edges_bytes.decode("utf-8"))
    assert edges_json["type"] == "FeatureCollection"
    assert edges_json["graph_revision"] == 7
    assert len(edges_json["features"]) == 1
    feat = edges_json["features"][0]
    assert feat["id"] == 10
    assert feat["geometry"] == {
        "type": "LineString",
        "coordinates": [[34.8, 32.1], [34.81, 32.11]],
    }
    assert feat["properties"] == {
        "edge_id": 10,
        "length_m": 125.5,
        "avg_difficulty": 2.5,
        "display_level": 3,
        "report_count": 2,
    }

    nodes_session = MagicMock()
    nodes_session.execute.return_value.mappings.return_value.all.return_value = [
        {"node_id": 1, "lng": 34.8, "lat": 32.1, "ele": 123.4},
        {"node_id": 2, "lng": 34.81, "lat": 32.11, "ele": None},
        {"node_id": 3, "lng": 34.82, "lat": 32.12, "ele": float("nan")},
    ]
    nodes_bytes = build_admin_nodes_geojson_bytes(nodes_session, graph_revision=7)
    nodes_json = json.loads(nodes_bytes.decode("utf-8"))
    assert nodes_json["graph_revision"] == 7
    assert nodes_json["features"][0]["geometry"]["coordinates"] == [34.8, 32.1, 123.4]
    assert nodes_json["features"][0]["properties"] == {"node_id": 1, "ele": 123.4}
    assert nodes_json["features"][1]["geometry"]["coordinates"] == [34.81, 32.11]
    assert nodes_json["features"][1]["properties"] == {"node_id": 2, "ele": None}
    assert nodes_json["features"][2]["geometry"]["coordinates"] == [34.82, 32.12]
    assert nodes_json["features"][2]["properties"] == {"node_id": 3, "ele": None}


class _FakeSnapshotSession:
    """Minimal SQLAlchemy Session stand-in verifying REPEATABLE READ tx order."""

    def __init__(
        self,
        *,
        revision: int,
        rows: list[dict[str, Any]],
        log: list[str],
        raise_timeout: bool = False,
    ) -> None:
        self._revision = revision
        self._rows = rows
        self._log = log
        self._raise_timeout = raise_timeout

    def __enter__(self) -> _FakeSnapshotSession:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def begin(self) -> _FakeSnapshotSession:
        self._log.append("BEGIN")
        return self

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        del params
        sql = str(stmt).strip()
        self._log.append(sql)
        if "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY" in sql:
            return MagicMock()
        if "set_config('statement_timeout'" in sql:
            return MagicMock()
        if "SELECT revision FROM graph_metadata" in sql:
            res = MagicMock()
            res.first.return_value = (self._revision,)
            return res
        if self._raise_timeout:
            orig = Exception("canceling statement due to statement timeout")
            orig.sqlstate = "57014"  # type: ignore[attr-defined]
            raise OperationalError(sql, {}, orig)
        res = MagicMock()
        res.mappings.return_value.all.return_value = self._rows
        return res


def test_fetch_admin_network_snapshot_tx_cache_304_and_invalidation() -> None:
    cache = AdminNetworkCache(ttl_seconds=600.0, max_entries=8)
    revision = [3]
    rows = [
        {
            "edge_id": 1,
            "length_m": 50.0,
            "initial_difficulty": 1,
            "avg_difficulty": 1.0,
            "display_level": 1,
            "report_count": 0,
            "geom_geojson": '{"type":"LineString","coordinates":[[34.8,32.1],[34.81,32.11]]}',
        }
    ]
    logs: list[list[str]] = []

    def factory() -> Any:
        log: list[str] = []
        logs.append(log)
        return _FakeSnapshotSession(revision=revision[0], rows=rows, log=log)

    # 1. Cold miss: sets REPEATABLE READ READ ONLY + timeout + reads revision + queries edges
    r1 = fetch_admin_network_edges(factory, cache=cache, statement_timeout_ms=5000)
    assert r1.not_modified is False
    assert r1.cache_hit is False
    assert r1.etag == '"admin-network-edges-v1-r3"'
    assert logs[-1][0] == "BEGIN"
    assert "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY" in logs[-1][1]
    assert "set_config('statement_timeout'" in logs[-1][2]
    assert "FROM edges AS e" in logs[-1][4]

    # 2. Warm cache hit: never re-queries edges table
    r2 = fetch_admin_network_edges(factory, cache=cache, statement_timeout_ms=5000)
    assert r2.not_modified is False
    assert r2.cache_hit is True
    assert r2.etag == r1.etag
    assert r2.body == r1.body
    assert not any("FROM edges AS e" in stmt for stmt in logs[-1])

    # 3. Conditional If-None-Match match -> 304 without querying edges
    r3 = fetch_admin_network_edges(
        factory,
        if_none_match=f"W/{r1.etag}",
        cache=cache,
        statement_timeout_ms=5000,
    )
    assert r3.not_modified is True
    assert r3.body is None
    assert r3.etag == r1.etag
    assert not any("FROM edges AS e" in stmt for stmt in logs[-1])

    # 4. Revision increments -> automatic cache miss & new ETag even with old If-None-Match
    revision[0] = 4
    r4 = fetch_admin_network_edges(
        factory,
        if_none_match=r1.etag,
        cache=cache,
        statement_timeout_ms=5000,
    )
    assert r4.not_modified is False
    assert r4.cache_hit is False
    assert r4.etag == '"admin-network-edges-v1-r4"'
    assert any("FROM edges AS e" in stmt for stmt in logs[-1])


def test_fetch_admin_network_maps_query_timeout_to_503() -> None:
    cache = AdminNetworkCache(ttl_seconds=600.0, max_entries=8)

    def timeout_factory() -> Any:
        return _FakeSnapshotSession(revision=1, rows=[], log=[], raise_timeout=True)

    with pytest.raises(AppError) as exc_info:
        fetch_admin_network_nodes(timeout_factory, cache=cache, statement_timeout_ms=100)

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE.value
    assert "SELECT" not in exc_info.value.message


# ---------------------------------------------------------------------------
# FastAPI Router: Auth-First 304 Protection & OpenAPI Contract Parity
# ---------------------------------------------------------------------------


def _build_test_app() -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(config_router)
    app.include_router(admin_router)
    return app


def test_admin_network_endpoints_enforce_auth_before_304_or_cache() -> None:
    reset_admin_network_cache()
    app = _build_test_app()

    session_factory_called = False

    def forbidden_factory() -> Any:
        nonlocal session_factory_called
        session_factory_called = True
        raise AssertionError("Snapshot factory must not run on auth failure.")

    app.dependency_overrides[get_session_factory] = lambda: forbidden_factory

    def _deny_guest() -> User:
        raise AppError(401, ErrorCode.UNAUTHORIZED.value, "Authentication required.")

    def _deny_regular() -> User:
        raise AppError(403, ErrorCode.FORBIDDEN.value, "Administrator privileges are required.")

    def _fake_db() -> Generator[MagicMock, None, None]:
        yield MagicMock()

    app.dependency_overrides[get_db] = _fake_db

    # Guest with valid-looking If-None-Match and wildcard '*'
    app.dependency_overrides[require_admin] = _deny_guest
    client = TestClient(app)
    for path in ("/api/admin/network/edges", "/api/admin/network/nodes"):
        resp = client.get(path, headers={"If-None-Match": '"admin-network-edges-v1-r0"'})
        assert resp.status_code == 401
        resp_star = client.get(path, headers={"If-None-Match": "*"})
        assert resp_star.status_code == 401

    # Regular user with matching ETag
    app.dependency_overrides[require_admin] = _deny_regular
    for path in ("/api/admin/network/edges", "/api/admin/network/nodes"):
        resp = client.get(path, headers={"If-None-Match": '"admin-network-edges-v1-r0"'})
        assert resp.status_code == 403

    assert session_factory_called is False


def test_admin_network_router_headers_and_304_for_authorized_admin() -> None:
    reset_admin_network_cache()
    app = _build_test_app()

    fake_admin = User(
        id=1,
        username="sysadmin",
        email="sys@example.com",
        first_name="Sys",
        last_name="Admin",
        password_hash="x",
        user_type=UserRole.SYSTEM.value,
    )
    closed_flag = [False]

    def _fake_db() -> Generator[MagicMock, None, None]:
        db = MagicMock()
        db.close.side_effect = lambda: closed_flag.__setitem__(0, True)
        yield db

    def _snapshot_factory() -> Any:
        return _FakeSnapshotSession(
            revision=9,
            rows=[{"node_id": 5, "lng": 34.9, "lat": 32.2, "ele": 100.0}],
            log=[],
        )

    app.dependency_overrides[require_admin] = lambda: fake_admin
    app.dependency_overrides[get_db] = _fake_db
    app.dependency_overrides[get_session_factory] = lambda: _snapshot_factory

    client = TestClient(app)
    resp = client.get("/api/admin/network/nodes")
    assert resp.status_code == 200
    assert closed_flag[0] is True
    assert resp.headers["etag"] == '"admin-network-nodes-v1-r9"'
    assert resp.headers["cache-control"] == ADMIN_NETWORK_CACHE_CONTROL
    body = resp.json()
    assert body["graph_revision"] == 9
    assert body["features"][0]["geometry"]["coordinates"] == [34.9, 32.2, 100.0]

    resp_304 = client.get(
        "/api/admin/network/nodes",
        headers={"If-None-Match": '"admin-network-nodes-v1-r9"'},
    )
    assert resp_304.status_code == 304
    assert resp_304.headers["etag"] == '"admin-network-nodes-v1-r9"'
    assert resp_304.headers["cache-control"] == ADMIN_NETWORK_CACHE_CONTROL
    assert resp_304.content == b""


def test_admin_config_router_rolls_back_on_failure() -> None:
    app = _build_test_app()
    fake_admin = User(
        id=1,
        username="sysadmin",
        email="sys@example.com",
        first_name="Sys",
        last_name="Admin",
        password_hash="x",
        user_type=UserRole.SYSTEM.value,
    )
    db_mock = MagicMock()
    db_mock.execute.side_effect = RuntimeError("simulated db failure")

    def _fake_db() -> Generator[MagicMock, None, None]:
        yield db_mock

    app.dependency_overrides[require_admin] = lambda: fake_admin
    app.dependency_overrides[get_db] = _fake_db

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.put(
        "/api/admin/config",
        json={
            "min_required_tracks": 2,
            "point_simplification_distance_m": 10.0,
            "node_snap_radius_m": 10.0,
            "free_route_creations": 1,
            "rejected_track_grace_period_hours": 12.0,
        },
    )
    assert resp.status_code == 500
    db_mock.rollback.assert_called_once()
    db_mock.commit.assert_not_called()


def test_t018_routes_match_frozen_openapi_contract() -> None:
    live_app = _build_test_app()
    live_paths = live_app.openapi()["paths"]
    contract_paths = create_contract_openapi_app().openapi()["paths"]

    expected_ops = [
        ("get", "/api/admin/config", "getAdminConfig"),
        ("put", "/api/admin/config", "updateAdminConfig"),
        ("get", "/api/admin/users", "getAdminUsers"),
        ("get", "/api/admin/network/edges", "getAdminNetworkEdges"),
        ("get", "/api/admin/network/nodes", "getAdminNetworkNodes"),
    ]
    for method, path, op_id in expected_ops:
        assert path in live_paths
        live_op = live_paths[path][method]
        contract_op = contract_paths[path][method]
        assert live_op["operationId"] == op_id == contract_op["operationId"]
        assert live_op["tags"] == contract_op["tags"] == ["admin"]
        assert "200" in live_op["responses"]
        assert (
            live_op["responses"]["200"]["content"]["application/json"]["schema"]
            == contract_op["responses"]["200"]["content"]["application/json"]["schema"]
        )
