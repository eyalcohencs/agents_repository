"""Real-PostGIS/pgRouting Testcontainers integration tests for T-018.

Independently verifies every T-018 acceptance criterion against a live PostgreSQL + PostGIS +
pgRouting database migrated via Alembic ``upgrade head`` with real FastAPI HTTP routes,
real T-010 RBAC auth, real T-015 entitlement config loading, real T-014 ingestion, and
real T-017 edge ratings:

- AC-13: Guest ``401 UNAUTHORIZED``, regular ``403 FORBIDDEN``, and inactive
  ``403 ACCOUNT_INACTIVE`` on ALL 5 T-018 endpoints.
- AC-39: ``GET /api/admin/network/edges`` and ``GET /api/admin/network/nodes`` return ACTIVE
  graph data only (DRAFT/PENDING/REJECTED uploads & ``upload_segments`` excluded), RFC 7946
  ``[lng, lat]`` order, and finite-only ``ele`` handling (``[lng, lat, ele]`` vs ``[lng, lat]``).
- AC-41: Deterministic strong ETag ``304 Not Modified`` on unchanged repeats (strong, weak
  ``W/``, comma-separated list, ``*``), ``ETag`` + ``Cache-Control: private, no-cache`` on both
  200 and 304, automatic ``200`` refresh with new ETag after T-014 ingestion AND after T-017
  rating, and auth-first ``401``/``403`` even when matching ``If-None-Match`` is supplied.
- AC-42: ``GET /api/admin/users`` returns exact read-only columns ordered by ``id ASC`` with
  zero ``password_hash``, ``created_at``, or ``preferred_language``.
- AC-46: ``PUT /api/admin/config`` persists raw JSONB scalar numbers immediately reflected in
  ``GET /api/admin/config``, eligibility loader (``load_entitlement_config`` &
  ``GET /api/me/entitlement``), and ingestion loader (``load_snapping_config_from_db``) while
  leaving existing ``sessions.grace_until``, ``route_usage``, and
  ``uploads.ingestion_config_snapshot`` untouched.
- AC-47: Validation rejects ``0``/``-1``/``str``/``bool``/``NaN``/``Inf``/missing/extra fields
  with ``422`` leaving DB unchanged; DB error mid-update rolls back all 5 keys atomically;
  zero secrets or non-canonical keys exposed.
- AC-77: Independent metric updates leave existing committed graph and persisted ``RETRY``
  ``ingestion_config_snapshot`` untouched, and real T-014 re-ingestion honors the snapshot
  while fresh uploads adopt the updated DB config.
- AC-86: Single ``REPEATABLE READ READ ONLY`` MVCC snapshot consistency — concurrent rating
  and ingestion mutations while reading admin GeoJSON NEVER pair a newer ETag/revision with
  stale geometry/ratings or vice versa (verified both deterministically via mid-tx barrier
  and under concurrent HTTP read/write load).
- AC-93: Zero uploader or rating-author PII in admin network edges/nodes GeoJSON.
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

from app.admin import (
    ADMIN_NETWORK_CACHE_CONTROL,
    AdminNetworkCache,
    build_admin_network_etag,
    fetch_admin_network_edges,
    reset_admin_network_cache,
)
from app.admin import router as admin_router
from app.auth import AuthSettings, CSRFMiddleware, auth_router, get_auth_settings
from app.configuration.models import (
    CANONICAL_APP_CONFIG_KEYS,
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    CONFIG_KEY_MIN_REQUIRED_TRACKS,
    CONFIG_KEY_NODE_SNAP_RADIUS_M,
    CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
    CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.configuration.router import router as configuration_router
from app.contracts.common import ErrorCode, ReservationState, UploadStatus, UserRole
from app.core.config import Settings, get_settings
from app.core.models import (
    Edge,
    Node,
    RouteUsage,
    Upload,
    User,
    UserSession,
)
from app.core.rate_limit import (
    RateLimitSettings,
    get_rate_limit_settings,
    register_rate_limit_exception_handler,
)
from app.domain.geo.parser import compute_file_sha256, parse_gpx
from app.eligibility.router import router as eligibility_router
from app.eligibility.service import load_entitlement_config
from app.ingestion.config import load_snapping_config_from_db
from app.integrations.storage.local import LocalFileStorageAdapter
from app.main import create_app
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
def _reset_t018_caches_and_limiters() -> Generator[None, None, None]:
    """Ensure settings caches, admin TTL cache, and rating limiters never leak across tests."""
    get_auth_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    reset_admin_network_cache()
    reset_ratings_limiters()
    yield
    reset_admin_network_cache()
    reset_ratings_limiters()
    get_rate_limit_settings.cache_clear()
    get_auth_settings.cache_clear()


@pytest.fixture(scope="module")
def t018_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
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
def db_session_factory(t018_db_engine: Engine) -> sessionmaker[Session]:
    """Truncate mutable tables and restore canonical app_config defaults before each test."""
    with t018_db_engine.begin() as conn:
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
        bind=t018_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _build_t018_app(database_url: str) -> FastAPI:
    """Build test FastAPI app mounting auth + eligibility + ratings + configuration + admin."""
    settings = Settings(
        app_env="test",
        database_url=database_url,
        cookie_secure=False,
        db_pool_size=15,
        db_max_overflow=15,
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_auth_settings] = lambda: AuthSettings()
    app.dependency_overrides[get_rate_limit_settings] = lambda: RateLimitSettings(
        _env_file=None,
        rate_limit_enabled=True,
        rate_limit_edge_rating_max_requests=500,
        rate_limit_edge_rating_max_concurrent=50,
    )
    app.include_router(auth_router)
    app.include_router(eligibility_router)
    app.include_router(ratings_router)
    app.include_router(configuration_router)
    app.include_router(admin_router)
    app.add_middleware(CSRFMiddleware, allowed_origins=("http://testserver",))
    register_rate_limit_exception_handler(app)
    return app


def _register_and_login(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    *,
    username: str,
    email: str,
    password: str = "AdminPass1@",
    first_name: str = "Test",
    last_name: str = "User",
    role: str = UserRole.REGULAR.value,
) -> tuple[int, dict[str, str]]:
    """Register + login a user and return ``(user_id, headers_with_session_cookie)``."""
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
    name: str = "T018 Track",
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


def _valid_config_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "min_required_tracks": 2,
        "point_simplification_distance_m": 15.5,
        "node_snap_radius_m": 25.0,
        "free_route_creations": 3,
        "rejected_track_grace_period_hours": 12.5,
    }
    base.update(overrides)
    return base


def _assert_no_pii_anywhere(payload: Any, forbidden_values: tuple[str, ...] = ()) -> None:
    if isinstance(payload, dict):
        for k, v in payload.items():
            assert k not in SENSITIVE_PII_KEYS, f"Leaked PII key {k!r} in {payload!r}"
            _assert_no_pii_anywhere(v, forbidden_values)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_pii_anywhere(item, forbidden_values)
    elif isinstance(payload, str):
        lowered = payload.lower()
        for val in forbidden_values:
            assert val.lower() not in lowered, f"Leaked PII value {val!r} in {payload!r}"


# ---------------------------------------------------------------------------
# AC-13: Strict RBAC (guest 401, regular 403, inactive 403) on all 5 endpoints
# ---------------------------------------------------------------------------


def test_ac13_strict_admin_rbac_across_all_five_endpoints(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t018_app(postgres_db_url)
    endpoints: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/api/admin/config", None),
        ("PUT", "/api/admin/config", _valid_config_payload()),
        ("GET", "/api/admin/users", None),
        ("GET", "/api/admin/network/edges", None),
        ("GET", "/api/admin/network/nodes", None),
    ]

    with TestClient(app, base_url="http://testserver") as client:
        _, hdr_regular = _register_and_login(
            client,
            db_session_factory,
            username="RbacRegularUser",
            email="reg13@example.com",
            role=UserRole.REGULAR.value,
        )
        uid_inactive, hdr_inactive = _register_and_login(
            client,
            db_session_factory,
            username="RbacInactiveAdmin",
            email="inact13@example.com",
            role=UserRole.SYSTEM.value,
        )
        # Deactivate a previously system user -> must receive 403 ACCOUNT_INACTIVE
        with db_session_factory() as db, db.begin():
            u = db.get(User, uid_inactive)
            assert u is not None
            u.user_type = UserRole.INACTIVE.value

        _, hdr_admin = _register_and_login(
            client,
            db_session_factory,
            username="RbacRealAdmin",
            email="admin13@example.com",
            role=UserRole.SYSTEM.value,
        )

        for method, path, body in endpoints:
            # 1. Guest -> 401 UNAUTHORIZED
            r_guest = client.request(method, path, json=body, headers=SAME_ORIGIN_HEADERS)
            assert r_guest.status_code == 401, (method, path, r_guest.text)
            assert r_guest.json()["code"] == ErrorCode.UNAUTHORIZED.value

            # 2. Regular -> 403 FORBIDDEN
            r_reg = client.request(method, path, json=body, headers=hdr_regular)
            assert r_reg.status_code == 403, (method, path, r_reg.text)
            assert r_reg.json()["code"] == ErrorCode.FORBIDDEN.value

            # 3. Inactive -> 403 ACCOUNT_INACTIVE
            r_inact = client.request(method, path, json=body, headers=hdr_inactive)
            assert r_inact.status_code == 403, (method, path, r_inact.text)
            assert r_inact.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value

            # 4. Active system admin -> 200 OK
            r_ok = client.request(method, path, json=body, headers=hdr_admin)
            assert r_ok.status_code == 200, (method, path, r_ok.text)


# ---------------------------------------------------------------------------
# AC-39 & AC-93: ACTIVE-only GeoJSON, non-ACTIVE excluded, finite ele, zero PII
# ---------------------------------------------------------------------------


def test_ac39_ac93_active_only_geojson_ele_handling_and_zero_pii(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    app = _build_t018_app(postgres_db_url)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    with TestClient(app, base_url="http://testserver") as client:
        _, hdr_admin = _register_and_login(
            client,
            db_session_factory,
            username="AdminMapActive",
            email="admin39@example.com",
            role=UserRole.SYSTEM.value,
        )
        uid_up, _ = _register_and_login(
            client,
            db_session_factory,
            username="UploaderSecretAlpha",
            email="uploader.secret39@example.com",
            first_name="Confidential",
            last_name="Rider",
        )
        _, hdr_rater = _register_and_login(
            client,
            db_session_factory,
            username="RaterSecretAlpha",
            email="rater.secret39@example.com",
            first_name="Private",
            last_name="Rater",
        )

        # 1. Insert DRAFT, PENDING, and REJECTED uploads + upload_segments (NOT ACTIVE)
        with db_session_factory() as db, db.begin():
            now = datetime.now(UTC)
            for idx, st in enumerate(
                (UploadStatus.DRAFT, UploadStatus.PENDING, UploadStatus.REJECTED)
            ):
                up_non_active = Upload(
                    id=uuid4(),
                    user_id=uid_up,
                    filename=f"non_active_{st.value}.gpx",
                    original_ref=f"uploads/non_active_{idx}_{uuid4().hex}.gpx",
                    file_sha256=uuid4().hex + uuid4().hex,
                    normalized_fingerprint=f"fp-non-active-{idx}-{uuid4().hex}",
                    status=st.value,
                    overall_difficulty=2,
                    accepted_at=now if st != UploadStatus.DRAFT else None,
                    draft_expires_at=now + timedelta(hours=1) if st == UploadStatus.DRAFT else None,
                )
                db.add(up_non_active)
                db.flush()
                lat1 = 31.1 + idx * 0.01
                lat2 = 31.2 + idx * 0.01
                db.execute(
                    text(
                        "INSERT INTO upload_segments (upload_id, segment_index, geom) "
                        "VALUES (:uid, 0, ST_GeomFromText(:wkt, 4326))"
                    ),
                    {
                        "uid": up_non_active.id,
                        "wkt": f"LINESTRING(34.1 {lat1}, 34.2 {lat2})",
                    },
                )

        # Before any ACTIVE ingestion, admin edges & nodes must be empty!
        r_e0 = client.get("/api/admin/network/edges", headers=hdr_admin)
        r_n0 = client.get("/api/admin/network/nodes", headers=hdr_admin)
        assert r_e0.status_code == 200 and r_e0.json()["features"] == []
        assert r_n0.status_code == 200 and r_n0.json()["features"] == []

        # 2. Ingest one real ACTIVE track (with finite ele on first point, NULL ele on second)
        gpx = _build_gpx([(32.7000, 35.1000, 245.5), (32.7020, 35.1050, None)], name="Active39")
        parsed = parse_gpx(gpx)
        key = f"uploads/{uuid4().hex}/active39.gpx"
        storage.put_durable(key, gpx)
        with db_session_factory() as db, db.begin():
            up_act = Upload(
                id=uuid4(),
                user_id=uid_up,
                filename="active39.gpx",
                original_ref=key,
                file_sha256=compute_file_sha256(gpx),
                normalized_fingerprint=parsed.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=2,
                accepted_at=datetime.now(UTC),
            )
            db.add(up_act)
            up_act_id = up_act.id

        assert (
            handle_ingest_upload(
                db_session_factory, up_act_id, storage=storage, core_settings=core_settings
            ).status
            == UploadStatus.ACTIVE.value
        )

        # Also insert a committed node with PostgreSQL 'NaN' ele to test finite-only handling
        with db_session_factory() as db, db.begin():
            nan_node_id = int(
                db.execute(
                    text(
                        "INSERT INTO nodes (geom, ele) "
                        "VALUES ("
                        "  ST_SetSRID(ST_MakePoint(35.1100, 32.7100), 4326), "
                        "  'NaN'::double precision"
                        ") "
                        "RETURNING id"
                    )
                ).scalar_one()
            )
            edge_id = int(db.execute(select(Edge.id).limit(1)).scalar_one())

        # Rate the active edge via T-017 (also bumps graph_revision so cache refreshes)
        r_rate = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_rater,
        )
        assert r_rate.status_code == 200

        # 3. Verify ACTIVE edges GeoJSON
        r_edges = client.get("/api/admin/network/edges", headers=hdr_admin)
        assert r_edges.status_code == 200, r_edges.text
        eb = r_edges.json()
        assert eb["type"] == "FeatureCollection"
        assert len(eb["features"]) == 1
        feat = eb["features"][0]
        assert feat["type"] == "Feature"
        assert feat["id"] == edge_id
        assert feat["geometry"]["type"] == "LineString"
        # RFC 7946 [lng, lat] coordinate order (Israel lng ~35.1, lat ~32.7)
        coords = feat["geometry"]["coordinates"]
        assert len(coords) >= 2
        assert 35.0 < coords[0][0] < 35.2 and 32.6 < coords[0][1] < 32.8
        assert feat["properties"] == {
            "edge_id": edge_id,
            "length_m": feat["properties"]["length_m"],
            "avg_difficulty": 3.0,
            "display_level": 3,
            "report_count": 1,
        }
        assert feat["properties"]["length_m"] > 0.0

        # 4. Verify ACTIVE nodes GeoJSON (finite ele -> 3-tuple, NULL/NaN ele -> 2-tuple + ele=None)
        r_nodes = client.get("/api/admin/network/nodes", headers=hdr_admin)
        assert r_nodes.status_code == 200, r_nodes.text
        nb = r_nodes.json()
        assert nb["type"] == "FeatureCollection"
        assert len(nb["features"]) == 3  # 2 from active track + 1 NaN-ele node; 0 from drafts/etc.

        by_id = {int(f["id"]): f for f in nb["features"]}
        nan_feat = by_id[nan_node_id]
        assert nan_feat["geometry"]["type"] == "Point"
        assert len(nan_feat["geometry"]["coordinates"]) == 2
        assert nan_feat["properties"] == {"node_id": nan_node_id, "ele": None}

        finite_nodes = [f for f in nb["features"] if f["properties"]["ele"] is not None]
        null_ele_nodes = [
            f for f in nb["features"] if f["properties"]["ele"] is None and f["id"] != nan_node_id
        ]
        assert len(finite_nodes) == 1
        assert math.isclose(finite_nodes[0]["properties"]["ele"], 245.5, abs_tol=1e-6)
        assert len(finite_nodes[0]["geometry"]["coordinates"]) == 3
        assert math.isclose(finite_nodes[0]["geometry"]["coordinates"][2], 245.5, abs_tol=1e-6)
        assert len(null_ele_nodes) == 1
        assert len(null_ele_nodes[0]["geometry"]["coordinates"]) == 2

        # 5. AC-93: Zero uploader/rater PII anywhere in edges or nodes payloads
        forbidden = (
            "UploaderSecretAlpha",
            "uploader.secret39@example.com",
            "Confidential",
            "RaterSecretAlpha",
            "rater.secret39@example.com",
            "Private",
            "active39.gpx",
            str(up_act_id),
        )
        _assert_no_pii_anywhere(eb, forbidden)
        _assert_no_pii_anywhere(nb, forbidden)


# ---------------------------------------------------------------------------
# AC-41: ETag 304 caching, T-014 + T-017 invalidation, auth-first 401/403
# ---------------------------------------------------------------------------


def test_ac41_etag_304_invalidation_after_ingestion_and_rating_and_auth_first(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    app = _build_t018_app(postgres_db_url)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    with TestClient(app, base_url="http://testserver") as client:
        _, hdr_admin = _register_and_login(
            client,
            db_session_factory,
            username="AdminEtagUser",
            email="admin41@example.com",
            role=UserRole.SYSTEM.value,
        )
        uid_reg, hdr_reg = _register_and_login(
            client,
            db_session_factory,
            username="RegEtagUser",
            email="reg41@example.com",
            role=UserRole.REGULAR.value,
        )
        uid_inact, hdr_inact = _register_and_login(
            client,
            db_session_factory,
            username="InactEtagUser",
            email="inact41@example.com",
            role=UserRole.SYSTEM.value,
        )
        with db_session_factory() as db, db.begin():
            u = db.get(User, uid_inact)
            assert u is not None
            u.user_type = UserRole.INACTIVE.value

        # 1. Initial GET edges & nodes (rev 0) -> 200 with strong ETag & Cache-Control
        e0 = client.get("/api/admin/network/edges", headers=hdr_admin)
        n0 = client.get("/api/admin/network/nodes", headers=hdr_admin)
        assert e0.status_code == 200
        assert n0.status_code == 200
        etag_e0 = e0.headers["ETag"]
        etag_n0 = n0.headers["ETag"]
        assert etag_e0 == build_admin_network_etag("edges", 0)
        assert etag_n0 == build_admin_network_etag("nodes", 0)
        assert e0.headers["Cache-Control"] == ADMIN_NETWORK_CACHE_CONTROL
        assert n0.headers["Cache-Control"] == ADMIN_NETWORK_CACHE_CONTROL

        # 2. Unchanged repeat with strong ETag, weak W/ ETag, list, and * -> 304 Not Modified
        for inm in (etag_e0, f"W/{etag_e0}", f'"other-tag", {etag_e0}', "*"):
            r304 = client.get(
                "/api/admin/network/edges",
                headers={**hdr_admin, "If-None-Match": inm},
            )
            assert r304.status_code == 304, (inm, r304.status_code, r304.text)
            assert r304.content == b""
            assert r304.headers["ETag"] == etag_e0
            assert r304.headers["Cache-Control"] == ADMIN_NETWORK_CACHE_CONTROL

        r304_n = client.get(
            "/api/admin/network/nodes",
            headers={**hdr_admin, "If-None-Match": etag_n0},
        )
        assert r304_n.status_code == 304
        assert r304_n.headers["ETag"] == etag_n0

        # 3. Auth-first BEFORE 304/cache check: guest/regular/inactive with matching ETag -> 401/403
        for ep, tag in (
            ("/api/admin/network/edges", etag_e0),
            ("/api/admin/network/nodes", etag_n0),
        ):
            for inm_hdr in (tag, "*"):
                g = client.get(ep, headers={"If-None-Match": inm_hdr})
                assert g.status_code == 401
                assert g.json()["code"] == ErrorCode.UNAUTHORIZED.value

                reg = client.get(ep, headers={**hdr_reg, "If-None-Match": inm_hdr})
                assert reg.status_code == 403
                assert reg.json()["code"] == ErrorCode.FORBIDDEN.value

                inact = client.get(ep, headers={**hdr_inact, "If-None-Match": inm_hdr})
                assert inact.status_code == 403
                assert inact.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value

        # 4. Real T-014 ingestion bumps graph_revision 0 -> 1 -> stale ETag returns 200 fresh data!
        gpx = _build_gpx([(32.7200, 35.1200, 100.0), (32.7220, 35.1220, 120.0)], name="EtagTrack")
        parsed = parse_gpx(gpx)
        key = f"uploads/{uuid4().hex}/etag.gpx"
        storage.put_durable(key, gpx)
        with db_session_factory() as db, db.begin():
            up = Upload(
                id=uuid4(),
                user_id=uid_reg,
                filename="etag.gpx",
                original_ref=key,
                file_sha256=compute_file_sha256(gpx),
                normalized_fingerprint=parsed.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=1,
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

        e1 = client.get(
            "/api/admin/network/edges",
            headers={**hdr_admin, "If-None-Match": etag_e0},
        )
        n1 = client.get(
            "/api/admin/network/nodes",
            headers={**hdr_admin, "If-None-Match": etag_n0},
        )
        assert e1.status_code == 200
        assert n1.status_code == 200
        etag_e1 = e1.headers["ETag"]
        etag_n1 = n1.headers["ETag"]
        assert etag_e1 != etag_e0 and etag_e1 == build_admin_network_etag("edges", 1)
        assert etag_n1 != etag_n0 and etag_n1 == build_admin_network_etag("nodes", 1)
        assert e1.json()["graph_revision"] == 1
        assert len(e1.json()["features"]) == 1
        assert len(n1.json()["features"]) == 2
        edge_id = int(e1.json()["features"][0]["id"])

        # 5. Real T-017 rating bumps graph_revision 1 -> 2 -> stale ETag returns 200 fresh rating!
        r_rate = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_reg,
        )
        assert r_rate.status_code == 200
        assert r_rate.json()["graph_revision"] == 2

        e2 = client.get(
            "/api/admin/network/edges",
            headers={**hdr_admin, "If-None-Match": etag_e1},
        )
        assert e2.status_code == 200
        etag_e2 = e2.headers["ETag"]
        assert etag_e2 == build_admin_network_etag("edges", 2)
        assert e2.json()["graph_revision"] == 2
        assert e2.json()["features"][0]["properties"]["avg_difficulty"] == 3.0
        assert e2.json()["features"][0]["properties"]["display_level"] == 3
        assert e2.json()["features"][0]["properties"]["report_count"] == 1

        # Repeating with etag_e2 returns 304 again
        e2_304 = client.get(
            "/api/admin/network/edges",
            headers={**hdr_admin, "If-None-Match": etag_e2},
        )
        assert e2_304.status_code == 304


# ---------------------------------------------------------------------------
# AC-42: Users Directory exact columns, zero password_hash/created_at/lang
# ---------------------------------------------------------------------------


def test_ac42_users_directory_exact_columns_ordered_and_zero_sensitive_fields(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t018_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        id_admin, hdr_admin = _register_and_login(
            client,
            db_session_factory,
            username="DirAdmin",
            email="dir.admin@example.com",
            first_name="Dana",
            last_name="Admin",
            role=UserRole.SYSTEM.value,
        )
        id_reg, _ = _register_and_login(
            client,
            db_session_factory,
            username="DirRider",
            email="dir.rider@example.com",
            first_name="Noam",
            last_name="Rider",
            role=UserRole.REGULAR.value,
        )
        id_inact, _ = _register_and_login(
            client,
            db_session_factory,
            username="DirInactive",
            email="dir.inactive@example.com",
            first_name="Eli",
            last_name="Paused",
            role=UserRole.REGULAR.value,
        )
        with db_session_factory() as db, db.begin():
            u = db.get(User, id_inact)
            assert u is not None
            u.user_type = UserRole.INACTIVE.value

        resp = client.get("/api/admin/users", headers=hdr_admin)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert set(body.keys()) == {"users"}
        users = body["users"]
        assert [int(u["id"]) for u in users] == sorted([id_admin, id_reg, id_inact])

        expected_keys = {"id", "username", "first_name", "last_name", "email", "user_type"}
        for row in users:
            assert set(row.keys()) == expected_keys
            assert "password_hash" not in row
            assert "created_at" not in row
            assert "preferred_language" not in row

        assert users[0]["username"] == "DirAdmin" and users[0]["user_type"] == "system"
        assert users[1]["username"] == "DirRider" and users[1]["user_type"] == "regular"
        assert users[2]["username"] == "DirInactive" and users[2]["user_type"] == "inactive"


# ---------------------------------------------------------------------------
# AC-46: Raw scalar JSONB persistence -> eligibility & ingestion loaders,
#        existing grace_until / route_usage / ingestion_config_snapshot intact
# ---------------------------------------------------------------------------


def test_ac46_config_raw_scalar_jsonb_reflected_in_loaders_and_existing_state_untouched(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t018_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        admin_id, hdr_admin = _register_and_login(
            client,
            db_session_factory,
            username="ConfigAdminAlpha",
            email="cfgadmin46@example.com",
            role=UserRole.SYSTEM.value,
        )
        reg_id, hdr_reg = _register_and_login(
            client,
            db_session_factory,
            username="ConfigRiderAlpha",
            email="cfgrider46@example.com",
            role=UserRole.REGULAR.value,
        )

        # Seed existing session grace_until, settled route_usage, and upload snapshot
        original_grace = datetime.now(UTC) + timedelta(hours=18)
        original_snapshot = {
            "point_simplification_distance_m": 20.0,
            "node_snap_radius_m": 20.0,
        }
        with db_session_factory() as db, db.begin():
            sess = db.execute(
                select(UserSession).where(UserSession.user_id == reg_id)
            ).scalar_one()
            sess.grace_until = original_grace
            sess_token_hash = sess.token_hash

            ru = RouteUsage(
                user_id=reg_id,
                request_id=uuid4(),
                coord_fingerprint="a" * 64,
                state=ReservationState.CONSUMED.value,
                attempt_id=uuid4(),
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                settled_at=datetime.now(UTC),
            )
            db.add(ru)
            db.flush()
            ru_id = ru.id

            up = Upload(
                id=uuid4(),
                user_id=reg_id,
                filename="snap.gpx",
                original_ref=f"uploads/{uuid4().hex}/snap.gpx",
                file_sha256="b" * 64,
                normalized_fingerprint="c" * 64,
                status=UploadStatus.RETRY.value,
                overall_difficulty=1,
                ingestion_config_snapshot=dict(original_snapshot),
            )
            db.add(up)
            up_id = up.id

        # PUT /api/admin/config with updated values
        new_cfg = {
            "min_required_tracks": 4,
            "point_simplification_distance_m": 12.5,
            "node_snap_radius_m": 30.0,
            "free_route_creations": 5,
            "rejected_track_grace_period_hours": 6.0,
        }
        r_put = client.put("/api/admin/config", json=new_cfg, headers=hdr_admin)
        assert r_put.status_code == 200, r_put.text
        put_body = r_put.json()
        for k, v in new_cfg.items():
            assert put_body[k] == v
        assert put_body["updated_by"] == admin_id
        assert put_body["updated_at"] is not None

        # GET /api/admin/config reflects persisted values
        r_get = client.get("/api/admin/config", headers=hdr_admin)
        assert r_get.status_code == 200
        for k, v in new_cfg.items():
            assert r_get.json()[k] == v

        # Verify raw JSONB scalar numbers in PostgreSQL (`jsonb_typeof(value) = 'number'`)
        with db_session_factory() as db:
            type_rows = db.execute(
                text(
                    "SELECT key, jsonb_typeof(value) FROM app_config "
                    "WHERE key = ANY(:keys)"
                ),
                {"keys": list(CANONICAL_APP_CONFIG_KEYS)},
            ).all()
            types: dict[str, str] = {str(r[0]): str(r[1]) for r in type_rows}
            assert set(types.keys()) == set(CANONICAL_APP_CONFIG_KEYS)
            assert all(t == "number" for t in types.values()), types

            # Immediately reflected in T-015 eligibility loader
            ent_cfg = load_entitlement_config(db)
            assert ent_cfg.min_required_tracks == 4
            assert ent_cfg.free_route_creations == 5
            assert math.isclose(ent_cfg.rejected_track_grace_period_hours, 6.0, abs_tol=1e-9)

            # Immediately reflected in T-014 ingestion loader
            snap_cfg = load_snapping_config_from_db(db)
            assert math.isclose(snap_cfg.point_simplification_distance_m, 12.5, abs_tol=1e-9)
            assert math.isclose(snap_cfg.node_snap_radius_m, 30.0, abs_tol=1e-9)

            # Existing grace_until, route_usage, and ingestion_config_snapshot UNTOUCHED
            sess_after = db.get(UserSession, sess_token_hash)
            assert sess_after is not None and sess_after.grace_until == original_grace
            ru_after = db.get(RouteUsage, ru_id)
            assert ru_after is not None and ru_after.state == ReservationState.CONSUMED.value
            up_after = db.get(Upload, up_id)
            assert up_after is not None and up_after.ingestion_config_snapshot == original_snapshot

        # Live GET /api/me/entitlement immediately reflects new thresholds (free=5, 1 settled -> 4)
        ent_resp = client.get("/api/me/entitlement", headers=hdr_reg)
        assert ent_resp.status_code == 200
        ent = ent_resp.json()
        assert ent["min_required_tracks"] == 4
        assert ent["free_allowance_limit"] == 5
        assert ent["free_allowance_remaining"] == 4


# ---------------------------------------------------------------------------
# AC-47: Invalid config rejection, atomic DB rollback on error, zero secrets
# ---------------------------------------------------------------------------


def test_ac47_config_validation_atomic_db_rollback_and_zero_secrets(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_t018_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        _, hdr_admin = _register_and_login(
            client,
            db_session_factory,
            username="ConfigAdminBeta",
            email="cfgadmin47@example.com",
            role=UserRole.SYSTEM.value,
        )

        # Insert a non-canonical secret row into app_config to verify GET never leaks it
        with db_session_factory() as db, db.begin():
            db.add(AppConfig(key="ORS_API_KEY", value="super-secret-token-xyz"))

        baseline = client.get("/api/admin/config", headers=hdr_admin)
        assert baseline.status_code == 200
        baseline_json = baseline.json()
        assert set(baseline_json.keys()) == {
            "min_required_tracks",
            "point_simplification_distance_m",
            "node_snap_radius_m",
            "free_route_creations",
            "rejected_track_grace_period_hours",
            "updated_at",
            "updated_by",
        }
        assert "super-secret-token-xyz" not in baseline.text
        assert "ORS_API_KEY" not in baseline.text
        assert "database_url" not in baseline.text.lower()

        # 1. Invalid payloads -> 422, DB completely unchanged
        invalid_payloads: list[dict[str, Any]] = [
            _valid_config_payload(min_required_tracks=0),
            _valid_config_payload(min_required_tracks=-1),
            _valid_config_payload(min_required_tracks=True),
            _valid_config_payload(min_required_tracks="abc"),
            _valid_config_payload(free_route_creations=-1),
            _valid_config_payload(free_route_creations=False),
            _valid_config_payload(rejected_track_grace_period_hours=-1.0),
            _valid_config_payload(rejected_track_grace_period_hours=True),
            _valid_config_payload(point_simplification_distance_m=0.0),
            _valid_config_payload(point_simplification_distance_m=-5.0),
            _valid_config_payload(point_simplification_distance_m="bad"),
            _valid_config_payload(node_snap_radius_m=0.0),
            _valid_config_payload(node_snap_radius_m=-1.0),
            _valid_config_payload(node_snap_radius_m=False),
            _valid_config_payload(unexpected_extra_key=123),
            {"min_required_tracks": 2},  # missing required keys
        ]
        for bad in invalid_payloads:
            r_bad = client.put("/api/admin/config", json=bad, headers=hdr_admin)
            assert r_bad.status_code == 422, (bad, r_bad.status_code, r_bad.text)

        # Raw JSON payloads with NaN / Infinity -> rejected 422
        for raw_bad in (
            '{"min_required_tracks":2,"point_simplification_distance_m":NaN,'
            '"node_snap_radius_m":20.0,"free_route_creations":0,'
            '"rejected_track_grace_period_hours":24.0}',
            '{"min_required_tracks":2,"point_simplification_distance_m":20.0,'
            '"node_snap_radius_m":Infinity,"free_route_creations":0,'
            '"rejected_track_grace_period_hours":24.0}',
        ):
            r_nan = client.put(
                "/api/admin/config",
                content=raw_bad,
                headers={**hdr_admin, "Content-Type": "application/json"},
            )
            assert r_nan.status_code == 422, (raw_bad, r_nan.status_code, r_nan.text)

        # Confirm DB values still match baseline defaults
        after_invalid = client.get("/api/admin/config", headers=hdr_admin).json()
        assert after_invalid["min_required_tracks"] == DEFAULT_APP_CONFIG[
            CONFIG_KEY_MIN_REQUIRED_TRACKS
        ]
        assert after_invalid["node_snap_radius_m"] == DEFAULT_APP_CONFIG[
            CONFIG_KEY_NODE_SNAP_RADIUS_M
        ]

        # 2. Atomic DB rollback on mid-transaction failure: install a temporary PG trigger
        #    that fails on the 4th sorted key (POINT_SIMPLIFICATION_DISTANCE_M) so earlier
        #    keys (FREE_ROUTE_CREATIONS, MIN_REQUIRED_TRACKS, NODE_SNAP_RADIUS_M) MUST roll back!
        with db_session_factory() as db, db.begin():
            db.execute(
                text(
                    """
                    CREATE OR REPLACE FUNCTION fail_on_point_simp_update()
                    RETURNS trigger AS $$
                    BEGIN
                        IF NEW.key = 'POINT_SIMPLIFICATION_DISTANCE_M' THEN
                            RAISE EXCEPTION 'injected mid-transaction failure';
                        END IF;
                        RETURN NEW;
                    END;
                    $$ LANGUAGE plpgsql;
                    """
                )
            )
            db.execute(
                text(
                    """
                    CREATE TRIGGER trg_fail_point_simp
                    BEFORE INSERT OR UPDATE ON app_config
                    FOR EACH ROW
                    EXECUTE FUNCTION fail_on_point_simp_update();
                    """
                )
            )

        try:
            with TestClient(app, base_url="http://testserver", raise_server_exceptions=False) as c2:
                r_err = c2.put(
                    "/api/admin/config",
                    json=_valid_config_payload(
                        free_route_creations=9,
                        min_required_tracks=7,
                        node_snap_radius_m=45.0,
                        point_simplification_distance_m=33.0,
                        rejected_track_grace_period_hours=48.0,
                    ),
                    headers=hdr_admin,
                )
                assert r_err.status_code == 500
        finally:
            with db_session_factory() as db, db.begin():
                db.execute(text("DROP TRIGGER IF EXISTS trg_fail_point_simp ON app_config"))
                db.execute(text("DROP FUNCTION IF EXISTS fail_on_point_simp_update()"))

        # ALL 5 keys must still hold their exact pre-failure defaults (zero partial writes!)
        after_err = client.get("/api/admin/config", headers=hdr_admin).json()
        assert after_err["min_required_tracks"] == DEFAULT_APP_CONFIG[
            CONFIG_KEY_MIN_REQUIRED_TRACKS
        ]
        assert after_err["free_route_creations"] == DEFAULT_APP_CONFIG[
            CONFIG_KEY_FREE_ROUTE_CREATIONS
        ]
        assert after_err["node_snap_radius_m"] == DEFAULT_APP_CONFIG[CONFIG_KEY_NODE_SNAP_RADIUS_M]
        assert after_err["point_simplification_distance_m"] == DEFAULT_APP_CONFIG[
            CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M
        ]
        assert after_err["rejected_track_grace_period_hours"] == DEFAULT_APP_CONFIG[
            CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS
        ]


# ---------------------------------------------------------------------------
# AC-77: Metric config updates leave existing graph & RETRY snapshot untouched
# ---------------------------------------------------------------------------


def test_ac77_metric_updates_leave_existing_graph_and_retry_snapshot_untouched(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    app = _build_t018_app(postgres_db_url)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    with TestClient(app, base_url="http://testserver") as client:
        admin_id, hdr_admin = _register_and_login(
            client,
            db_session_factory,
            username="AdminMetricUser",
            email="admin77@example.com",
            role=UserRole.SYSTEM.value,
        )

        # 1. Seed existing committed graph (2 nodes, 1 edge, revision=1)
        gpx_existing = _build_gpx(
            [(32.6000, 35.0000, 100.0), (32.6020, 35.0000, 110.0)], name="Existing77"
        )
        p_ex = parse_gpx(gpx_existing)
        k_ex = f"uploads/{uuid4().hex}/existing77.gpx"
        storage.put_durable(k_ex, gpx_existing)
        with db_session_factory() as db, db.begin():
            up_ex = Upload(
                id=uuid4(),
                user_id=admin_id,
                filename="existing77.gpx",
                original_ref=k_ex,
                file_sha256=compute_file_sha256(gpx_existing),
                normalized_fingerprint=p_ex.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=1,
                accepted_at=datetime.now(UTC),
            )
            db.add(up_ex)
            up_ex_id = up_ex.id

        assert (
            handle_ingest_upload(
                db_session_factory, up_ex_id, storage=storage, core_settings=core_settings
            ).status
            == UploadStatus.ACTIVE.value
        )

        # 2. Seed a RETRY upload with snapshotted 20.0m / 20.0m config (15m offset from existing
        #    node so 20m snaps to it, whereas 5m would create a brand new node)
        retry_pts = [(32.600135, 35.0000, 101.0), (32.6030, 35.0000, 130.0)]  # ~15m north of start
        gpx_retry = _build_gpx(retry_pts, name="Retry77")
        p_ret = parse_gpx(gpx_retry)
        k_ret = f"uploads/{uuid4().hex}/retry77.gpx"
        storage.put_durable(k_ret, gpx_retry)
        retry_snapshot = {
            "point_simplification_distance_m": 20.0,
            "node_snap_radius_m": 20.0,
        }
        with db_session_factory() as db, db.begin():
            up_ret = Upload(
                id=uuid4(),
                user_id=admin_id,
                filename="retry77.gpx",
                original_ref=k_ret,
                file_sha256=compute_file_sha256(gpx_retry),
                normalized_fingerprint=p_ret.normalized_fingerprint,
                status=UploadStatus.RETRY.value,
                overall_difficulty=2,
                accepted_at=datetime.now(UTC),
                ingestion_config_snapshot=dict(retry_snapshot),
            )
            db.add(up_ret)
            up_ret_id = up_ret.id

            nodes_before = int(db.execute(select(func.count()).select_from(Node)).scalar_one())
            edges_before = int(db.execute(select(func.count()).select_from(Edge)).scalar_one())
            rev_before = int(
                db.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one()
            )

        # 3. Admin updates simplification & snap radius independently to 5.0m / 5.0m
        r_upd = client.put(
            "/api/admin/config",
            json=_valid_config_payload(
                point_simplification_distance_m=5.0,
                node_snap_radius_m=5.0,
            ),
            headers=hdr_admin,
        )
        assert r_upd.status_code == 200, r_upd.text

        # Existing graph & RETRY snapshot are completely untouched
        with db_session_factory() as db:
            assert int(db.execute(select(func.count()).select_from(Node)).scalar_one()) == (
                nodes_before
            )
            assert int(db.execute(select(func.count()).select_from(Edge)).scalar_one()) == (
                edges_before
            )
            rev_now = int(
                db.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one()
            )
            assert rev_now == rev_before
            up_ret_row = db.get(Upload, up_ret_id)
            assert up_ret_row is not None
            assert up_ret_row.ingestion_config_snapshot == retry_snapshot

        # 4. Re-ingesting the RETRY upload still uses its snapshotted 20m radius (snaps start node
        #    -> only +1 new node instead of +2) while its snapshot stays 20/20
        res_ret = handle_ingest_upload(
            db_session_factory, up_ret_id, storage=storage, core_settings=core_settings
        )
        assert res_ret.status == UploadStatus.ACTIVE.value
        with db_session_factory() as db:
            nodes_after_retry = int(
                db.execute(select(func.count()).select_from(Node)).scalar_one()
            )
            assert nodes_after_retry == nodes_before + 1
            up_ret_done = db.get(Upload, up_ret_id)
            assert up_ret_done is not None
            assert up_ret_done.ingestion_config_snapshot == retry_snapshot

        # 5. A NEW upload ingested afterward uses the updated 5.0m/5.0m config (does NOT snap 15m)
        gpx_fresh = _build_gpx(
            [(32.600135, 35.0000, 102.0), (32.6040, 35.0000, 140.0)], name="Fresh77"
        )
        p_fr = parse_gpx(gpx_fresh)
        k_fr = f"uploads/{uuid4().hex}/fresh77.gpx"
        storage.put_durable(k_fr, gpx_fresh)
        with db_session_factory() as db, db.begin():
            up_fr = Upload(
                id=uuid4(),
                user_id=admin_id,
                filename="fresh77.gpx",
                original_ref=k_fr,
                file_sha256=compute_file_sha256(gpx_fresh),
                normalized_fingerprint=p_fr.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=1,
                accepted_at=datetime.now(UTC),
            )
            db.add(up_fr)
            up_fr_id = up_fr.id

        res_fr = handle_ingest_upload(
            db_session_factory, up_fr_id, storage=storage, core_settings=core_settings
        )
        assert res_fr.status == UploadStatus.ACTIVE.value
        with db_session_factory() as db:
            up_fr_done = db.get(Upload, up_fr_id)
            assert up_fr_done is not None
            assert up_fr_done.ingestion_config_snapshot == {
                "point_simplification_distance_m": 5.0,
                "node_snap_radius_m": 5.0,
            }


# ---------------------------------------------------------------------------
# AC-86: Single REPEATABLE READ READ ONLY snapshot consistency under mutations
# ---------------------------------------------------------------------------


class _BarrierSessionProxy:
    """Session proxy that pauses ONCE right after reading ``graph_metadata.revision``."""

    def __init__(
        self,
        inner: Session,
        *,
        on_rev_read: threading.Event,
        resume_after_mutation: threading.Event,
    ) -> None:
        self._inner = inner
        self._on_rev_read = on_rev_read
        self._resume = resume_after_mutation
        self._paused = False

    def __enter__(self) -> _BarrierSessionProxy:
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return self._inner.__exit__(exc_type, exc, tb)

    def begin(self) -> Any:
        return self._inner.begin()

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = self._inner.execute(statement, *args, **kwargs)
        sql_str = str(statement)
        if not self._paused and "graph_metadata" in sql_str:
            self._paused = True
            self._on_rev_read.set()
            assert self._resume.wait(timeout=15.0), "Timed out waiting for concurrent mutation"
        return result


def test_ac86_single_repeatable_read_snapshot_consistency_deterministic_and_concurrent(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    app = _build_t018_app(postgres_db_url)
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    # Seed initial graph at revision=1 (1 edge, initial_difficulty=1, report_count=0)
    with db_session_factory() as db, db.begin():
        n1 = _insert_node(db, 32.6000, 35.0000, 100.0)
        n2 = _insert_node(db, 32.6020, 35.0000, 110.0)
        edge1_id = _insert_edge(db, n1, n2, initial_difficulty=1)
        db.execute(text("UPDATE graph_metadata SET revision = 1 WHERE id = 1"))

    with TestClient(app, base_url="http://testserver") as main_client:
        admin_id, hdr_admin = _register_and_login(
            main_client,
            db_session_factory,
            username="SnapAdminUser",
            email="snapadmin86@example.com",
            role=UserRole.SYSTEM.value,
        )
        _, hdr_rater = _register_and_login(
            main_client,
            db_session_factory,
            username="SnapRaterUser",
            email="snaprater86@example.com",
            role=UserRole.REGULAR.value,
        )

        # Prepare a real T-014 upload to ingest during the paused snapshot read
        gpx_new = _build_gpx(
            [(32.6100, 35.0100, 200.0), (32.6120, 35.0100, 220.0)], name="SnapTrack86"
        )
        p_new = parse_gpx(gpx_new)
        k_new = f"uploads/{uuid4().hex}/snap86.gpx"
        storage.put_durable(k_new, gpx_new)
        with db_session_factory() as db, db.begin():
            up_new = Upload(
                id=uuid4(),
                user_id=admin_id,
                filename="snap86.gpx",
                original_ref=k_new,
                file_sha256=compute_file_sha256(gpx_new),
                normalized_fingerprint=p_new.normalized_fingerprint,
                status=UploadStatus.PENDING.value,
                overall_difficulty=2,
                accepted_at=datetime.now(UTC),
            )
            db.add(up_new)
            up_new_id = up_new.id

        # ------------------------------------------------------------------
        # Part 1: Deterministic mid-transaction REPEATABLE READ proof
        # ------------------------------------------------------------------
        rev_read_event = threading.Event()
        mutation_done_event = threading.Event()
        local_cache = AdminNetworkCache()

        def _paused_factory() -> Any:
            return _BarrierSessionProxy(
                db_session_factory(),
                on_rev_read=rev_read_event,
                resume_after_mutation=mutation_done_event,
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            snap_fut = pool.submit(
                fetch_admin_network_edges,
                _paused_factory,
                cache=local_cache,
            )
            # Wait until snapshot tx has begun REPEATABLE READ READ ONLY and read rev=1
            assert rev_read_event.wait(timeout=10.0)

            # While snapshot tx is STILL open (before reading `edges`), commit BOTH:
            # (a) T-017 rating on edge1 (difficulty=3 -> rev=2)
            # (b) T-014 ingestion adding edge2 (rev=3)
            r_rate = main_client.put(
                f"/api/network/edges/{edge1_id}/rating",
                json={"difficulty": 3},
                headers=hdr_rater,
            )
            assert r_rate.status_code == 200
            assert r_rate.json()["graph_revision"] == 2

            ing_out = handle_ingest_upload(
                db_session_factory, up_new_id, storage=storage, core_settings=core_settings
            )
            assert ing_out.status == UploadStatus.ACTIVE.value

            # Resume the paused snapshot read!
            mutation_done_event.set()
            snap_res = snap_fut.result(timeout=15.0)

        # Because both revision & edges came from ONE REPEATABLE READ snapshot:
        # ETag is rev=1 AND features strictly reflect rev=1 (1 edge, report_count=0, avg=1.0)!
        assert snap_res.not_modified is False
        assert snap_res.graph_revision == 1
        assert snap_res.etag == build_admin_network_etag("edges", 1)
        assert snap_res.body is not None
        snap_payload = json.loads(snap_res.body.decode("utf-8"))
        assert snap_payload["graph_revision"] == 1
        assert len(snap_payload["features"]) == 1
        assert snap_payload["features"][0]["id"] == edge1_id
        assert snap_payload["features"][0]["properties"]["report_count"] == 0
        assert snap_payload["features"][0]["properties"]["avg_difficulty"] == 1.0

        # Next fresh HTTP read sees committed rev=3 with BOTH edge2 and edge1's rating=3!
        r_latest = main_client.get("/api/admin/network/edges", headers=hdr_admin)
        assert r_latest.status_code == 200
        assert r_latest.headers["ETag"] == build_admin_network_etag("edges", 3)
        latest_body = r_latest.json()
        assert latest_body["graph_revision"] == 3
        assert len(latest_body["features"]) == 2
        f_by_id = {int(f["id"]): f for f in latest_body["features"]}
        assert f_by_id[edge1_id]["properties"]["report_count"] == 1
        assert f_by_id[edge1_id]["properties"]["avg_difficulty"] == 3.0

        # ------------------------------------------------------------------
        # Part 2: Concurrent HTTP reads during rapid rating mutations
        # ------------------------------------------------------------------
        # Register 4 more raters who will sequentially bump rev 3 -> 4 -> 5 -> 6 -> 7,
        # changing edge1 report_count 1 -> 2 -> 3 -> 4 -> 5. At EVERY committed revision r,
        # report_count MUST strictly equal (r - 2)!
        extra_hdrs = [
            _register_and_login(
                main_client,
                db_session_factory,
                username=f"SnapExtraRater{chr(65 + i)}",
                email=f"snapextra{i}@example.com",
            )[1]
            for i in range(4)
        ]

        barrier = threading.Barrier(3)

        def _mutator() -> None:
            c = TestClient(app, base_url="http://testserver")
            barrier.wait(timeout=10.0)
            for h in extra_hdrs:
                resp = c.put(
                    f"/api/network/edges/{edge1_id}/rating",
                    json={"difficulty": 3},
                    headers=h,
                )
                assert resp.status_code == 200, resp.text

        def _reader() -> list[tuple[int, int]]:
            c = TestClient(app, base_url="http://testserver")
            barrier.wait(timeout=10.0)
            observations: list[tuple[int, int]] = []
            for _ in range(12):
                r = c.get("/api/admin/network/edges", headers=hdr_admin)
                assert r.status_code == 200, r.text
                body = r.json()
                rev = int(body["graph_revision"])
                assert r.headers["ETag"] == build_admin_network_etag("edges", rev)
                e1_feat = next(f for f in body["features"] if int(f["id"]) == edge1_id)
                rep_count = int(e1_feat["properties"]["report_count"])
                # Invariant: rev 3 has report_count=1, rev 4 -> 2, ..., rev 7 -> 5
                assert rep_count == rev - 2, (
                    f"Snapshot skew detected: ETag/rev={rev} paired with report_count={rep_count}"
                )
                observations.append((rev, rep_count))
            return observations

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_mut = pool.submit(_mutator)
            f_rd1 = pool.submit(_reader)
            f_rd2 = pool.submit(_reader)
            f_mut.result(timeout=20.0)
            obs1 = f_rd1.result(timeout=20.0)
            obs2 = f_rd2.result(timeout=20.0)

        assert len(obs1) == 12 and len(obs2) == 12
        # Final check at rev=7
        r_end = main_client.get("/api/admin/network/edges", headers=hdr_admin)
        assert r_end.status_code == 200
        assert r_end.json()["graph_revision"] == 7
        assert r_end.headers["ETag"] == build_admin_network_etag("edges", 7)
        e1_end = next(f for f in r_end.json()["features"] if int(f["id"]) == edge1_id)
        assert e1_end["properties"]["report_count"] == 5
