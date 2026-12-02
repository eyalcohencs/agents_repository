"""Real-PostGIS/pgRouting Testcontainers integration tests for T-017.

Independently verifies every T-017 acceptance criterion against a live PostgreSQL + PostGIS +
pgRouting database migrated via Alembic ``upgrade head`` with real FastAPI HTTP routes,
real T-010 session auth, real T-015 entitlement checks, and real T-014 concurrent ingestion:

- AC-33: Unrated edges default to ``initial_difficulty`` (batch/default level 1); T-014 edge
  reuse leaves ``initial_difficulty`` and explicit ratings untouched; first explicit rating
  replaces fallback without averaging with ``initial_difficulty``.
- AC-34: Exact arithmetic mean & half-up rounding: ``[1,3]->2``, ``[1,2,2]->2``,
  ``[1,1,2]->1``, ``[1,2]->2``, ``[2,3]->3``.
- AC-74: Rating and viewport network endpoints allowed without route entitlement (0 uploads,
  ``FREE_ROUTE_CREATIONS=0``), grant 0 upload credit, enforce auth (guest 401, revoked/expired
  session 401, inactive 403), return 404 on unknown edge, and 422 on invalid payloads/path IDs.
- AC-75: One editable rating per ``(edge_id, user_id)``; repeated & concurrent updates by the
  same user produce zero duplicates and exact committed aggregates.
- AC-76: ``graph_metadata.revision`` increments atomically on every rating write and is
  reflected in both rating and viewport responses.
- AC-84: 10 distinct authenticated users concurrently rating the same edge -> zero lost
  updates, exact arithmetic mean, ``report_count == 10``, monotonic revision increment.
- AC-85: Concurrent ``PUT /api/network/edges/{id}/rating`` while real T-014 ingestion reuses
  that exact edge -> zero permanent deadlocks, ``initial_difficulty`` & explicit ratings intact,
  monotonic ``graph_revision``.
- AC-87: Oversized/country-wide bbox WITH forged ``zoom=15`` -> ``422 VIEWPORT_TOO_LARGE``;
  malformed/inverted/out-of-range bbox -> ``422 VALIDATION_ERROR``; ``zoom < min_zoom`` ->
  empty ``edges=[]`` & ``truncated=False``; ``LIMIT+1`` -> ``truncated=True`` with deterministic
  ``ORDER BY edge_id ASC``.
- AC-88: Per-user sliding-window rate limits return ``429 RATE_LIMITED`` with ``Retry-After``
  on both ``GET /api/network/edges`` and ``PUT /api/network/edges/{id}/rating`` with user
  isolation.
- AC-93: Zero uploader or other-rater PII in viewport and rating responses; caller sees only
  their own ``user_rating``.
- AC-103: Trail Master (10+ ACTIVE uploads) and Explorer (0 uploads) ratings are weighted
  strictly equally.
"""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth import AuthSettings, CSRFMiddleware, auth_router, get_auth_settings
from app.configuration.models import DEFAULT_APP_CONFIG
from app.contracts.common import ContributionLevelKey, ErrorCode, UploadStatus, UserRole
from app.core.config import Settings, get_settings
from app.core.models import Edge, EdgeRating, Upload, User, UserSession
from app.core.rate_limit import (
    RateLimitSettings,
    get_rate_limit_settings,
    register_rate_limit_exception_handler,
)
from app.domain.geo.parser import compute_file_sha256, parse_gpx
from app.eligibility.router import router as eligibility_router
from app.integrations.storage.local import LocalFileStorageAdapter
from app.main import create_app
from app.network import (
    NetworkSettings,
    get_network_settings,
    reset_network_limiters,
)
from app.network import (
    router as network_router,
)
from app.ratings import reset_ratings_limiters
from app.ratings import router as ratings_router
from app.workers.ingestion_jobs import handle_ingest_upload
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}

SENSITIVE_PII_KEYS: frozenset[str] = frozenset(
    {
        "username",
        "email",
        "first_name",
        "last_name",
        "password_hash",
        "user_id",
        "uploader_id",
        "author_id",
        "rater_id",
        "upload_id",
        "file_sha256",
        "original_ref",
        "session_id",
    }
)


@pytest.fixture(autouse=True)
def _reset_t017_caches_and_limiters() -> Generator[None, None, None]:
    """Ensure cached settings and in-process limiters never leak across tests."""
    get_auth_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    get_network_settings.cache_clear()
    reset_network_limiters()
    reset_ratings_limiters()
    yield
    reset_network_limiters()
    reset_ratings_limiters()
    get_network_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    get_auth_settings.cache_clear()


@pytest.fixture(scope="module")
def t017_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Run Alembic ``upgrade head`` once per module on the PostGIS/pgRouting container."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(
        postgres_db_url,
        pool_pre_ping=True,
        pool_size=15,
        max_overflow=15,
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(t017_db_engine: Engine) -> sessionmaker[Session]:
    """Reset graph, rating, upload, and auth tables before each test."""
    with t017_db_engine.begin() as conn:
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
        bind=t017_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _build_t017_app(
    database_url: str,
    *,
    min_zoom: int = 12,
    network_settings: NetworkSettings | None = None,
    rate_limit_settings: RateLimitSettings | None = None,
    db_pool_size: int = 15,
    db_max_overflow: int = 15,
) -> FastAPI:
    """Build test FastAPI app mounting auth + eligibility + network + ratings routers."""
    settings = Settings(
        app_env="test",
        database_url=database_url,
        cookie_secure=False,
        network_layer_min_zoom=min_zoom,
        db_pool_size=db_pool_size,
        db_max_overflow=db_max_overflow,
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_auth_settings] = lambda: AuthSettings()
    resolved_network_settings = (
        network_settings if network_settings is not None else NetworkSettings(_env_file=None)
    )
    app.dependency_overrides[get_network_settings] = lambda: resolved_network_settings
    if rate_limit_settings is not None:
        app.dependency_overrides[get_rate_limit_settings] = lambda: rate_limit_settings
    else:
        app.dependency_overrides[get_rate_limit_settings] = lambda: RateLimitSettings(
            _env_file=None,
            rate_limit_enabled=True,
            rate_limit_network_edges_max_requests=500,
            rate_limit_network_edges_max_concurrent=50,
            rate_limit_edge_rating_max_requests=500,
            rate_limit_edge_rating_max_concurrent=50,
        )
    app.include_router(auth_router)
    app.include_router(eligibility_router)
    app.include_router(network_router)
    app.include_router(ratings_router)
    app.add_middleware(CSRFMiddleware, allowed_origins=("http://testserver",))
    register_rate_limit_exception_handler(app)
    return app


def _register_and_login(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    *,
    username: str,
    email: str,
    password: str = "TrailPass1@",
    first_name: str = "Trail",
    last_name: str = "Rider",
    role: str = UserRole.REGULAR.value,
) -> tuple[int, dict[str, str]]:
    """Register + login a user and return ``(user_id, auth_headers_with_cookie)``."""
    reg = client.post(
        "/api/auth/register",
        json={
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "username": username,
            "password": password,
        },
        headers=SAME_ORIGIN_HEADERS,
    )
    assert reg.status_code == 201, reg.text

    with db_session_factory() as db, db.begin():
        user = db.execute(select(User).where(User.username == username)).scalar_one()
        user_id = int(user.id)
        if role != UserRole.REGULAR.value:
            user.user_type = role

    login = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert login.status_code == 200, login.text
    cookie_header = "; ".join(f"{k}={v}" for k, v in login.cookies.items())
    assert cookie_header
    client.cookies.clear()
    return user_id, {**SAME_ORIGIN_HEADERS, "Cookie": cookie_header}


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
                    ns.id,
                    nt.id,
                    ST_MakeLine(ns.geom, nt.geom),
                    GREATEST(
                        ST_Distance(ns.geom::geography, nt.geom::geography),
                        1.0
                    ),
                    :diff
                FROM nodes ns, nodes nt
                WHERE ns.id = :src AND nt.id = :tgt
                RETURNING id
                """
            ),
            {"src": src_id, "tgt": tgt_id, "diff": initial_difficulty},
        ).scalar_one()
    )


def _build_gpx(
    points: Sequence[tuple[float, float, float | None]],
    *,
    name: str = "T017 Track",
) -> bytes:
    pt_lines: list[str] = []
    for lat, lon, ele in points:
        ele_xml = f"<ele>{ele}</ele>" if ele is not None else ""
        pt_lines.append(f'      <trkpt lat="{lat:.6f}" lon="{lon:.6f}">{ele_xml}</trkpt>')
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="OnTrackQA">\n'
        f"  <trk><name>{name}</name>\n"
        "    <trkseg>\n"
        + "\n".join(pt_lines)
        + "\n    </trkseg>\n  </trk>\n</gpx>\n"
    )
    return xml.encode("utf-8")


def _assert_no_pii_anywhere(payload: Any, forbidden_values: tuple[str, ...] = ()) -> None:
    """Recursively assert no PII keys or forbidden personal values appear in JSON payloads."""
    if isinstance(payload, dict):
        for k, v in payload.items():
            assert k not in SENSITIVE_PII_KEYS, f"Leaked PII key {k!r} in payload: {payload!r}"
            _assert_no_pii_anywhere(v, forbidden_values)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_pii_anywhere(item, forbidden_values)
    elif isinstance(payload, str):
        lowered = payload.lower()
        for val in forbidden_values:
            assert val.lower() not in lowered, f"Leaked PII value {val!r} in {payload!r}"


# ---------------------------------------------------------------------------
# AC-33: Default initial_difficulty, T-014 reuse immutability, first explicit
#        rating replaces fallback without averaging with initial_difficulty
# ---------------------------------------------------------------------------


def test_ac33_unrated_default_reuse_leaves_initial_untouched_and_first_rating_replaces_fallback(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    app = _build_t017_app(postgres_db_url)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    # Seed an unrated edge with default level 1 and another via real T-014 upload (difficulty=3)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.0)
        n2 = _insert_node(db, 32.6020, 35.0000, 125.0)
        default_edge_id = _insert_edge(db, n1, n2, initial_difficulty=1)

    with TestClient(app, base_url="http://testserver") as client:
        uid_a, hdr_a = _register_and_login(
            client, db_session_factory, username="DefaultUserA", email="ac33a@example.com"
        )
        uid_b, hdr_b = _register_and_login(
            client, db_session_factory, username="DefaultUserB", email="ac33b@example.com"
        )

        # Unrated default edge starts at avg=1.0, display_level=1, report_count=0, user_rating=None
        r_def = client.get(f"/api/network/edges/{default_edge_id}/rating", headers=hdr_a)
        assert r_def.status_code == 200, r_def.text
        assert r_def.json() == {
            "edge_id": default_edge_id,
            "avg_difficulty": 1.0,
            "display_level": 1,
            "report_count": 0,
            "user_rating": None,
            "graph_revision": 0,
        }

        # Real T-014 upload 1 with overall_difficulty=3 creates a new edge (initial_difficulty=3)
        track_pts = [(32.6100, 35.0100, 150.0), (32.6120, 35.0100, 180.0)]
        gpx_1 = _build_gpx(track_pts, name="Upload 1")
        parsed_1 = parse_gpx(gpx_1)
        key_1 = f"uploads/{uuid4().hex}/u1.gpx"
        storage.put_durable(key_1, gpx_1)
        with db_session_factory() as db, db.begin():
            up1 = Upload(
                id=uuid4(),
                user_id=uid_a,
                filename="u1.gpx",
                original_ref=key_1,
                file_sha256=compute_file_sha256(gpx_1),
                normalized_fingerprint=parsed_1.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=3,
                accepted_at=datetime.now(UTC),
            )
            db.add(up1)
            up1_id = up1.id

        res1 = handle_ingest_upload(
            db_session_factory, up1_id, storage=storage, core_settings=core_settings
        )
        assert res1.status == UploadStatus.ACTIVE.value

        with db_session_factory() as db:
            ingested_edges = db.execute(
                select(Edge).where(Edge.id != default_edge_id).order_by(Edge.id.asc())
            ).scalars().all()
            assert len(ingested_edges) == 1
            reused_edge_id = int(ingested_edges[0].id)
            assert int(ingested_edges[0].initial_difficulty) == 3

        # Unrated ingested edge falls back to initial_difficulty=3 (report_count=0)
        r_before_reuse = client.get(f"/api/network/edges/{reused_edge_id}/rating", headers=hdr_a)
        assert r_before_reuse.status_code == 200
        assert r_before_reuse.json()["avg_difficulty"] == 3.0
        assert r_before_reuse.json()["display_level"] == 3
        assert r_before_reuse.json()["report_count"] == 0

        # Real T-014 upload 2 reuses the exact same edge with overall_difficulty=1 ->
        # initial_difficulty MUST stay 3 (untouched!)
        gpx_2 = _build_gpx(track_pts, name="Upload 2 Reuse")
        parsed_2 = parse_gpx(gpx_2)
        key_2 = f"uploads/{uuid4().hex}/u2.gpx"
        storage.put_durable(key_2, gpx_2)
        with db_session_factory() as db, db.begin():
            up2 = Upload(
                id=uuid4(),
                user_id=uid_b,
                filename="u2.gpx",
                original_ref=key_2,
                file_sha256=compute_file_sha256(gpx_2),
                normalized_fingerprint=parsed_2.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=1,
                accepted_at=datetime.now(UTC),
            )
            db.add(up2)
            up2_id = up2.id

        res2 = handle_ingest_upload(
            db_session_factory, up2_id, storage=storage, core_settings=core_settings
        )
        assert res2.status == UploadStatus.ACTIVE.value

        with db_session_factory() as db:
            edge_after_reuse = db.get(Edge, reused_edge_id)
            assert edge_after_reuse is not None
            assert int(edge_after_reuse.initial_difficulty) == 3

        # First explicit rating (difficulty=1) replaces initial_difficulty=3 completely!
        # Must NOT average (3 + 1) / 2 = 2.0; must be exact 1.0, display_level=1, report_count=1.
        r_first = client.put(
            f"/api/network/edges/{reused_edge_id}/rating",
            json={"difficulty": 1},
            headers=hdr_b,
        )
        assert r_first.status_code == 200, r_first.text
        body = r_first.json()
        assert body["edge_id"] == reused_edge_id
        assert body["avg_difficulty"] == 1.0
        assert body["display_level"] == 1
        assert body["report_count"] == 1
        assert body["user_rating"] == 1

        # Verify initial_difficulty column itself remains 3 while effective rating is 1.0
        with db_session_factory() as db:
            edge_row = db.get(Edge, reused_edge_id)
            assert edge_row is not None
            assert int(edge_row.initial_difficulty) == 3


# ---------------------------------------------------------------------------
# AC-34: Exact arithmetic mean & half-up rounding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ratings", "expected_avg", "expected_display"),
    [
        ([1, 3], 2.0, 2),
        ([1, 2, 2], 5.0 / 3.0, 2),
        ([1, 1, 2], 4.0 / 3.0, 1),
        ([1, 2], 1.5, 2),
        ([2, 3], 2.5, 3),
    ],
)
def test_ac34_exact_arithmetic_mean_and_half_up_rounding(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    ratings: list[int],
    expected_avg: float,
    expected_display: int,
) -> None:
    app = _build_t017_app(postgres_db_url)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6500, 35.0500, 200.0)
        n2 = _insert_node(db, 32.6510, 35.0510, 210.0)
        # Use initial_difficulty=3 to simultaneously prove it is excluded from mean
        edge_id = _insert_edge(db, n1, n2, initial_difficulty=3)

    with TestClient(app, base_url="http://testserver") as client:
        last_headers: dict[str, str] = {}
        last_body: dict[str, Any] = {}
        for idx, diff in enumerate(ratings):
            _, hdrs = _register_and_login(
                client,
                db_session_factory,
                username=f"MeanUser{chr(65 + idx)}",
                email=f"mean{idx}@example.com",
            )
            last_headers = hdrs
            resp = client.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": diff},
                headers=hdrs,
            )
            assert resp.status_code == 200, resp.text
            last_body = resp.json()

        assert math.isclose(last_body["avg_difficulty"], expected_avg, rel_tol=1e-9, abs_tol=1e-9)
        assert last_body["display_level"] == expected_display
        assert last_body["report_count"] == len(ratings)

        # Verify GET /api/network/edges/{id}/rating and GET /api/network/edges agree identically
        r_get = client.get(f"/api/network/edges/{edge_id}/rating", headers=last_headers)
        assert r_get.status_code == 200
        assert math.isclose(
            r_get.json()["avg_difficulty"], expected_avg, rel_tol=1e-9, abs_tol=1e-9
        )
        assert r_get.json()["display_level"] == expected_display
        assert r_get.json()["report_count"] == len(ratings)

        r_vp = client.get(
            "/api/network/edges",
            params={"bbox": "35.04,32.64,35.06,32.66", "zoom": 14},
            headers=last_headers,
        )
        assert r_vp.status_code == 200
        vp_edges = r_vp.json()["edges"]
        assert len(vp_edges) == 1
        assert vp_edges[0]["edge_id"] == edge_id
        assert math.isclose(
            vp_edges[0]["avg_difficulty"], expected_avg, rel_tol=1e-9, abs_tol=1e-9
        )
        assert vp_edges[0]["display_level"] == expected_display
        assert vp_edges[0]["report_count"] == len(ratings)


# ---------------------------------------------------------------------------
# AC-74: Zero route-entitlement required, 0 upload credit granted, auth/404/422
# ---------------------------------------------------------------------------


def test_ac74_entitlement_independence_zero_credit_auth_404_and_validation(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t017_app(postgres_db_url)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.0)
        n2 = _insert_node(db, 32.6010, 35.0010, 110.0)
        edge_id = _insert_edge(db, n1, n2, initial_difficulty=1)

    with TestClient(app, base_url="http://testserver") as client:
        # 1. Guest requests -> 401 UNAUTHORIZED on all 3 T-017 endpoints
        g_vp = client.get("/api/network/edges", params={"bbox": "34.9,32.5,35.1,32.7", "zoom": 14})
        assert g_vp.status_code == 401
        assert g_vp.json()["code"] == ErrorCode.UNAUTHORIZED.value

        g_get = client.get(f"/api/network/edges/{edge_id}/rating")
        assert g_get.status_code == 401
        assert g_get.json()["code"] == ErrorCode.UNAUTHORIZED.value

        g_put = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 2},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert g_put.status_code == 401
        assert g_put.json()["code"] == ErrorCode.UNAUTHORIZED.value

        # 2. Regular user with 0 uploads and FREE_ROUTE_CREATIONS=0 (NOT route-entitled)
        uid_reg, hdr_reg = _register_and_login(
            client, db_session_factory, username="NoRouteRider", email="noroute@example.com"
        )
        ent_before = client.get("/api/me/entitlement", headers=hdr_reg)
        assert ent_before.status_code == 200
        assert ent_before.json()["allowed"] is False
        assert ent_before.json()["qualifying_count"] == 0

        # Viewport, GET rating, and PUT rating all succeed 200 despite allowed=False
        assert (
            client.get(
                "/api/network/edges",
                params={"bbox": "34.99,32.59,35.02,32.62", "zoom": 14},
                headers=hdr_reg,
            ).status_code
            == 200
        )
        assert (
            client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_reg).status_code == 200
        )
        r_rate = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_reg,
        )
        assert r_rate.status_code == 200

        # Zero upload credit granted: entitlement still disallowed and qualifying_count == 0
        ent_after = client.get("/api/me/entitlement", headers=hdr_reg)
        assert ent_after.status_code == 200
        assert ent_after.json()["allowed"] is False
        assert ent_after.json()["qualifying_count"] == 0
        assert ent_after.json()["contribution_level"]["active_count"] == 0

        # 3. Unknown edge -> 404 NOT_FOUND on GET and PUT
        r_404_get = client.get("/api/network/edges/999999/rating", headers=hdr_reg)
        assert r_404_get.status_code == 404
        assert r_404_get.json()["code"] == ErrorCode.NOT_FOUND.value

        r_404_put = client.put(
            "/api/network/edges/999999/rating",
            json={"difficulty": 2},
            headers=hdr_reg,
        )
        assert r_404_put.status_code == 404
        assert r_404_put.json()["code"] == ErrorCode.NOT_FOUND.value

        # 4. Invalid rating payloads & invalid path IDs -> 422 VALIDATION_ERROR
        invalid_payloads: list[dict[str, Any]] = [
            {},
            {"difficulty": 0},
            {"difficulty": 4},
            {"difficulty": -1},
            {"difficulty": 1.5},
            {"difficulty": True},
            {"difficulty": False},
            {"difficulty": "2"},
            {"difficulty": None},
            {"difficulty": 2, "extra_field": "forbid"},
        ]
        for bad in invalid_payloads:
            resp = client.put(
                f"/api/network/edges/{edge_id}/rating",
                json=bad,
                headers=hdr_reg,
            )
            assert resp.status_code == 422, (bad, resp.status_code, resp.text)

        assert client.get("/api/network/edges/0/rating", headers=hdr_reg).status_code == 422
        assert (
            client.put(
                "/api/network/edges/0/rating",
                json={"difficulty": 1},
                headers=hdr_reg,
            ).status_code
            == 422
        )

        # 5. Revoked session -> 401
        _, hdr_rev = _register_and_login(
            client, db_session_factory, username="RevokedRater", email="revrater@example.com"
        )
        with db_session_factory() as db, db.begin():
            sess = db.execute(
                select(UserSession)
                .join(User, User.id == UserSession.user_id)
                .where(User.username == "RevokedRater")
            ).scalar_one()
            sess.revoked_at = datetime.now(UTC)
        r_rev = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 1},
            headers=hdr_rev,
        )
        assert r_rev.status_code == 401

        # 6. Inactive user -> 403 ACCOUNT_INACTIVE on all 3 endpoints
        with db_session_factory() as db, db.begin():
            u = db.get(User, uid_reg)
            assert u is not None
            u.user_type = UserRole.INACTIVE.value

        in_vp = client.get(
            "/api/network/edges",
            params={"bbox": "34.99,32.59,35.02,32.62", "zoom": 14},
            headers=hdr_reg,
        )
        assert in_vp.status_code == 403
        assert in_vp.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value

        in_get = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_reg)
        assert in_get.status_code == 403
        assert in_get.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value

        in_put = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 1},
            headers=hdr_reg,
        )
        assert in_put.status_code == 403
        assert in_put.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value


# ---------------------------------------------------------------------------
# AC-75 & AC-76: One editable rating per user/edge, repeated & concurrent
#                same-user updates, atomic graph_metadata.revision increments
# ---------------------------------------------------------------------------


def test_ac75_ac76_editable_single_rating_concurrent_same_user_and_atomic_revision(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t017_app(postgres_db_url)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.0)
        n2 = _insert_node(db, 32.6020, 35.0020, 130.0)
        edge_id = _insert_edge(db, n1, n2, initial_difficulty=1)

    with TestClient(app, base_url="http://testserver") as main_client:
        uid, hdrs = _register_and_login(
            main_client, db_session_factory, username="EditRater", email="editrater@example.com"
        )

        # Sequential edits: 1 -> 3 -> 2; report_count stays 1; revision strictly increments
        revs: list[int] = []
        for val in (1, 3, 2):
            resp = main_client.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": val},
                headers=hdrs,
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["report_count"] == 1
            assert body["avg_difficulty"] == float(val)
            assert body["display_level"] == val
            assert body["user_rating"] == val
            revs.append(int(body["graph_revision"]))

        assert revs == [1, 2, 3]

        # Concurrent updates by the SAME user across 8 threads -> zero duplicates, 8 more rev bumps
        n_workers = 8
        barrier = threading.Barrier(n_workers)
        values = [1, 2, 3, 1, 2, 3, 2, 3]

        def _worker(diff: int) -> tuple[int, int]:
            c = TestClient(app, base_url="http://testserver")
            barrier.wait(timeout=10.0)
            r = c.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": diff},
                headers=hdrs,
            )
            assert r.status_code == 200, r.text
            b = r.json()
            assert b["report_count"] == 1
            return int(b["graph_revision"]), int(b["user_rating"])

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = [pool.submit(_worker, d) for d in values]
            results = [f.result(timeout=20.0) for f in futs]

        returned_revs = sorted(r[0] for r in results)
        # Strict atomic revision increments: every write gets a unique revision 4..11
        assert returned_revs == list(range(4, 4 + n_workers))

        # Exactly 1 row in edge_ratings for (edge_id, uid), matching GET endpoint & graph_metadata
        with db_session_factory() as db:
            row_count = int(
                db.execute(
                    select(func.count())
                    .select_from(EdgeRating)
                    .where(EdgeRating.edge_id == edge_id, EdgeRating.user_id == uid)
                ).scalar_one()
            )
            assert row_count == 1
            stored = db.execute(
                select(EdgeRating).where(EdgeRating.edge_id == edge_id, EdgeRating.user_id == uid)
            ).scalar_one()
            db_rev = int(
                db.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one()
            )
            assert db_rev == 3 + n_workers

        r_final = main_client.get(f"/api/network/edges/{edge_id}/rating", headers=hdrs)
        assert r_final.status_code == 200
        assert r_final.json()["report_count"] == 1
        assert r_final.json()["user_rating"] == int(stored.difficulty)
        assert r_final.json()["avg_difficulty"] == float(stored.difficulty)
        assert r_final.json()["graph_revision"] == 3 + n_workers


# ---------------------------------------------------------------------------
# AC-84: 10 distinct authenticated users concurrently rating same edge
# ---------------------------------------------------------------------------


def test_ac84_ten_distinct_users_concurrently_rating_same_edge_zero_lost_updates(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t017_app(postgres_db_url)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.0)
        n2 = _insert_node(db, 32.6030, 35.0030, 140.0)
        edge_id = _insert_edge(db, n1, n2, initial_difficulty=1)

    # 10 ratings: sum = 1+2+3+1+2+3+2+3+3+2 = 22 -> mean = 2.2 -> display_level = 2
    planned_ratings = [1, 2, 3, 1, 2, 3, 2, 3, 3, 2]
    expected_mean = sum(planned_ratings) / len(planned_ratings)
    assert math.isclose(expected_mean, 2.2, rel_tol=1e-9)

    with TestClient(app, base_url="http://testserver") as main_client:
        user_headers: list[dict[str, str]] = []
        for idx in range(10):
            _, hdrs = _register_and_login(
                main_client,
                db_session_factory,
                username=f"ConcRater{chr(65 + idx)}",
                email=f"concrater{idx}@example.com",
            )
            user_headers.append(hdrs)

        barrier = threading.Barrier(10)

        def _submit_rating(idx: int) -> dict[str, Any]:
            c = TestClient(app, base_url="http://testserver")
            barrier.wait(timeout=10.0)
            resp = c.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": planned_ratings[idx]},
                headers=user_headers[idx],
            )
            assert resp.status_code == 200, (idx, resp.status_code, resp.text)
            return dict(resp.json())

        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(_submit_rating, idx) for idx in range(10)]
            responses = [f.result(timeout=30.0) for f in futs]

        # Every concurrent write produced a distinct monotonic revision 1..10
        revisions = sorted(int(r["graph_revision"]) for r in responses)
        assert revisions == list(range(1, 11))
        counts = sorted(int(r["report_count"]) for r in responses)
        assert counts == list(range(1, 11))

        # Final committed state verified via both GET endpoint and raw DB
        final_get = main_client.get(f"/api/network/edges/{edge_id}/rating", headers=user_headers[0])
        assert final_get.status_code == 200
        body = final_get.json()
        assert body["report_count"] == 10
        assert math.isclose(body["avg_difficulty"], expected_mean, rel_tol=1e-9, abs_tol=1e-9)
        assert body["display_level"] == 2
        assert body["user_rating"] == planned_ratings[0]
        assert body["graph_revision"] == 10

        with db_session_factory() as db:
            db_count = int(
                db.execute(
                    select(func.count())
                    .select_from(EdgeRating)
                    .where(EdgeRating.edge_id == edge_id)
                ).scalar_one()
            )
            assert db_count == 10


# ---------------------------------------------------------------------------
# AC-85: Concurrent PUT rating while T-014 ingestion reuses that exact edge
# ---------------------------------------------------------------------------


def test_ac85_concurrent_rating_and_t014_edge_reuse_zero_deadlocks_and_intact_state(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    app = _build_t017_app(postgres_db_url)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    # Seed initial track via real T-014 ingestion (initial_difficulty=2)
    shared_pts = [
        (32.6200, 35.0200, 100.0),
        (32.6210, 35.0200, 110.0),
        (32.6220, 35.0200, 120.0),
    ]
    gpx_seed = _build_gpx(shared_pts, name="Seed Track")
    parsed_seed = parse_gpx(gpx_seed)
    seed_key = f"uploads/{uuid4().hex}/seed.gpx"
    storage.put_durable(seed_key, gpx_seed)

    with TestClient(app, base_url="http://testserver") as main_client:
        uploader_id, _ = _register_and_login(
            main_client, db_session_factory, username="ReuseUploader", email="ac85up@example.com"
        )
        rater_headers: list[dict[str, str]] = []
        for idx in range(5):
            _, hdrs = _register_and_login(
                main_client,
                db_session_factory,
                username=f"ReuseRater{chr(65 + idx)}",
                email=f"ac85r{idx}@example.com",
            )
            rater_headers.append(hdrs)

        with db_session_factory() as db, db.begin():
            seed_up = Upload(
                id=uuid4(),
                user_id=uploader_id,
                filename="seed.gpx",
                original_ref=seed_key,
                file_sha256=compute_file_sha256(gpx_seed),
                normalized_fingerprint=parsed_seed.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=2,
                accepted_at=datetime.now(UTC),
            )
            db.add(seed_up)
            seed_up_id = seed_up.id

        seed_res = handle_ingest_upload(
            db_session_factory, seed_up_id, storage=storage, core_settings=core_settings
        )
        assert seed_res.status == UploadStatus.ACTIVE.value

        with db_session_factory() as db:
            edges = db.execute(select(Edge).order_by(Edge.id.asc())).scalars().all()
            assert len(edges) >= 1
            target_edge_id = int(edges[0].id)
            rev_before = int(
                db.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one()
            )
            assert rev_before >= 1

        # Prepare 2 concurrent T-014 uploads that reuse target_edge_id + extend the trail
        reuse_upload_ids: list[Any] = []
        for i in range(2):
            ext_pts = [
                *shared_pts,
                (32.6230 + i * 0.001, 35.0200, 130.0 + i * 10.0),
                (32.6240 + i * 0.001, 35.0200, 140.0 + i * 10.0),
            ]
            gpx_reuse = _build_gpx(ext_pts, name=f"Reuse Track {i}")
            parsed_reuse = parse_gpx(gpx_reuse)
            r_key = f"uploads/{uuid4().hex}/reuse_{i}.gpx"
            storage.put_durable(r_key, gpx_reuse)
            with db_session_factory() as db, db.begin():
                up = Upload(
                    id=uuid4(),
                    user_id=uploader_id,
                    filename=f"reuse_{i}.gpx",
                    original_ref=r_key,
                    file_sha256=compute_file_sha256(gpx_reuse),
                    normalized_fingerprint=parsed_reuse.normalized_fingerprint,
                    status=UploadStatus.PENDING.value,
                    overall_difficulty=1,  # Must NOT overwrite existing edge initial_difficulty=2!
                    accepted_at=datetime.now(UTC),
                )
                db.add(up)
                reuse_upload_ids.append(up.id)

        # Fire 5 concurrent ratings (each doing 2 PUTs = 10 writes) + 2 concurrent T-014 ingestions
        barrier = threading.Barrier(7)
        final_diffs = [3, 3, 2, 1, 3]

        def _rate_worker(idx: int) -> list[int]:
            c = TestClient(app, base_url="http://testserver")
            barrier.wait(timeout=10.0)
            revs_seen: list[int] = []
            for d in (1, final_diffs[idx]):
                r = c.put(
                    f"/api/network/edges/{target_edge_id}/rating",
                    json={"difficulty": d},
                    headers=rater_headers[idx],
                )
                assert r.status_code == 200, (idx, d, r.status_code, r.text)
                revs_seen.append(int(r.json()["graph_revision"]))
            assert revs_seen[1] > revs_seen[0]
            return revs_seen

        def _ingest_worker(up_id: Any) -> str | None:
            barrier.wait(timeout=10.0)
            out = handle_ingest_upload(
                db_session_factory, up_id, storage=storage, core_settings=core_settings
            )
            return out.status

        with ThreadPoolExecutor(max_workers=7) as pool:
            r_futs = [pool.submit(_rate_worker, idx) for idx in range(5)]
            i_futs = [pool.submit(_ingest_worker, up_id) for up_id in reuse_upload_ids]
            ingest_statuses = [f.result(timeout=30.0) for f in i_futs]
            rating_revs = [rev for f in r_futs for rev in f.result(timeout=30.0)]

        assert ingest_statuses == [UploadStatus.ACTIVE.value, UploadStatus.ACTIVE.value]
        assert len(set(rating_revs)) == 10

        # Verify zero lost updates, untouched initial_difficulty=2, exact mean, monotonic revision
        expected_mean = sum(final_diffs) / len(final_diffs)  # 12/5 = 2.4 -> display_level 2
        final_resp = main_client.get(
            f"/api/network/edges/{target_edge_id}/rating", headers=rater_headers[0]
        )
        assert final_resp.status_code == 200
        body = final_resp.json()
        assert body["report_count"] == 5
        assert math.isclose(body["avg_difficulty"], expected_mean, rel_tol=1e-9, abs_tol=1e-9)
        assert body["display_level"] == 2
        assert body["graph_revision"] == rev_before + 10 + 2

        with db_session_factory() as db:
            edge = db.get(Edge, target_edge_id)
            assert edge is not None
            assert int(edge.initial_difficulty) == 2


# ---------------------------------------------------------------------------
# AC-87: Viewport bbox validation, forged zoom protection, min_zoom, LIMIT+1
# ---------------------------------------------------------------------------


def test_ac87_viewport_bbox_forged_zoom_min_zoom_and_limit_truncation(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    net_cfg = NetworkSettings(
        _env_file=None,
        network_layer_max_bbox_span_deg=0.5,
        network_layer_max_bbox_area_deg2=0.20,
        network_layer_max_edges=3,
    )
    app = _build_t017_app(postgres_db_url, min_zoom=12, network_settings=net_cfg)

    # Seed 5 edges inside bbox [35.0, 32.6, 35.1, 32.7] + 1 edge far outside bbox
    inside_ids: list[int] = []
    with db_session_factory() as db, db.begin():
        for i in range(5):
            na = _insert_node(db, 32.61 + i * 0.01, 35.01, 100.0 + i)
            nb = _insert_node(db, 32.615 + i * 0.01, 35.02, 105.0 + i)
            inside_ids.append(_insert_edge(db, na, nb, initial_difficulty=1))

        # Outside bbox (Tel Aviv area)
        no1 = _insert_node(db, 32.08, 34.78, 20.0)
        no2 = _insert_node(db, 32.09, 34.79, 25.0)
        outside_edge_id = _insert_edge(db, no1, no2, initial_difficulty=2)
        db.execute(text("UPDATE graph_metadata SET revision = 7 WHERE id = 1"))

    with TestClient(app, base_url="http://testserver") as client:
        _, hdrs = _register_and_login(
            client, db_session_factory, username="VpRider", email="vprider@example.com"
        )

        # 1. Country-wide / oversized bbox WITH forged zoom=15 -> 422 VIEWPORT_TOO_LARGE
        oversized_cases = [
            ("34.0,29.5,35.9,33.3", 15),  # Country-wide Israel bbox + forged high zoom
            ("34.0,29.5,35.9,33.3", 8),  # Country-wide bbox + low zoom (still rejected!)
            ("35.0,32.0,35.6,32.1", 16),  # lng_span=0.6 > 0.5
            ("35.0,32.0,35.1,32.6", 16),  # lat_span=0.6 > 0.5
            ("35.0,32.0,35.48,32.48", 16),  # span=0.48 <= 0.5, area=0.2304 > 0.20
        ]
        for bbox_str, zoom_val in oversized_cases:
            r_big = client.get(
                "/api/network/edges",
                params={"bbox": bbox_str, "zoom": zoom_val},
                headers=hdrs,
            )
            assert r_big.status_code == 422, (bbox_str, zoom_val, r_big.text)
            assert r_big.json()["code"] == ErrorCode.VIEWPORT_TOO_LARGE.value

        # 2. Malformed / inverted / out-of-range / NaN / Inf bbox -> 422 VALIDATION_ERROR
        malformed_bboxes = [
            "",
            "35.0,32.6,35.1",
            "35.0,32.6,35.1,32.7,99",
            "abc,32.6,35.1,32.7",
            "NaN,32.6,35.1,32.7",
            "35.0,-inf,35.1,32.7",
            "35.1,32.6,35.0,32.7",  # inverted lng
            "35.0,32.7,35.1,32.6",  # inverted lat
            "35.0,32.6,35.0,32.7",  # zero lng span
            "-181.0,32.6,-180.5,32.7",  # out-of-range lng
            "35.0,-91.0,35.1,-90.5",  # out-of-range lat
        ]
        for bad_bbox in malformed_bboxes:
            r_bad = client.get(
                "/api/network/edges",
                params={"bbox": bad_bbox, "zoom": 14},
                headers=hdrs,
            )
            assert r_bad.status_code == 422, (bad_bbox, r_bad.text)
            assert r_bad.json()["code"] == ErrorCode.VALIDATION_ERROR.value

        # Invalid zoom bounds -> 422
        assert (
            client.get(
                "/api/network/edges",
                params={"bbox": "35.0,32.6,35.1,32.7", "zoom": 0},
                headers=hdrs,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/network/edges",
                params={"bbox": "35.0,32.6,35.1,32.7", "zoom": 23},
                headers=hdrs,
            ).status_code
            == 422
        )

        # 3. Valid bbox with zoom < min_zoom (11 < 12) -> empty edges, truncated=False, current rev
        r_low = client.get(
            "/api/network/edges",
            params={"bbox": "35.0,32.6,35.1,32.7", "zoom": 11},
            headers=hdrs,
        )
        assert r_low.status_code == 200, r_low.text
        assert r_low.json() == {"edges": [], "truncated": False, "graph_revision": 7}

        # 4. Valid bbox with zoom >= min_zoom and 5 matching edges vs max_edges=3 ->
        #    LIMIT+1 triggers truncated=True with deterministic ORDER BY edge_id ASC
        r_trunc = client.get(
            "/api/network/edges",
            params={"bbox": "35.0,32.6,35.1,32.7", "zoom": 12},
            headers=hdrs,
        )
        assert r_trunc.status_code == 200, r_trunc.text
        trunc_body = r_trunc.json()
        assert trunc_body["truncated"] is True
        assert trunc_body["graph_revision"] == 7
        returned_ids = [int(e["edge_id"]) for e in trunc_body["edges"]]
        assert returned_ids == inside_ids[:3]
        assert outside_edge_id not in returned_ids
        # Verify coordinate structure & elevations
        assert len(trunc_body["edges"][0]["points"]) >= 2
        assert trunc_body["edges"][0]["points"][0]["ele"] == 100.0
        assert trunc_body["edges"][0]["points"][-1]["ele"] == 105.0

        # 5. Tight bbox containing only 1 edge (<= max_edges=3) -> truncated=False
        r_single = client.get(
            "/api/network/edges",
            params={"bbox": "34.77,32.07,34.80,32.10", "zoom": 14},
            headers=hdrs,
        )
        assert r_single.status_code == 200
        s_body = r_single.json()
        assert s_body["truncated"] is False
        assert [int(e["edge_id"]) for e in s_body["edges"]] == [outside_edge_id]


# ---------------------------------------------------------------------------
# AC-88: Rate limits (429 + Retry-After) on GET /network/edges & PUT rating
# ---------------------------------------------------------------------------


def test_ac88_rate_limits_return_429_and_retry_after_with_user_isolation(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    rl_cfg = RateLimitSettings(
        _env_file=None,
        rate_limit_enabled=True,
        rate_limit_network_edges_max_requests=2,
        rate_limit_network_edges_window_seconds=60,
        rate_limit_network_edges_max_concurrent=4,
        rate_limit_edge_rating_max_requests=2,
        rate_limit_edge_rating_window_seconds=60,
        rate_limit_edge_rating_max_concurrent=4,
    )
    app = _build_t017_app(postgres_db_url, rate_limit_settings=rl_cfg)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.0)
        n2 = _insert_node(db, 32.6010, 35.0010, 110.0)
        edge_id = _insert_edge(db, n1, n2, initial_difficulty=1)

    with TestClient(app, base_url="http://testserver") as client:
        _, hdr_a = _register_and_login(
            client, db_session_factory, username="RlUserA", email="rla@example.com"
        )
        _, hdr_b = _register_and_login(
            client, db_session_factory, username="RlUserB", email="rlb@example.com"
        )

        # GET /api/network/edges: 2 allowed, 3rd -> 429 RATE_LIMITED + Retry-After
        vp_params = {"bbox": "34.99,32.59,35.02,32.62", "zoom": 14}
        assert client.get("/api/network/edges", params=vp_params, headers=hdr_a).status_code == 200
        assert client.get("/api/network/edges", params=vp_params, headers=hdr_a).status_code == 200
        r_vp_429 = client.get("/api/network/edges", params=vp_params, headers=hdr_a)
        assert r_vp_429.status_code == 429
        assert r_vp_429.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert "retry-after" in {k.lower() for k in r_vp_429.headers}
        assert int(r_vp_429.headers["Retry-After"]) >= 1

        # User B is NOT throttled by User A's bucket
        assert client.get("/api/network/edges", params=vp_params, headers=hdr_b).status_code == 200

        # PUT /api/network/edges/{id}/rating: 2 allowed, 3rd -> 429 RATE_LIMITED + Retry-After
        assert (
            client.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": 1},
                headers=hdr_a,
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": 2},
                headers=hdr_a,
            ).status_code
            == 200
        )
        r_put_429 = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_a,
        )
        assert r_put_429.status_code == 429
        assert r_put_429.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert "retry-after" in {k.lower() for k in r_put_429.headers}
        assert int(r_put_429.headers["Retry-After"]) >= 1

        # User B can still rate independently
        assert (
            client.put(
                f"/api/network/edges/{edge_id}/rating",
                json={"difficulty": 3},
                headers=hdr_b,
            ).status_code
            == 200
        )


# ---------------------------------------------------------------------------
# AC-93: Zero uploader/other-rater PII; caller sees only own user_rating
# ---------------------------------------------------------------------------


def test_ac93_zero_uploader_or_other_rater_pii_and_caller_only_user_rating(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    app = _build_t017_app(postgres_db_url)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    with TestClient(app, base_url="http://testserver") as client:
        uid_up, hdr_up = _register_and_login(
            client,
            db_session_factory,
            username="SecretUploaderAlpha",
            email="secret.uploader93@example.com",
            first_name="AliceSecret",
            last_name="Uploaderson",
        )
        _, hdr_r1 = _register_and_login(
            client,
            db_session_factory,
            username="SecretRaterAlpha",
            email="secret.alpha@example.com",
            first_name="BobSecret",
            last_name="Raterson",
        )
        _, hdr_r2 = _register_and_login(
            client,
            db_session_factory,
            username="ViewerBeta",
            email="viewer.beta@example.com",
        )

        # Ingest a real track owned by SecretUploader93
        gpx = _build_gpx([(32.6300, 35.0300, 110.0), (32.6320, 35.0300, 120.0)], name="PII Track")
        parsed = parse_gpx(gpx)
        key = f"uploads/{uuid4().hex}/pii_secret.gpx"
        storage.put_durable(key, gpx)
        with db_session_factory() as db, db.begin():
            up = Upload(
                id=uuid4(),
                user_id=uid_up,
                filename="pii_secret.gpx",
                original_ref=key,
                file_sha256=compute_file_sha256(gpx),
                normalized_fingerprint=parsed.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=2,
                accepted_at=datetime.now(UTC),
            )
            db.add(up)
            up_id = up.id

        assert (
            handle_ingest_upload(
                db_session_factory, up_id, storage=storage, core_settings=core_settings
            ).status
            == UploadStatus.ACTIVE.value
        )

        with db_session_factory() as db:
            edge_id = int(db.execute(select(Edge.id).limit(1)).scalar_one())

        # SecretRaterAlpha rates the edge as 3
        put_r1 = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_r1,
        )
        assert put_r1.status_code == 200
        assert put_r1.json()["user_rating"] == 3

        # ViewerBeta inspects GET rating BEFORE rating -> sees aggregate, user_rating=None, zero PII
        get_r2_before = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_r2)
        assert get_r2_before.status_code == 200
        b_before = get_r2_before.json()
        assert b_before["avg_difficulty"] == 3.0
        assert b_before["report_count"] == 1
        assert b_before["user_rating"] is None

        # ViewerBeta rates as 1 -> sees own user_rating=1, while SecretUploader93 still sees None
        put_r2 = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 1},
            headers=hdr_r2,
        )
        assert put_r2.status_code == 200
        assert put_r2.json()["user_rating"] == 1
        assert put_r2.json()["avg_difficulty"] == 2.0

        get_up = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_up)
        assert get_up.status_code == 200
        assert get_up.json()["user_rating"] is None

        vp_resp = client.get(
            "/api/network/edges",
            params={"bbox": "35.02,32.62,35.04,32.64", "zoom": 14},
            headers=hdr_r2,
        )
        assert vp_resp.status_code == 200
        assert len(vp_resp.json()["edges"]) == 1

        forbidden_vals = (
            "SecretUploaderAlpha",
            "secret.uploader93@example.com",
            "AliceSecret",
            "Uploaderson",
            "SecretRaterAlpha",
            "secret.alpha@example.com",
            "BobSecret",
            "Raterson",
            "pii_secret.gpx",
            str(up_id),
        )
        for payload in (put_r1.json(), b_before, put_r2.json(), get_up.json(), vp_resp.json()):
            _assert_no_pii_anywhere(payload, forbidden_vals)


# ---------------------------------------------------------------------------
# AC-103: Trail Master vs Explorer ratings weighted strictly equally
# ---------------------------------------------------------------------------


def test_ac103_trail_master_and_explorer_ratings_weighted_equally(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t017_app(postgres_db_url)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6400, 35.0400, 100.0)
        n2 = _insert_node(db, 32.6410, 35.0410, 110.0)
        edge_id = _insert_edge(db, n1, n2, initial_difficulty=1)

    with TestClient(app, base_url="http://testserver") as client:
        tm_uid, hdr_tm = _register_and_login(
            client, db_session_factory, username="TrailMasterUser", email="tm103@example.com"
        )
        _, hdr_exp = _register_and_login(
            client, db_session_factory, username="ExplorerUser", email="exp103@example.com"
        )

        # Grant Trail Master 20 ACTIVE uploads so contribution_level.badge_key == trail_master
        with db_session_factory() as db, db.begin():
            now = datetime.now(UTC)
            for idx in range(20):
                db.add(
                    Upload(
                        id=uuid4(),
                        user_id=tm_uid,
                        filename=f"tm_{idx}.gpx",
                        original_ref=f"uploads/tm_{idx}_{uuid4().hex}.gpx",
                        file_sha256=uuid4().hex + uuid4().hex,
                        normalized_fingerprint=f"fp-tm-{idx}-{uuid4().hex}",
                        status=UploadStatus.ACTIVE.value,
                        overall_difficulty=2,
                        accepted_at=now - timedelta(minutes=25 - idx),
                        processed_at=now - timedelta(minutes=25 - idx),
                    )
                )

        # Confirm distinct tiers via real T-015 entitlement API
        tm_ent = client.get("/api/me/entitlement", headers=hdr_tm).json()
        exp_ent = client.get("/api/me/entitlement", headers=hdr_exp).json()
        assert tm_ent["contribution_level"]["badge_key"] == ContributionLevelKey.TRAIL_MASTER.value
        assert exp_ent["contribution_level"]["badge_key"] == ContributionLevelKey.EXPLORER.value

        # Trail Master rates 3, Explorer rates 1 -> unweighted exact mean (3 + 1) / 2 = 2.0
        r_tm = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_tm,
        )
        assert r_tm.status_code == 200

        r_exp = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 1},
            headers=hdr_exp,
        )
        assert r_exp.status_code == 200
        body = r_exp.json()
        assert body["report_count"] == 2
        assert body["avg_difficulty"] == 2.0
        assert body["display_level"] == 2
