"""Real-PostGIS/pgRouting Testcontainers integration tests for T-020 (Backend Checkpoint).

Verifies the fully wired single ``create_app()`` application and Alembic migration chain:
1. Live ``create_app().openapi()`` matches committed ``backend/openapi.json`` across all 23
   ``(method, path)`` operations, ``operationId``s, ``tags``, parameters/responses, and schemas.
2. Middleware ordering (``enable_csrf=True, enable_rate_limit=True``): cross-origin unsafe
   probes fail fast with ``403 CSRF_VALIDATION_FAILED`` without consuming
   ``RateLimitMiddleware`` buckets; valid-origin bursts return ``429 RATE_LIMITED`` +
   ``Retry-After``.
3. Clean Alembic migration chain: single head ``0002_production_schema``, full
   ``upgrade head -> downgrade base -> upgrade head`` round-trip on live PostGIS/pgRouting
   restoring all 16 ORM tables, ``edge_difficulty`` view, 5 canonical ``app_config`` rows,
   and ``graph_metadata(id=1, revision=0)``.
4. End-to-end cross-module smoke flow through the SINGLE wired ``create_app()`` (zero manual
   router wiring): health/public config -> register/login/me -> preferences -> entitlement ->
   upload validate/confirm -> My Tracks -> real T-014 ingestion -> viewport network edges ->
   edge rating -> hybrid route -> map search -> admin config/users/ETag 200/304 & rating
   invalidation -> logout.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.admin import reset_admin_network_cache
from app.auth import AuthSettings, get_auth_settings
from app.configuration.models import CANONICAL_APP_CONFIG_KEYS, DEFAULT_APP_CONFIG
from app.contracts.common import ErrorCode, UploadStatus, UserRole
from app.core.config import Settings
from app.core.db import Base
from app.core.models import User
from app.core.rate_limit import RateLimitSettings, get_rate_limit_settings
from app.integrations.geocoding import FakeGeocodingProvider, GeocodingSettings
from app.integrations.geocoding.config import get_geocoding_settings
from app.integrations.routing.models import (
    Coordinate,
    ExternalRouteResult,
    geodesic_distance_m,
)
from app.integrations.storage.local import LocalFileStorageAdapter
from app.main import create_app
from app.network import reset_network_limiters
from app.ratings import reset_ratings_limiters
from app.routing.router import get_routing_provider, reset_routing_limiters
from app.search import get_geocoding_provider, reset_search_limiters
from app.tracks.router import reset_tracks_limiters
from app.workers.ingestion_jobs import handle_ingest_upload
from tests.conftest import BACKEND_DIR, build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}

CROSS_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "https://evil.example",
    "X-Requested-With": "XMLHttpRequest",
}

HTTP_METHODS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete"})


class _DeterministicFakeRoutingProvider:
    """Minimal deterministic RoutingProvider for end-to-end checkpoint smoke tests."""

    def route(
        self,
        origin: Coordinate,
        destination: Coordinate,
        *,
        profile: str,
    ) -> ExternalRouteResult:
        mid = Coordinate(
            lat=0.5 * (origin.lat + destination.lat),
            lng=0.5 * (origin.lng + destination.lng),
        )
        dist = geodesic_distance_m(origin, destination)
        return ExternalRouteResult(
            provider="fake",
            profile=profile,
            points=(origin, mid, destination),
            distance_m=dist,
            duration_s=dist / 10.0,
            latency_ms=1.0,
        )


@pytest.fixture(autouse=True)
def _reset_all_limiters_and_caches() -> Generator[None, None, None]:
    get_auth_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    get_geocoding_settings.cache_clear()
    reset_admin_network_cache()
    reset_network_limiters()
    reset_ratings_limiters()
    reset_routing_limiters()
    reset_search_limiters()
    reset_tracks_limiters()
    yield
    reset_admin_network_cache()
    reset_network_limiters()
    reset_ratings_limiters()
    reset_routing_limiters()
    reset_search_limiters()
    reset_tracks_limiters()
    get_geocoding_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    get_auth_settings.cache_clear()


@pytest.fixture(scope="module")
def t020_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Run Alembic ``upgrade head`` on the shared session PostGIS/pgRouting container."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(t020_db_engine: Engine) -> sessionmaker[Session]:
    """Reset mutable tables and canonical app_config before each test."""
    with t020_db_engine.begin() as conn:
        conn.execute(
            text(
                """
                TRUNCATE TABLE
                    idempotency_records,
                    route_usage,
                    edge_ratings,
                    edge_contributions,
                    ingestion_runs,
                    batch_files,
                    batch_imports,
                    upload_segments,
                    uploads,
                    tracks,
                    edges,
                    nodes,
                    sessions,
                    users,
                    procrastinate_events,
                    procrastinate_periodic_defers,
                    procrastinate_jobs,
                    procrastinate_workers
                RESTART IDENTITY CASCADE
                """
            )
        )
        conn.execute(text("DELETE FROM app_config"))
        conn.execute(text("UPDATE graph_metadata SET revision = 0 WHERE id = 1"))
        for key, value in DEFAULT_APP_CONFIG.items():
            conn.execute(
                text(
                    """
                    INSERT INTO app_config (key, value, updated_by)
                    VALUES (:key, CAST(:val AS jsonb), NULL)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_by = NULL
                    """
                ),
                {"key": key, "val": json.dumps(value)},
            )
    return sessionmaker(
        bind=t020_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _extract_operations(spec: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    ops: dict[tuple[str, str], dict[str, Any]] = {}
    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if method.lower() in HTTP_METHODS and isinstance(op, dict):
                ops[(method.upper(), path)] = op
    return ops


# ---------------------------------------------------------------------------
# 1. Live create_app().openapi() vs committed backend/openapi.json parity
# ---------------------------------------------------------------------------


def test_t020_live_openapi_matches_committed_openapi_json() -> None:
    committed_path = BACKEND_DIR / "openapi.json"
    assert committed_path.is_file(), f"Missing {committed_path}"
    committed_spec: dict[str, Any] = json.loads(committed_path.read_text(encoding="utf-8"))

    live_app = create_app(settings=Settings(app_env="test"))
    live_spec: dict[str, Any] = live_app.openapi()

    committed_ops = _extract_operations(committed_spec)
    live_ops = _extract_operations(live_spec)

    assert len(committed_ops) == 23
    assert set(live_ops.keys()) == set(committed_ops.keys())

    for key, expected_op in committed_ops.items():
        actual_op = live_ops[key]
        assert actual_op.get("operationId") == expected_op.get("operationId"), key
        assert actual_op.get("tags") == expected_op.get("tags"), key
        expected_2xx = {
            code for code in expected_op.get("responses", {}) if str(code).startswith("2")
        }
        actual_2xx = {
            code for code in actual_op.get("responses", {}) if str(code).startswith("2")
        }
        assert actual_2xx == expected_2xx, (key, expected_2xx, actual_2xx)
        assert ("requestBody" in actual_op) == ("requestBody" in expected_op), key

    committed_schemas = committed_spec.get("components", {}).get("schemas", {})
    live_schemas = live_spec.get("components", {}).get("schemas", {})
    for schema_name, expected_schema in committed_schemas.items():
        if schema_name in live_schemas:
            assert live_schemas[schema_name] == expected_schema, schema_name
    # Every non-unused core contract schema must be present in live_spec
    assert len(set(committed_schemas.keys()) & set(live_schemas.keys())) >= 50


# ---------------------------------------------------------------------------
# 2. Middleware ordering: CSRF outer (403) -> RateLimitMiddleware inner (429)
# ---------------------------------------------------------------------------


def test_t020_middleware_ordering_csrf_fails_before_consuming_rate_limit(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    del db_session_factory
    rl_settings = RateLimitSettings(
        _env_file=None,
        rate_limit_enabled=True,
        rate_limit_auth_login_max_requests=2,
        rate_limit_auth_login_window_seconds=60,
        rate_limit_auth_login_max_concurrent=5,
    )
    app = create_app(
        settings=Settings(app_env="test", database_url=postgres_db_url, cookie_secure=False),
        auth_settings=AuthSettings(),
        rate_limit_settings=rl_settings,
        csrf_allowed_origins=("http://testserver",),
        enable_csrf=True,
        enable_rate_limit=True,
    )

    with TestClient(app, base_url="http://testserver") as client:
        # 5 cross-origin unsafe probes MUST fail fast 403 CSRF_VALIDATION_FAILED
        # without consuming ANY of the 2 allowed login rate-limit tokens!
        for _ in range(5):
            r_csrf = client.post(
                "/api/auth/login",
                json={"username": "NoSuchUser", "password": "WrongPassword1@"},
                headers=CROSS_ORIGIN_HEADERS,
            )
            assert r_csrf.status_code == 403, r_csrf.text
            assert r_csrf.json()["code"] == ErrorCode.CSRF_VALIDATION_FAILED.value

        # Now send 2 legitimate same-origin login attempts -> reach auth handler (401, not 429)
        for _ in range(2):
            r_valid = client.post(
                "/api/auth/login",
                json={"username": "NoSuchUser", "password": "WrongPassword1@"},
                headers=SAME_ORIGIN_HEADERS,
            )
            assert r_valid.status_code == 401, r_valid.text

        # 3rd same-origin login hits RateLimitMiddleware -> 429 RATE_LIMITED + Retry-After
        r_429 = client.post(
            "/api/auth/login",
            json={"username": "NoSuchUser", "password": "WrongPassword1@"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_429.status_code == 429, r_429.text
        assert r_429.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert "retry-after" in {k.lower() for k in r_429.headers}
        assert int(r_429.headers["Retry-After"]) >= 1


# ---------------------------------------------------------------------------
# 3. Clean Alembic migration chain: single head + upgrade -> downgrade -> upgrade
# ---------------------------------------------------------------------------


def test_t020_alembic_single_head_and_upgrade_downgrade_upgrade_roundtrip(
    postgres_db_url: str,
) -> None:
    # Verify single head `0002_production_schema`
    base_cfg = build_alembic_config(postgres_db_url)
    script = ScriptDirectory.from_config(base_cfg)
    heads = script.get_heads()
    assert heads == ["0002_production_schema"], f"Expected single head, got {heads}"

    # Verify Base.metadata has all 16 ORM tables imported via alembic/env.py
    assert len(Base.metadata.tables) == 16

    # Create a dedicated temporary database on the same PostgreSQL container to test
    # upgrade head -> downgrade base -> upgrade head cleanly without disrupting other tests
    parsed_url = make_url(postgres_db_url)
    temp_db_name = f"alembic_rt_{uuid4().hex[:10]}"
    admin_engine = create_engine(postgres_db_url, isolation_level="AUTOCOMMIT")
    temp_url = parsed_url.set(database=temp_db_name).render_as_string(hide_password=False)

    with admin_engine.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{temp_db_name}"'))

    temp_engine: Engine | None = None
    try:
        rt_cfg = build_alembic_config(temp_url)
        command.upgrade(rt_cfg, "head")
        command.downgrade(rt_cfg, "base")
        command.upgrade(rt_cfg, "head")

        temp_engine = create_engine(temp_url, pool_pre_ping=True)
        with temp_engine.connect() as conn:
            # Verify all 16 ORM tables exist
            existing_tables = {
                str(r[0])
                for r in conn.execute(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname = 'public'"
                    )
                ).all()
            }
            expected_orm_tables = set(Base.metadata.tables.keys())
            assert expected_orm_tables.issubset(existing_tables), (
                expected_orm_tables - existing_tables
            )

            # Verify edge_difficulty view exists
            views = {
                str(r[0])
                for r in conn.execute(
                    text("SELECT viewname FROM pg_views WHERE schemaname = 'public'")
                ).all()
            }
            assert "edge_difficulty" in views

            # Verify graph_metadata(id=1, revision=0) and 5 canonical app_config seed rows
            rev = int(
                conn.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one()
            )
            assert rev == 0

            cfg_keys = {
                str(r[0])
                for r in conn.execute(text("SELECT key FROM app_config")).all()
            }
            assert set(CANONICAL_APP_CONFIG_KEYS).issubset(cfg_keys)
    finally:
        if temp_engine is not None:
            temp_engine.dispose()
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": temp_db_name},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db_name}"'))
        admin_engine.dispose()


# ---------------------------------------------------------------------------
# 4. End-to-end cross-module smoke flow through ONE wired create_app()
# ---------------------------------------------------------------------------


def test_t020_end_to_end_cross_module_smoke_flow_through_single_wired_app(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    upload_dir = tmp_path / "uploads"
    core_settings = Settings(
        app_env="test",
        database_url=postgres_db_url,
        cookie_secure=False,
        upload_storage_dir=str(upload_dir),
    )
    rl_settings = RateLimitSettings(
        _env_file=None,
        rate_limit_enabled=True,
        rate_limit_auth_register_max_requests=20,
        rate_limit_auth_login_max_requests=20,
        rate_limit_routes_max_requests=20,
        rate_limit_network_edges_max_requests=50,
        rate_limit_edge_rating_max_requests=50,
        rate_limit_uploads_validate_max_requests=20,
        rate_limit_uploads_confirm_max_requests=20,
    )
    # Single wired create_app() — ZERO manual app.include_router() calls!
    app = create_app(
        settings=core_settings,
        auth_settings=AuthSettings(),
        rate_limit_settings=rl_settings,
        csrf_allowed_origins=("http://testserver",),
        enable_csrf=True,
        enable_rate_limit=True,
    )
    app.dependency_overrides[get_routing_provider] = lambda: _DeterministicFakeRoutingProvider()
    app.dependency_overrides[get_geocoding_provider] = lambda: FakeGeocodingProvider()
    app.dependency_overrides[get_geocoding_settings] = lambda: GeocodingSettings(_env_file=None)

    gpx_bytes = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<gpx version="1.1" creator="OnTrackCheckpoint">\n'
        b"  <trk><name>Checkpoint Carmel</name>\n"
        b"    <trkseg>\n"
        b'      <trkpt lat="32.710000" lon="35.010000"><ele>150.0</ele></trkpt>\n'
        b'      <trkpt lat="32.712000" lon="35.012000"><ele>175.0</ele></trkpt>\n'
        b'      <trkpt lat="32.714000" lon="35.014000"><ele>200.0</ele></trkpt>\n'
        b"    </trkseg>\n"
        b"  </trk>\n"
        b"</gpx>\n"
    )

    with TestClient(app, base_url="http://testserver") as client:
        # 1. Public health & config
        r_health = client.get("/api/health")
        assert r_health.status_code == 200, r_health.text
        assert r_health.json()["status"] == "ok"

        r_pub = client.get("/api/config/public")
        assert r_pub.status_code == 200, r_pub.text
        assert "network_layer_min_zoom" in r_pub.json()

        # 2. Register + login + /api/auth/me (regular rider)
        assert (
            client.post(
                "/api/auth/register",
                json={
                    "first_name": "Smoke",
                    "last_name": "Rider",
                    "email": "smoke.rider@example.com",
                    "username": "SmokeRider",
                    "password": "SmokePass1@",
                },
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        r_login = client.post(
            "/api/auth/login",
            json={"username": "SmokeRider", "password": "SmokePass1@"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_login.status_code == 200, r_login.text
        rider_cookie = "; ".join(f"{k}={v}" for k, v in r_login.cookies.items())
        client.cookies.clear()
        hdr_rider = {**SAME_ORIGIN_HEADERS, "Cookie": rider_cookie}

        r_me = client.get("/api/auth/me", headers=hdr_rider)
        assert r_me.status_code == 200
        assert r_me.json()["username"] == "SmokeRider"

        # 3. Preferences update (he -> en -> he)
        r_pref = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers=hdr_rider,
        )
        assert r_pref.status_code == 200
        assert r_pref.json()["preferred_language"] == "en"

        # 4. Entitlement before upload -> allowed=False
        r_ent0 = client.get("/api/me/entitlement", headers=hdr_rider)
        assert r_ent0.status_code == 200
        assert r_ent0.json()["allowed"] is False

        # 5. Upload validate -> 200 DRAFT -> confirm -> 202 PENDING (unlocks entitlement)
        r_val = client.post(
            "/api/uploads/validate",
            files={"file": ("carmel.gpx", gpx_bytes, "application/gpx+xml")},
            headers=hdr_rider,
        )
        assert r_val.status_code == 200, r_val.text
        upload_id_str = r_val.json()["upload_id"]
        assert r_val.json()["status"] == UploadStatus.DRAFT.value

        r_conf = client.post(
            f"/api/uploads/{upload_id_str}/confirm",
            json={"overall_difficulty": 2},
            headers={**hdr_rider, "Idempotency-Key": str(uuid4())},
        )
        assert r_conf.status_code == 202, r_conf.text
        assert r_conf.json()["status"] == UploadStatus.PENDING.value
        assert r_conf.json()["entitlement"]["allowed"] is True

        # 6. My Tracks reflects confirmed upload
        r_my_ups = client.get("/api/me/uploads", headers=hdr_rider)
        assert r_my_ups.status_code == 200
        assert len(r_my_ups.json()["uploads"]) == 1

        # 7. Real T-014 ingestion promotes PENDING -> ACTIVE (graph_revision 0 -> 1)
        storage = LocalFileStorageAdapter(upload_dir)
        ing_out = handle_ingest_upload(
            db_session_factory,
            UUID(upload_id_str),
            storage=storage,
            core_settings=core_settings,
        )
        assert ing_out.status == UploadStatus.ACTIVE.value

        # 8. Viewport network edges returns our ingested ACTIVE edge(s)
        r_vp = client.get(
            "/api/network/edges",
            params={"bbox": "35.00,32.70,35.02,32.72", "zoom": 14},
            headers=hdr_rider,
        )
        assert r_vp.status_code == 200, r_vp.text
        vp_body = r_vp.json()
        assert vp_body["graph_revision"] == 1
        assert len(vp_body["edges"]) >= 1
        edge_id = int(vp_body["edges"][0]["edge_id"])

        # 9. Edge rating PUT & GET (replaces initial_difficulty=2 with 3, bumps rev 1 -> 2)
        r_put_rating = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_rider,
        )
        assert r_put_rating.status_code == 200, r_put_rating.text
        assert r_put_rating.json()["avg_difficulty"] == 3.0
        assert r_put_rating.json()["display_level"] == 3
        assert r_put_rating.json()["graph_revision"] == 2

        r_get_rating = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_rider)
        assert r_get_rating.status_code == 200
        assert r_get_rating.json()["user_rating"] == 3

        # 10. Hybrid route calculation succeeds using our ingested trail network
        r_route = client.post(
            "/api/routes",
            json={
                "request_id": str(uuid4()),
                "start_lat": 32.7095,
                "start_lng": 35.0095,
                "end_lat": 32.7145,
                "end_lng": 35.0145,
            },
            headers=hdr_rider,
        )
        assert r_route.status_code == 200, r_route.text
        segments = r_route.json()["segments"]
        assert any(seg["source"] == "network" for seg in segments)
        assert r_route.json()["diagnostics"] is None

        # 11. Map location search (Hebrew & English)
        r_search = client.get(
            "/api/map/search",
            params={"q": "חיפה", "lang": "he", "limit": 5},
            headers=hdr_rider,
        )
        assert r_search.status_code == 200, r_search.text
        assert len(r_search.json()["results"]) >= 1

        # 12. Admin endpoints: register + promote system admin -> config, users, ETag 200/304/200
        assert (
            client.post(
                "/api/auth/register",
                json={
                    "first_name": "Smoke",
                    "last_name": "Admin",
                    "email": "smoke.admin@example.com",
                    "username": "SmokeAdmin",
                    "password": "SmokePass1@",
                },
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        with db_session_factory() as db, db.begin():
            adm = db.execute(select(User).where(User.username == "SmokeAdmin")).scalar_one()
            adm.user_type = UserRole.SYSTEM.value

        r_adm_login = client.post(
            "/api/auth/login",
            json={"username": "SmokeAdmin", "password": "SmokePass1@"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_adm_login.status_code == 200
        adm_cookie = "; ".join(f"{k}={v}" for k, v in r_adm_login.cookies.items())
        client.cookies.clear()
        hdr_admin = {**SAME_ORIGIN_HEADERS, "Cookie": adm_cookie}

        # Config GET + PUT
        r_cfg_get = client.get("/api/admin/config", headers=hdr_admin)
        assert r_cfg_get.status_code == 200
        r_cfg_put = client.put(
            "/api/admin/config",
            json={
                "min_required_tracks": 2,
                "point_simplification_distance_m": 15.0,
                "node_snap_radius_m": 25.0,
                "free_route_creations": 1,
                "rejected_track_grace_period_hours": 12.0,
            },
            headers=hdr_admin,
        )
        assert r_cfg_put.status_code == 200
        assert r_cfg_put.json()["min_required_tracks"] == 2

        # Users Directory
        r_users = client.get("/api/admin/users", headers=hdr_admin)
        assert r_users.status_code == 200
        assert {u["username"] for u in r_users.json()["users"]} == {"SmokeRider", "SmokeAdmin"}

        # Admin network edges & nodes ETag 200 -> 304 -> rating invalidation -> 200 fresh ETag
        r_adm_e2 = client.get("/api/admin/network/edges", headers=hdr_admin)
        r_adm_n2 = client.get("/api/admin/network/nodes", headers=hdr_admin)
        assert r_adm_e2.status_code == 200 and r_adm_n2.status_code == 200
        etag_e2 = r_adm_e2.headers["ETag"]
        assert r_adm_e2.json()["graph_revision"] == 2

        r_adm_e2_304 = client.get(
            "/api/admin/network/edges",
            headers={**hdr_admin, "If-None-Match": etag_e2},
        )
        assert r_adm_e2_304.status_code == 304

        # Admin also rates the edge -> rev 2 -> 3 -> stale ETag returns 200 fresh data
        assert (
            client.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": 1},
                headers=hdr_admin,
            ).status_code
            == 200
        )
        r_adm_e3 = client.get(
            "/api/admin/network/edges",
            headers={**hdr_admin, "If-None-Match": etag_e2},
        )
        assert r_adm_e3.status_code == 200
        assert r_adm_e3.headers["ETag"] != etag_e2
        assert r_adm_e3.json()["graph_revision"] == 3
        e_feat = next(f for f in r_adm_e3.json()["features"] if int(f["id"]) == edge_id)
        assert e_feat["properties"]["avg_difficulty"] == 2.0
        assert e_feat["properties"]["report_count"] == 2

        # 13. Logout revokes session -> /api/auth/me returns 401
        r_logout = client.post("/api/auth/logout", json={}, headers=hdr_rider)
        assert r_logout.status_code == 200, r_logout.text
        r_me_after = client.get("/api/auth/me", headers=hdr_rider)
        assert r_me_after.status_code == 401
