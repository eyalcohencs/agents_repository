"""Real-PostGIS/pgRouting Testcontainers integration tests for T-016 (+ T-014 & T-015).

Independently verifies every T-016 acceptance criterion against a live PostgreSQL + PostGIS +
pgRouting database migrated via Alembic ``upgrade head`` with real FastAPI HTTP routes,
real T-015 entitlement/replay/reservations, and real T-014 concurrent ingestion:

- AC-24: Connected trail network (Start->Entry driving-car + shortest network path +
  Exit->Finish driving-car, continuous, segment edge_id, ele, avg_difficulty, display_level).
- AC-25: CLOSE -> FAR radius expansion.
- AC-26: Full external fallback (cycling-mountain) when no entry within FAR.
- AC-27: Entry found, no exit within FAR -> Start->Entry driving access + Entry->Finish
  fallback continuous (no missing initial leg).
- AC-28: Disconnected graph components -> Start->Entry + driving-car Entry->Exit connector +
  Exit->Finish continuous.
- AC-29: Provider 429 (ROUTING_PROVIDER_QUOTA), 503/timeout (ROUTING_PROVIDER_ERROR),
  continuity failure (ROUTE_CONTINUITY_FAILED) -> zero partial route, reservation released.
- AC-30: Difficulty-neutral routing (updating edge_ratings 1 -> 3 keeps identical path while
  avg_difficulty/display_level updates via edge_difficulty view).
- AC-38: system admin exemption (0 uploads, FREE=0) + admin-only diagnostics.
- AC-62: Concurrent POST /api/routes during real T-014 ingestion -> valid route from
  consistent committed snapshot, DB tx closed before external provider call.
- AC-71, AC-72, AC-81, AC-82, AC-83: Full POST /api/routes + T-015 free-allowance integration
  (FREE=0 -> 403; FREE=1 failed provider releases, settled R1 replays 200 with replayed=True &
  diagnostics=None at 0 remaining, new R2 -> 403, altered coords -> 422 REQUEST_ID_CONFLICT
  for both free-allowance & eligible callers, 5 concurrent requests -> at most 1 succeeds,
  AC-81 expired reservation -> 409 RESERVATION_EXPIRED, mid-flight upload confirm releases
  unconsumed 200, mid-flight revoked session releases & returns 401, AC-72 lowering
  FREE_ROUTE_CREATIONS preserves live owned reservation).
- AC-78: Globally optimal path looping OUTSIDE tight Start/Finish bounding box under BOTH
  distance and hops cost modes (exact full-graph pgr_dijkstra).
- AC-88: Per-user rate/concurrency limits (429) on POST /api/routes.
- AC-93: Shared route API privacy (zero uploader/rating-author PII in POST /api/routes).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth import AuthSettings, CSRFMiddleware, auth_router, get_auth_settings
from app.configuration.models import (
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.contracts.common import (
    ErrorCode,
    ReservationState,
    UploadStatus,
    UserRole,
)
from app.core.config import Settings, get_settings
from app.core.models import EdgeRating, RouteUsage, Upload, User, UserSession
from app.core.rate_limit import (
    RateLimitSettings,
    get_rate_limit_settings,
    register_rate_limit_exception_handler,
)
from app.domain.geo.parser import compute_file_sha256, parse_gpx
from app.eligibility.config import EligibilitySettings, get_eligibility_settings
from app.eligibility.router import router as eligibility_router
from app.integrations.routing.models import (
    Coordinate,
    ExternalRouteResult,
    RoutingCostMode,
    RoutingProviderError,
    geodesic_distance_m,
)
from app.integrations.storage.local import LocalFileStorageAdapter
from app.main import create_app
from app.routing.config import RoutingSettings, get_routing_settings
from app.routing.router import (
    get_routing_provider,
    reset_routing_limiters,
)
from app.routing.router import router as routing_router
from app.workers.ingestion_jobs import handle_ingest_upload
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}


class _ControllableRoutingProvider:
    """Deterministic fake RoutingProvider with fault, discontinuity, and mid-call hook support."""

    def __init__(self) -> None:
        self.calls: list[tuple[Coordinate, Coordinate, str]] = []
        self.raise_error: RoutingProviderError | None = None
        self.break_continuity: bool = False
        self.on_route_hook: Callable[[Coordinate, Coordinate, str], None] | None = None

    def route(
        self,
        origin: Coordinate,
        destination: Coordinate,
        *,
        profile: str,
    ) -> ExternalRouteResult:
        self.calls.append((origin, destination, profile))
        if self.on_route_hook is not None:
            self.on_route_hook(origin, destination, profile)
        if self.raise_error is not None:
            raise self.raise_error
        if self.break_continuity:
            # Shift endpoint by ~500m to trigger continuity check (>150m tolerance)
            pts = (
                Coordinate(lat=origin.lat + 0.005, lng=origin.lng),
                Coordinate(lat=destination.lat + 0.005, lng=destination.lng),
            )
        else:
            mid = Coordinate(
                lat=0.5 * (origin.lat + destination.lat),
                lng=0.5 * (origin.lng + destination.lng),
            )
            pts = (origin, mid, destination)
        dist = geodesic_distance_m(origin, destination)
        return ExternalRouteResult(
            provider="fake",
            profile=profile,
            points=pts,
            distance_m=dist,
            duration_s=dist / 10.0,
            latency_ms=1.5,
        )


@pytest.fixture(autouse=True)
def _clear_caches_and_limiters() -> Generator[None, None, None]:
    get_auth_settings.cache_clear()
    get_routing_settings.cache_clear()
    get_eligibility_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    reset_routing_limiters()
    yield
    reset_routing_limiters()
    get_auth_settings.cache_clear()
    get_routing_settings.cache_clear()
    get_eligibility_settings.cache_clear()
    get_rate_limit_settings.cache_clear()


@pytest.fixture(scope="module")
def t016_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(t016_db_engine: Engine) -> sessionmaker[Session]:
    with t016_db_engine.begin() as conn:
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
        bind=t016_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _set_app_config(db: Session, key: str, value: float | int) -> None:
    row = db.get(AppConfig, key)
    if row is None:
        db.add(AppConfig(key=key, value=value))
    else:
        row.value = value
    db.flush()


def _insert_node(db: Session, lat: float, lng: float, ele: float | None = None) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO nodes (geom, ele) "
                "VALUES (ST_SetSRID(ST_MakePoint(:lng, :lat), 4326), :ele) "
                "RETURNING id"
            ),
            {"lat": lat, "lng": lng, "ele": ele},
        ).scalar_one()
    )


def _insert_edge(
    db: Session,
    src_id: int,
    tgt_id: int,
    *,
    initial_difficulty: int = 1,
) -> int:
    return int(
        db.execute(
            text(
                """
                INSERT INTO edges (source, target, geom, length_m, initial_difficulty)
                SELECT
                    s.id,
                    t.id,
                    ST_MakeLine(s.geom, t.geom),
                    ST_Length(ST_MakeLine(s.geom, t.geom)::geography)::real,
                    :diff
                FROM nodes s, nodes t
                WHERE s.id = :src AND t.id = :tgt
                RETURNING id
                """
            ),
            {"src": src_id, "tgt": tgt_id, "diff": initial_difficulty},
        ).scalar_one()
    )


def _build_routing_app(
    database_url: str,
    provider: _ControllableRoutingProvider,
    *,
    cost_mode: RoutingCostMode = "distance",
    close_radius_m: float = 2000.0,
    far_radius_m: float = 10000.0,
    rate_limit_settings: RateLimitSettings | None = None,
    eligibility_settings: EligibilitySettings | None = None,
) -> FastAPI:
    core_settings = Settings(
        app_env="test",
        database_url=database_url,
        cookie_secure=False,
        routing_algorithm="pgr_dijkstra",
        routing_cost_mode=cost_mode,
        routing_close_radius_m=close_radius_m,
        routing_far_radius_m=far_radius_m,
    )
    resolved_auth = AuthSettings()
    resolved_rl = rate_limit_settings or RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_routes_max_requests=100,
        rate_limit_routes_max_concurrent=10,
    )
    resolved_elig = eligibility_settings or EligibilitySettings(_env_file=None)  # type: ignore[call-arg]
    resolved_routing = RoutingSettings(_env_file=None)  # type: ignore[call-arg]

    app = create_app(settings=core_settings)
    register_rate_limit_exception_handler(app)
    app.dependency_overrides[get_settings] = lambda: core_settings
    app.dependency_overrides[get_auth_settings] = lambda: resolved_auth
    app.dependency_overrides[get_rate_limit_settings] = lambda: resolved_rl
    app.dependency_overrides[get_eligibility_settings] = lambda: resolved_elig
    app.dependency_overrides[get_routing_settings] = lambda: resolved_routing
    app.dependency_overrides[get_routing_provider] = lambda: provider
    app.include_router(auth_router)
    app.include_router(eligibility_router)
    app.include_router(routing_router)
    app.add_middleware(CSRFMiddleware, auth_settings=resolved_auth)
    return app


def _register_and_login(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    *,
    username: str,
    email: str,
    password: str = "Trail1@Pass",
    role: str = UserRole.REGULAR.value,
    grant_active_upload: bool = False,
) -> int:
    reg = client.post(
        "/api/auth/register",
        json={
            "first_name": "SecretFirst",
            "last_name": "SecretLast",
            "email": email,
            "username": username,
            "password": password,
            "preferred_language": "he",
        },
        headers=SAME_ORIGIN_HEADERS,
    )
    assert reg.status_code == 201, reg.text
    uid = int(reg.json()["user_id"])
    with db_session_factory() as db, db.begin():
        if role != UserRole.REGULAR.value:
            user = db.get(User, uid)
            assert user is not None
            user.user_type = role
        if grant_active_upload:
            db.add(
                Upload(
                    id=uuid4(),
                    user_id=uid,
                    filename="seed.gpx",
                    original_ref=f"uploads/{uuid4().hex}.gpx",
                    file_sha256=uuid4().hex,
                    normalized_fingerprint=uuid4().hex,
                    status=UploadStatus.ACTIVE.value,
                    overall_difficulty=2,
                )
            )
    login = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert login.status_code == 200, login.text
    return uid


def _assert_continuous(segments: list[dict[str, Any]], tolerance_m: float = 150.0) -> None:
    assert len(segments) >= 1
    for idx in range(len(segments) - 1):
        p_end = segments[idx]["points"][-1]
        p_next = segments[idx + 1]["points"][0]
        gap = geodesic_distance_m(
            Coordinate(lat=p_end["lat"], lng=p_end["lng"]),
            Coordinate(lat=p_next["lat"], lng=p_next["lng"]),
        )
        assert gap <= tolerance_m, f"Gap {gap:.2f}m between segment {idx} and {idx + 1}"


# ---------------------------------------------------------------------------
# AC-24..AC-28, AC-30, AC-38, AC-93: All 5 hybrid branches, CLOSE->FAR,
# difficulty-neutrality, admin RBAC/diagnostics, and zero PII
# ---------------------------------------------------------------------------


def test_ac24_to_ac28_ac30_ac38_ac93_hybrid_branches_difficulty_rbac_and_privacy(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    provider = _ControllableRoutingProvider()
    app = _build_routing_app(postgres_db_url, provider)

    # Build two disconnected components in northern Israel:
    # Component 1: n1(32.600, 35.000, ele=100) --e12(diff=1)-- n2(32.610, 35.000, ele=180)
    #              --e23(diff=2)-- n3(32.620, 35.000, ele=260)
    # Component 2 (isolated ~15km east, within FAR of dest_c2):
    #              n4(32.620, 35.150, ele=400) --e45-- n5(32.625, 35.150, ele=420)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.5)
        n2 = _insert_node(db, 32.6100, 35.0000, 180.0)
        n3 = _insert_node(db, 32.6200, 35.0000, 260.25)
        e12 = _insert_edge(db, n1, n2, initial_difficulty=1)
        e23 = _insert_edge(db, n2, n3, initial_difficulty=2)

        n4 = _insert_node(db, 32.6200, 35.1500, 400.0)
        n5 = _insert_node(db, 32.6250, 35.1500, 420.0)
        _insert_edge(db, n4, n5, initial_difficulty=1)
        db.execute(text("UPDATE graph_metadata SET revision = 7 WHERE id = 1"))

    with TestClient(app, base_url="http://testserver") as client:
        # AC-38: System admin exempt with 0 uploads & FREE=0, gets diagnostics when requested
        admin_id = _register_and_login(
            client,
            db_session_factory,
            username="RouteAdmin",
            email="route.admin@secret-pii.test",
            role=UserRole.SYSTEM.value,
        )

        # AC-24: Connected trail network (Start near n1, End near n3)
        r_conn = client.post(
            "/api/routes",
            json={
                "start_lat": 32.5980,
                "start_lng": 35.0000,
                "end_lat": 32.6220,
                "end_lng": 35.0000,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_conn.status_code == 200, r_conn.text
        body_conn = r_conn.json()
        segs = body_conn["segments"]
        assert segs[0]["source"] == "external"
        assert segs[0]["provider_profile"] == "driving-car"
        assert segs[-1]["source"] == "external"
        assert segs[-1]["provider_profile"] == "driving-car"
        net_segs = [s for s in segs if s["source"] == "network"]
        assert [s["edge_id"] for s in net_segs] == [e12, e23]
        assert net_segs[0]["avg_difficulty"] == pytest.approx(1.0)
        assert net_segs[0]["display_level"] == 1
        assert net_segs[0]["points"][0]["ele"] == pytest.approx(100.5)
        assert net_segs[-1]["points"][-1]["ele"] == pytest.approx(260.25)
        _assert_continuous(segs)
        assert body_conn["diagnostics"]["branch"] == "connected"
        assert body_conn["diagnostics"]["algorithm"] == "pgr_dijkstra"
        assert body_conn["diagnostics"]["graph_revision"] == 7

        # AC-30: Update edge_ratings on e12 (initial=1 -> explicit ratings=3)
        # Path geometry MUST remain identical while avg_difficulty/display_level update!
        with db_session_factory() as db, db.begin():
            db.add(EdgeRating(edge_id=e12, user_id=admin_id, difficulty=3))
        r_rated = client.post(
            "/api/routes",
            json={
                "start_lat": 32.5980,
                "start_lng": 35.0000,
                "end_lat": 32.6220,
                "end_lng": 35.0000,
                "request_id": str(uuid4()),
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_rated.status_code == 200
        net_rated = [s for s in r_rated.json()["segments"] if s["source"] == "network"]
        assert [s["edge_id"] for s in net_rated] == [e12, e23]
        assert net_rated[0]["avg_difficulty"] == pytest.approx(3.0)
        assert net_rated[0]["display_level"] == 3

        # AC-25: CLOSE -> FAR radius expansion (Start ~4.5km south of n1: >2km CLOSE, <10km FAR)
        r_far = client.post(
            "/api/routes",
            json={
                "start_lat": 32.5600,
                "start_lng": 35.0000,
                "end_lat": 32.6220,
                "end_lng": 35.0000,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_far.status_code == 200
        assert r_far.json()["diagnostics"]["branch"] == "connected"
        assert r_far.json()["diagnostics"]["entry_node_id"] == n1
        assert r_far.json()["diagnostics"]["entry_distance_m"] > 2000.0

        # AC-26: No entry within FAR (>10km from any node) -> full cycling-mountain fallback
        r_no_entry = client.post(
            "/api/routes",
            json={
                "start_lat": 31.8000,
                "start_lng": 34.8000,
                "end_lat": 31.8500,
                "end_lng": 34.8500,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_no_entry.status_code == 200
        b_ne = r_no_entry.json()
        assert b_ne["diagnostics"]["branch"] == "no_entry_fallback"
        assert len(b_ne["segments"]) == 1
        assert b_ne["segments"][0]["provider_profile"] == "cycling-mountain"

        # AC-27: Entry found (near n1), NO exit within FAR -> driving access + fallback continuous
        r_no_exit = client.post(
            "/api/routes",
            json={
                "start_lat": 32.5990,
                "start_lng": 35.0000,
                "end_lat": 31.8000,
                "end_lng": 34.8000,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_no_exit.status_code == 200
        b_nx = r_no_exit.json()
        assert b_nx["diagnostics"]["branch"] == "entry_no_exit_fallback"
        assert len(b_nx["segments"]) == 2
        assert b_nx["segments"][0]["provider_profile"] == "driving-car"
        assert b_nx["segments"][1]["provider_profile"] == "cycling-mountain"
        _assert_continuous(b_nx["segments"])

        # AC-28: Disconnected components (Start near n1, End near n4) -> 3 external driving legs
        r_disc = client.post(
            "/api/routes",
            json={
                "start_lat": 32.5990,
                "start_lng": 35.0000,
                "end_lat": 32.6190,
                "end_lng": 35.1500,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_disc.status_code == 200
        b_disc = r_disc.json()
        assert b_disc["diagnostics"]["branch"] == "disconnected"
        assert len(b_disc["segments"]) == 3
        assert all(s["provider_profile"] == "driving-car" for s in b_disc["segments"])
        _assert_continuous(b_disc["segments"])

        # AC-38 & AC-93: Regular eligible user gets diagnostics=None even with include_diagnostics
        # AND zero uploader/rating-author PII (usernames, emails, names) appears anywhere in payload
        _register_and_login(
            client,
            db_session_factory,
            username="RegularRouteUser",
            email="regular@secret-pii.test",
            grant_active_upload=True,
        )
        r_reg = client.post(
            "/api/routes",
            json={
                "start_lat": 32.5980,
                "start_lng": 35.0000,
                "end_lat": 32.6220,
                "end_lng": 35.0000,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_reg.status_code == 200
        assert r_reg.json()["diagnostics"] is None
        raw_text = r_reg.text
        for pii in ("RouteAdmin", "route.admin@secret-pii.test", "SecretFirst", "SecretLast"):
            assert pii not in raw_text


# ---------------------------------------------------------------------------
# AC-78: Globally optimal path looping OUTSIDE tight bbox under distance & hops
# ---------------------------------------------------------------------------


def test_ac78_exact_full_graph_pgr_dijkstra_outside_bbox_distance_and_hops(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    provider = _ControllableRoutingProvider()

    # Build a graph where Start(n_s) and Finish(n_f) are only ~1.1km apart (lat 32.60->32.61):
    # - Path A (loops FAR outside Start/Finish bbox to lon 35.06 -> 2 hops, ~11.3km):
    #   n_s -> n_far -> n_f
    # - Path B (loops moderately outside bbox to lon 35.02 -> 4 hops, ~4.2km):
    #   n_s -> n_b1 -> n_b2 -> n_b3 -> n_f
    # Under cost_mode="distance": Path B (~4.2km < 11.3km) is globally optimal (outside tight bbox!)
    # Under cost_mode="hops":     Path A (2 hops < 4 hops) is globally optimal (way outside bbox!)
    with db_session_factory() as db, db.begin():
        n_s = _insert_node(db, 32.6000, 35.0000, 100.0)
        n_f = _insert_node(db, 32.6100, 35.0000, 100.0)

        # Path A (2 hops, far east outside bbox)
        n_far = _insert_node(db, 32.6050, 35.0600, 120.0)
        e_a1 = _insert_edge(db, n_s, n_far)
        e_a2 = _insert_edge(db, n_far, n_f)

        # Path B (4 hops, shorter distance, still outside tight Start/Finish bbox)
        n_b1 = _insert_node(db, 32.6020, 35.0150, 105.0)
        n_b2 = _insert_node(db, 32.6050, 35.0200, 110.0)
        n_b3 = _insert_node(db, 32.6080, 35.0150, 105.0)
        e_b1 = _insert_edge(db, n_s, n_b1)
        e_b2 = _insert_edge(db, n_b1, n_b2)
        e_b3 = _insert_edge(db, n_b2, n_b3)
        e_b4 = _insert_edge(db, n_b3, n_f)

    # 1. Distance mode -> picks 4-hop Path B (shorter geodesic distance, loops outside bbox)
    app_dist = _build_routing_app(postgres_db_url, provider, cost_mode="distance")
    with TestClient(app_dist, base_url="http://testserver") as client:
        _register_and_login(
            client,
            db_session_factory,
            username="DistAdmin",
            email="dist@example.com",
            role=UserRole.SYSTEM.value,
        )
        r_dist = client.post(
            "/api/routes",
            json={
                "start_lat": 32.6000,
                "start_lng": 35.0000,
                "end_lat": 32.6100,
                "end_lng": 35.0000,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_dist.status_code == 200
        net_dist = [s["edge_id"] for s in r_dist.json()["segments"] if s["source"] == "network"]
        assert net_dist == [e_b1, e_b2, e_b3, e_b4]

    # 2. Hops mode -> picks 2-hop Path A (fewer hops, loops ~5.6km outside bbox)
    app_hops = _build_routing_app(postgres_db_url, provider, cost_mode="hops")
    with TestClient(app_hops, base_url="http://testserver") as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "DistAdmin", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login.status_code == 200
        r_hops = client.post(
            "/api/routes",
            json={
                "start_lat": 32.6000,
                "start_lng": 35.0000,
                "end_lat": 32.6100,
                "end_lng": 35.0000,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_hops.status_code == 200
        net_hops = [s["edge_id"] for s in r_hops.json()["segments"] if s["source"] == "network"]
        assert net_hops == [e_a1, e_a2]


# ---------------------------------------------------------------------------
# AC-29, AC-71, AC-72, AC-81, AC-82, AC-83, AC-88: Full POST /api/routes +
# T-015 free-allowance state machine, errors, races, and rate limits
# ---------------------------------------------------------------------------


def test_ac29_ac71_ac72_ac81_ac82_ac83_ac88_free_allowance_errors_races_and_limits(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    provider = _ControllableRoutingProvider()
    rl = RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_routes_max_requests=50,
        rate_limit_routes_max_concurrent=10,
    )
    app = _build_routing_app(postgres_db_url, provider, rate_limit_settings=rl)
    coords_a = {
        "start_lat": 32.6000,
        "start_lng": 35.0000,
        "end_lat": 32.6100,
        "end_lng": 35.0100,
    }
    coords_b = {
        "start_lat": 32.7000,
        "start_lng": 35.1000,
        "end_lat": 32.7100,
        "end_lng": 35.1100,
    }

    # Seed a connected trail edge near coords_a so routes have multi-segment joins for AC-29
    with db_session_factory() as db, db.begin():
        na = _insert_node(db, 32.6010, 35.0010, 100.0)
        nb = _insert_node(db, 32.6090, 35.0090, 120.0)
        _insert_edge(db, na, nb, initial_difficulty=1)

    with TestClient(app, base_url="http://testserver") as client:
        # 1. FREE=0 -> 403 ROUTE_NOT_ALLOWED
        _register_and_login(
            client, db_session_factory, username="FreeUserA", email="fa@example.com"
        )
        r_denied = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(uuid4())},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_denied.status_code == 403
        assert r_denied.json()["code"] == ErrorCode.ROUTE_NOT_ALLOWED.value

        # Enable FREE_ROUTE_CREATIONS = 1
        with db_session_factory() as db, db.begin():
            _set_app_config(db, CONFIG_KEY_FREE_ROUTE_CREATIONS, 1)

        # 2. AC-29: Provider 429, 503, and continuity failure -> exact codes & slot released!
        provider.raise_error = RoutingProviderError(
            code="RATE_LIMITED", status_code=429, retryable=True, message="429", provider="fake"
        )
        r_429 = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(uuid4())},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_429.status_code == 429
        assert r_429.json()["code"] == ErrorCode.ROUTING_PROVIDER_QUOTA.value

        provider.raise_error = RoutingProviderError(
            code="TIMEOUT", status_code=503, retryable=True, message="503", provider="fake"
        )
        r_503 = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(uuid4())},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_503.status_code == 503
        assert r_503.json()["code"] == ErrorCode.ROUTING_PROVIDER_ERROR.value

        provider.raise_error = None
        provider.break_continuity = True
        r_cont = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(uuid4())},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_cont.status_code == 503
        assert r_cont.json()["code"] == ErrorCode.ROUTE_CONTINUITY_FAILED.value
        assert "segments" not in r_cont.json()
        provider.break_continuity = False

        # Slot is STILL available (1 remaining) after all 3 failures!
        assert client.get("/api/me/entitlement").json()["free_allowance_remaining"] == 1

        # 3. Settle R1 -> 200; Replay R1 at 0 remaining -> 200 replayed=True, diagnostics=None;
        #    New R2 -> 403; Altered coords with R1 -> 422 REQUEST_ID_CONFLICT
        r1_id = str(uuid4())
        r1 = client.post(
            "/api/routes",
            json={**coords_a, "request_id": r1_id},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r1.status_code == 200
        assert r1.json()["replayed"] is False
        assert client.get("/api/me/entitlement").json()["free_allowance_remaining"] == 0

        calls_before_replay = len(provider.calls)
        r1_rep = client.post(
            "/api/routes",
            json={**coords_a, "request_id": r1_id, "include_diagnostics": True},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r1_rep.status_code == 200
        assert r1_rep.json()["replayed"] is True
        assert r1_rep.json()["diagnostics"] is None
        assert len(provider.calls) == calls_before_replay  # Zero provider calls on replay!

        r2 = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(uuid4())},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r2.status_code == 403
        assert r2.json()["code"] == ErrorCode.ROUTE_NOT_ALLOWED.value

        r1_conf = client.post(
            "/api/routes",
            json={**coords_b, "request_id": r1_id},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r1_conf.status_code == 422
        assert r1_conf.json()["code"] == ErrorCode.REQUEST_ID_CONFLICT.value

        # 4. AC-83: Contribution-eligible caller ALSO gets 422 REQUEST_ID_CONFLICT on altered coords
        _register_and_login(
            client,
            db_session_factory,
            username="EligConflict",
            email="ec@example.com",
            grant_active_upload=True,
        )
        elig_req = str(uuid4())
        assert (
            client.post(
                "/api/routes",
                json={**coords_a, "request_id": elig_req},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 200
        )
        r_elig_conf = client.post(
            "/api/routes",
            json={**coords_b, "request_id": elig_req},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_elig_conf.status_code == 422
        assert r_elig_conf.json()["code"] == ErrorCode.REQUEST_ID_CONFLICT.value

        # 5. Concurrency: 5 parallel POST /api/routes on fresh user with FREE=1 -> exactly 1x 200
        _register_and_login(
            client, db_session_factory, username="RaceUser", email="race.r@example.com"
        )
        barrier = threading.Barrier(5)

        def _post_concurrent() -> int:
            barrier.wait(timeout=5.0)
            resp = client.post(
                "/api/routes",
                json={**coords_a, "request_id": str(uuid4())},
                headers=SAME_ORIGIN_HEADERS,
            )
            return resp.status_code

        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = [pool.submit(_post_concurrent) for _ in range(5)]
            race_codes = [f.result(timeout=15.0) for f in futs]
        assert race_codes.count(200) == 1
        assert race_codes.count(403) == 4

        # 6. AC-81: Reservation expires mid-calculation -> 409 RESERVATION_EXPIRED
        u_exp = _register_and_login(
            client, db_session_factory, username="ExpResUser", email="expres@example.com"
        )
        exp_req = uuid4()

        def _expire_mid_call(_o: Coordinate, _d: Coordinate, _p: str) -> None:
            with db_session_factory() as db, db.begin():
                ru = db.execute(
                    select(RouteUsage).where(
                        RouteUsage.user_id == u_exp,
                        RouteUsage.request_id == exp_req,
                    )
                ).scalar_one()
                ru.expires_at = datetime.now(UTC) - timedelta(seconds=5)

        provider.on_route_hook = _expire_mid_call
        r_exp = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(exp_req)},
            headers=SAME_ORIGIN_HEADERS,
        )
        provider.on_route_hook = None
        assert r_exp.status_code == 409
        assert r_exp.json()["code"] == ErrorCode.RESERVATION_EXPIRED.value

        # 7. Mid-flight upload confirmation releases reservation unconsumed & returns 200
        u_mid = _register_and_login(
            client, db_session_factory, username="MidConfirmUser", email="midc@example.com"
        )

        def _confirm_upload_mid_call(_o: Coordinate, _d: Coordinate, _p: str) -> None:
            with db_session_factory() as db, db.begin():
                db.add(
                    Upload(
                        id=uuid4(),
                        user_id=u_mid,
                        filename="mid.gpx",
                        original_ref=f"uploads/{uuid4().hex}.gpx",
                        file_sha256=uuid4().hex,
                        normalized_fingerprint=uuid4().hex,
                        status=UploadStatus.PENDING.value,
                        overall_difficulty=2,
                    )
                )

        provider.on_route_hook = _confirm_upload_mid_call
        r_mid = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(uuid4())},
            headers=SAME_ORIGIN_HEADERS,
        )
        provider.on_route_hook = None
        assert r_mid.status_code == 200
        assert client.get("/api/me/entitlement").json()["free_allowance_remaining"] == 1

        # 8. Mid-flight session revocation releases reservation & returns 401 SESSION_REVOKED
        u_rev = _register_and_login(
            client, db_session_factory, username="RevokeMidUser", email="revm@example.com"
        )
        rev_req = uuid4()

        def _revoke_mid_call(_o: Coordinate, _d: Coordinate, _p: str) -> None:
            with db_session_factory() as db, db.begin():
                sess = db.execute(
                    select(UserSession).where(UserSession.user_id == u_rev)
                ).scalar_one()
                sess.revoked_at = datetime.now(UTC)

        provider.on_route_hook = _revoke_mid_call
        r_rev = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(rev_req)},
            headers=SAME_ORIGIN_HEADERS,
        )
        provider.on_route_hook = None
        assert r_rev.status_code == 401
        assert r_rev.json()["code"] == ErrorCode.SESSION_REVOKED.value
        with db_session_factory() as db:
            ru_rev = db.execute(
                select(RouteUsage).where(RouteUsage.request_id == rev_req)
            ).scalar_one()
            assert ru_rev.state == ReservationState.RELEASED.value

        # 9. AC-72: Lowering FREE_ROUTE_CREATIONS (1 -> 0) mid-flight preserves live reservation
        _register_and_login(
            client, db_session_factory, username="LowerMidUser", email="lowerm@example.com"
        )

        def _lower_free_mid_call(_o: Coordinate, _d: Coordinate, _p: str) -> None:
            with db_session_factory() as db, db.begin():
                _set_app_config(db, CONFIG_KEY_FREE_ROUTE_CREATIONS, 0)

        provider.on_route_hook = _lower_free_mid_call
        r_low = client.post(
            "/api/routes",
            json={**coords_a, "request_id": str(uuid4())},
            headers=SAME_ORIGIN_HEADERS,
        )
        provider.on_route_hook = None
        assert r_low.status_code == 200

    # 10. AC-88: Per-user rate limit on POST /api/routes -> 429 RATE_LIMIT_EXCEEDED
    reset_routing_limiters()
    tight_rl = RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_routes_max_requests=2,
        rate_limit_routes_window_seconds=60,
        rate_limit_routes_max_concurrent=5,
    )
    app_rl = _build_routing_app(postgres_db_url, provider, rate_limit_settings=tight_rl)
    with TestClient(app_rl, base_url="http://testserver") as c_rl:
        _register_and_login(
            c_rl,
            db_session_factory,
            username="RateRouteUser",
            email="rater@example.com",
            grant_active_upload=True,
        )
        codes = [
            c_rl.post(
                "/api/routes",
                json={**coords_a, "request_id": str(uuid4())},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            for _ in range(3)
        ]
        assert codes == [200, 200, 429]


# ---------------------------------------------------------------------------
# AC-62: Concurrent POST /api/routes during real T-014 ingestion + zero open
#        DB transactions while external RoutingProvider executes
# ---------------------------------------------------------------------------


def test_ac62_concurrent_routing_during_real_t014_ingestion_and_db_closed_before_provider(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    provider = _ControllableRoutingProvider()
    app = _build_routing_app(postgres_db_url, provider)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    # Seed an initial connected graph (revision = 1)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.0)
        n2 = _insert_node(db, 32.6100, 35.0000, 120.0)
        _insert_edge(db, n1, n2, initial_difficulty=1)
        db.execute(text("UPDATE graph_metadata SET revision = 1 WHERE id = 1"))

    # Verify ZERO open idle-in-transaction DB sessions on the app engine during provider.route()
    observed_idle_in_tx: list[int] = []

    def _check_no_open_tx(_o: Coordinate, _d: Coordinate, _p: str) -> None:
        with db_session_factory() as probe_db:
            cnt = int(
                probe_db.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "  AND pid <> pg_backend_pid() "
                        "  AND state = 'idle in transaction'"
                    )
                ).scalar_one()
            )
            observed_idle_in_tx.append(cnt)

    provider.on_route_hook = _check_no_open_tx

    # Prepare a real T-014 upload to ingest concurrently while routes are calculated
    pts_xml = "\n".join(
        f'      <trkpt lat="{32.6100 + i * 0.001:.6f}" lon="35.000000">'
        f"<ele>{120 + i}</ele></trkpt>"
        for i in range(15)
    )
    gpx_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1"><trk><trkseg>\n'
        f"{pts_xml}\n</trkseg></trk></gpx>"
    ).encode()
    parsed = parse_gpx(gpx_bytes)

    with TestClient(app, base_url="http://testserver") as client:
        uid = _register_and_login(
            client,
            db_session_factory,
            username="SnapRouteAdmin",
            email="snaproute@example.com",
            role=UserRole.SYSTEM.value,
        )

        # Single probe first: verify zero idle-in-transaction connections during provider call
        r_probe = client.post(
            "/api/routes",
            json={
                "start_lat": 32.5990,
                "start_lng": 35.0000,
                "end_lat": 32.6110,
                "end_lng": 35.0000,
                "request_id": str(uuid4()),
                "include_diagnostics": True,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_probe.status_code == 200
        assert observed_idle_in_tx and all(c == 0 for c in observed_idle_in_tx)
        provider.on_route_hook = None

        # Create real PENDING upload for T-014 ingestion
        key = f"uploads/{uuid4().hex}/concurrent.gpx"
        storage.put_durable(key, gpx_bytes)
        with db_session_factory() as db, db.begin():
            up = Upload(
                id=uuid4(),
                user_id=uid,
                filename="concurrent.gpx",
                original_ref=key,
                file_sha256=compute_file_sha256(gpx_bytes),
                normalized_fingerprint=parsed.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=2,
                accepted_at=datetime.now(UTC),
            )
            db.add(up)
            upload_id = up.id

        # Run real T-014 ingestion concurrently with 4 POST /api/routes requests
        barrier = threading.Barrier(2)

        def _run_ingestion() -> str | None:
            barrier.wait(timeout=5.0)
            out = handle_ingest_upload(
                db_session_factory, upload_id, storage=storage, core_settings=core_settings
            )
            return out.status

        def _run_routes() -> list[tuple[int, int]]:
            barrier.wait(timeout=5.0)
            results: list[tuple[int, int]] = []
            for _ in range(4):
                resp = client.post(
                    "/api/routes",
                    json={
                        "start_lat": 32.5990,
                        "start_lng": 35.0000,
                        "end_lat": 32.6240,
                        "end_lng": 35.0000,
                        "request_id": str(uuid4()),
                        "include_diagnostics": True,
                    },
                    headers=SAME_ORIGIN_HEADERS,
                )
                assert resp.status_code == 200
                _assert_continuous(resp.json()["segments"])
                results.append(
                    (resp.status_code, int(resp.json()["diagnostics"]["graph_revision"]))
                )
            return results

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_ing = pool.submit(_run_ingestion)
            f_rts = pool.submit(_run_routes)
            ing_status = f_ing.result(timeout=20.0)
            route_results = f_rts.result(timeout=20.0)

        assert ing_status == UploadStatus.ACTIVE.value
        # Every concurrent route saw a clean committed revision (1 or 2), never partial!
        assert all(code == 200 and rev in (1, 2) for code, rev in route_results)
