"""Cross-API privacy, RBAC, and authorization integration suite (T-026).

Exercises the single fully wired ``create_app()`` FastAPI application against live
PostGIS + pgRouting (via Testcontainers) covering:

1. ``AC-93``: Deep recursive JSON key & value PII scan across shared network, rating,
   routing, and admin network endpoints; caller-scoped ``user_rating``; and
   ``system``-only ``include_diagnostics=True`` gating.
2. ``AC-13`` & ``AC-103``: Complete guest ``401`` matrix across all protected endpoints;
   ``regular`` + ``Trail Master`` (``25 ACTIVE`` uploads) ``403`` enforcement across all
   6 ``/api/admin/*`` routes including auth-first before ``If-None-Match`` ``304``/cache
   (``AC-41``); cross-user upload draft isolation; and strictly unweighted rating +
   level-independent routing.
3. ``AC-42``: ``GET /api/admin/users`` exact allowed key redaction and zero password/token
   exposure across auth and admin endpoints.
4. ``AC-47``: Runtime configuration, public config, health, and ``422`` validation error
   secret non-exposure (``ORS_API_KEY``, ``GRAPHHOPPER_API_KEY``, ``SMTP_PASSWORD``,
   ``DATABASE_URL`` password, plus stray non-canonical ``app_config`` rows) and atomic
   no-op on invalid updates.
5. ``AC-70`` & ``AC-8``: Exact ``403`` (ineligible / expired grace) vs ``401`` (logged-out,
   revoked, expired, unknown session) status codes on ``POST /api/routes`` and deactivated
   ``inactive`` account blocking (generic ``401`` on login, ``403 ACCOUNT_INACTIVE`` on
   existing sessions).
6. ``AC-73``: ``GET /api/me/uploads`` strict caller isolation, ``DRAFT`` exclusion, and
   safe error surface sanitizing raw stack traces / internal file paths on
   ``TECHNICAL_FAILED`` and ``REJECTED`` rows.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.admin import reset_admin_network_cache
from app.auth import AuthSettings, get_auth_settings
from app.auth.dependencies import hash_session_token
from app.configuration.models import (
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.contracts.common import (
    ContributionLevelKey,
    ErrorCode,
    RejectionCode,
    UploadStatus,
    UserRole,
)
from app.core.config import Settings
from app.core.models import Upload, User, UserSession
from app.core.rate_limit import RateLimitSettings, get_rate_limit_settings
from app.integrations.geocoding import FakeGeocodingProvider, GeocodingSettings
from app.integrations.geocoding.config import get_geocoding_settings
from app.integrations.routing.models import (
    Coordinate,
    ExternalRouteResult,
    geodesic_distance_m,
)
from app.integrations.storage.errors import StorageError
from app.integrations.storage.local import LocalFileStorageAdapter
from app.main import create_app
from app.network import reset_network_limiters
from app.ratings import reset_ratings_limiters
from app.routing.router import get_routing_provider, reset_routing_limiters
from app.search import get_geocoding_provider, reset_search_limiters
from app.tracks.router import reset_tracks_limiters
from app.workers.ingestion_jobs import handle_ingest_upload
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}

FORBIDDEN_PII_KEYS: frozenset[str] = frozenset(
    {
        "user_id",
        "uploader_id",
        "author_id",
        "rater_id",
        "username",
        "email",
        "first_name",
        "last_name",
        "password_hash",
        "token_hash",
        "storage_key",
        "original_filename",
        "original_ref",
        "initiated_by",
    }
)

SAMPLE_GPX_BYTES: bytes = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<gpx version="1.1" creator="OnTrackPrivacySuite">\n'
    b"  <trk><name>Carmel Ridge</name>\n"
    b"    <trkseg>\n"
    b'      <trkpt lat="32.710000" lon="35.010000"><ele>150.0</ele></trkpt>\n'
    b'      <trkpt lat="32.712000" lon="35.012000"><ele>175.0</ele></trkpt>\n'
    b'      <trkpt lat="32.714000" lon="35.014000"><ele>200.0</ele></trkpt>\n'
    b"    </trkseg>\n"
    b"  </trk>\n"
    b"</gpx>\n"
)

SECOND_GPX_BYTES: bytes = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<gpx version="1.1" creator="OnTrackPrivacySuite">\n'
    b"  <trk><name>Galilee Spur</name>\n"
    b"    <trkseg>\n"
    b'      <trkpt lat="32.720000" lon="35.020000"><ele>210.0</ele></trkpt>\n'
    b'      <trkpt lat="32.722000" lon="35.022000"><ele>230.0</ele></trkpt>\n'
    b'      <trkpt lat="32.724000" lon="35.024000"><ele>250.0</ele></trkpt>\n'
    b"    </trkseg>\n"
    b"  </trk>\n"
    b"</gpx>\n"
)

ROUTE_PAYLOAD_BASE: dict[str, Any] = {
    "start_lat": 32.7095,
    "start_lng": 35.0095,
    "end_lat": 32.7145,
    "end_lng": 35.0145,
}


class _DeterministicFakeRoutingProvider:
    """Deterministic RoutingProvider for real PostGIS/pgRouting privacy tests."""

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
def privacy_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Run Alembic ``upgrade head`` on the shared session PostGIS/pgRouting container."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(privacy_db_engine: Engine) -> sessionmaker[Session]:
    """Truncate mutable tables and restore canonical ``app_config`` before each test."""
    with privacy_db_engine.begin() as conn:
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
        bind=privacy_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _build_app(postgres_db_url: str, upload_dir: Path) -> tuple[Any, Settings]:
    core_settings = Settings(
        app_env="test",
        database_url=postgres_db_url,
        cookie_secure=False,
        upload_storage_dir=str(upload_dir),
    )
    app = create_app(
        settings=core_settings,
        auth_settings=AuthSettings(),
        rate_limit_settings=RateLimitSettings(_env_file=None, rate_limit_enabled=False),
        csrf_allowed_origins=("http://testserver",),
        enable_csrf=True,
        enable_rate_limit=False,
    )
    app.dependency_overrides[get_routing_provider] = lambda: _DeterministicFakeRoutingProvider()
    app.dependency_overrides[get_geocoding_provider] = lambda: FakeGeocodingProvider()
    app.dependency_overrides[get_geocoding_settings] = lambda: GeocodingSettings(_env_file=None)
    return app, core_settings


def _register_and_login(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    *,
    first_name: str,
    last_name: str,
    email: str,
    username: str,
    password: str = "ValidPass1@",
    role: UserRole = UserRole.REGULAR,
) -> tuple[int, dict[str, str], str]:
    """Register a user, optionally set their role, log in, and return (user_id, headers, token)."""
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
    user_id = int(reg.json()["user_id"])

    if role != UserRole.REGULAR:
        with db_session_factory() as db, db.begin():
            user = db.execute(select(User).where(User.id == user_id)).scalar_one()
            user.user_type = role.value

    login = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert login.status_code == 200, login.text
    cookie_header = "; ".join(f"{k}={v}" for k, v in login.cookies.items())
    raw_token = next(iter(login.cookies.values()))
    client.cookies.clear()
    headers = {**SAME_ORIGIN_HEADERS, "Cookie": cookie_header}
    return user_id, headers, raw_token


def _seed_active_uploads_for_user(
    db_session_factory: sessionmaker[Session],
    user_id: int,
    count: int,
    *,
    prefix: str = "seed",
) -> list[UUID]:
    """Insert ``count`` distinct ACTIVE upload rows to advance a user's contribution level."""
    now = datetime.now(UTC)
    ids: list[UUID] = []
    with db_session_factory() as db, db.begin():
        for i in range(count):
            uid = uuid4()
            fp = hashlib.sha256(f"{prefix}:{user_id}:{i}:{uid}".encode()).hexdigest()
            db.add(
                Upload(
                    id=uid,
                    user_id=user_id,
                    filename=f"{prefix}_{i}.gpx",
                    original_ref=f"seeded/{uid}.gpx",
                    file_sha256=fp,
                    normalized_fingerprint=fp,
                    status=UploadStatus.ACTIVE.value,
                    overall_difficulty=2,
                    accepted_at=now - timedelta(minutes=count - i),
                    processed_at=now - timedelta(minutes=count - i),
                )
            )
            ids.append(uid)
    return ids


def _upload_and_ingest_track(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    *,
    headers: dict[str, str],
    filename: str,
    gpx_bytes: bytes,
    overall_difficulty: int,
    upload_dir: Path,
    core_settings: Settings,
) -> tuple[UUID, list[int]]:
    """Validate, confirm, and ingest a real GPX upload, returning (upload_id, edge_ids)."""
    r_val = client.post(
        "/api/uploads/validate",
        files={"file": (filename, gpx_bytes, "application/gpx+xml")},
        headers=headers,
    )
    assert r_val.status_code == 200, r_val.text
    upload_id = UUID(r_val.json()["upload_id"])

    r_conf = client.post(
        f"/api/uploads/{upload_id}/confirm",
        json={"overall_difficulty": overall_difficulty},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert r_conf.status_code == 202, r_conf.text

    storage = LocalFileStorageAdapter(upload_dir)
    ing_out = handle_ingest_upload(
        db_session_factory,
        upload_id,
        storage=storage,
        core_settings=core_settings,
    )
    assert ing_out.status == UploadStatus.ACTIVE.value

    r_edges = client.get(
        "/api/network/edges",
        params={"bbox": "35.00,32.70,35.03,32.73", "zoom": 14},
        headers=headers,
    )
    assert r_edges.status_code == 200, r_edges.text
    edge_ids = [int(e["edge_id"]) for e in r_edges.json()["edges"]]
    assert len(edge_ids) >= 1
    return upload_id, edge_ids


def _set_app_config_value(
    db_session_factory: sessionmaker[Session],
    key: str,
    value: Any,
) -> None:
    with db_session_factory() as db, db.begin():
        row = db.execute(select(AppConfig).where(AppConfig.key == key)).scalar_one_or_none()
        if row is None:
            db.add(AppConfig(key=key, value=value, updated_by=None))
        else:
            row.value = value


def _assert_no_forbidden_data(
    payload: Any,
    *,
    forbidden_keys: frozenset[str] = frozenset(),
    forbidden_substrings: tuple[str, ...] = (),
    context: str,
) -> None:
    """Recursively assert that no forbidden keys or case-insensitive substrings appear anywhere."""
    lowered_forbidden_keys = {k.lower() for k in forbidden_keys}
    lowered_substrings = tuple(s.lower() for s in forbidden_substrings if s)

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                key_lower = key_str.lower()
                assert key_lower not in lowered_forbidden_keys, (
                    f"[{context}] Forbidden key {key_str!r} leaked at {path}"
                )
                for needle in lowered_substrings:
                    assert needle not in key_lower, (
                        f"[{context}] Forbidden substring {needle!r} leaked in key {key_str!r} "
                        f"at {path}"
                    )
                _walk(v, f"{path}.{key_str}")
        elif isinstance(node, (list, tuple, set)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            val_lower = node.lower()
            for needle in lowered_substrings:
                assert needle not in val_lower, (
                    f"[{context}] Forbidden substring {needle!r} leaked in value {node!r} "
                    f"at {path}"
                )

    _walk(payload, "$")


# ---------------------------------------------------------------------------
# 1. AC-93: Shared Network & Route API Privacy (Deep Recursive PII Scan)
# ---------------------------------------------------------------------------


def test_ac93_shared_network_and_route_api_privacy_deep_pii_scan(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Deep-scan all shared network, rating, route, and admin graph APIs for zero PII leakage."""
    upload_dir = tmp_path / "uploads_ac93"
    app, core_settings = _build_app(postgres_db_url, upload_dir)

    # Allow viewers without uploads to execute POST /api/routes in this privacy test.
    _set_app_config_value(db_session_factory, CONFIG_KEY_FREE_ROUTE_CREATIONS, 10)

    with TestClient(app, base_url="http://testserver") as client:
        _alice_id, hdr_alice, tok_alice = _register_and_login(
            client,
            db_session_factory,
            first_name="Alice",
            last_name="Uploader",
            email="alice@example.com",
            username="AliceUploader",
        )
        _bob_id, hdr_bob, tok_bob = _register_and_login(
            client,
            db_session_factory,
            first_name="Bob",
            last_name="Rater",
            email="bob@example.com",
            username="BobRater",
        )
        _carol_id, hdr_carol, tok_carol = _register_and_login(
            client,
            db_session_factory,
            first_name="Carol",
            last_name="Viewer",
            email="carol@example.com",
            username="CarolViewer",
        )
        tm_id, hdr_tm, tok_tm = _register_and_login(
            client,
            db_session_factory,
            first_name="Yael",
            last_name="Master",
            email="yael.master@example.com",
            username="YaelMaster",
        )
        _seed_active_uploads_for_user(db_session_factory, tm_id, 25, prefix="tm_ac93")

        _dana_id, hdr_dana, tok_dana = _register_and_login(
            client,
            db_session_factory,
            first_name="Dana",
            last_name="Admin",
            email="dana@example.com",
            username="DanaAdmin",
            role=UserRole.SYSTEM,
        )

        # Alice uploads and ingests an ACTIVE track with a distinctive filename.
        _upload_id, edge_ids = _upload_and_ingest_track(
            client,
            db_session_factory,
            headers=hdr_alice,
            filename="alice_secret_carmel_track.gpx",
            gpx_bytes=SAMPLE_GPX_BYTES,
            overall_difficulty=2,
            upload_dir=upload_dir,
            core_settings=core_settings,
        )
        edge_id = edge_ids[0]

        # Bob rates the edge explicitly.
        r_bob_put = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 1},
            headers=hdr_bob,
        )
        assert r_bob_put.status_code == 200, r_bob_put.text

        seeded_pii_values = (
            "alice",
            "bob",
            "carol",
            "dana",
            "yael",
            "uploader",
            "rater",
            "viewer",
            "alice@example.com",
            "bob@example.com",
            "carol@example.com",
            "dana@example.com",
            "yael.master@example.com",
            "aliceuploader",
            "bobrater",
            "carolviewer",
            "danaadmin",
            "yaelmaster",
            "alice_secret_carmel_track",
            "$argon2",
            tok_alice,
            tok_bob,
            tok_carol,
            tok_tm,
            tok_dana,
        )

        # 1. GET /api/network/edges (regular viewer & admin)
        for label, hdrs in [("carol", hdr_carol), ("bob", hdr_bob), ("dana", hdr_dana)]:
            r_net = client.get(
                "/api/network/edges",
                params={"bbox": "35.00,32.70,35.02,32.72", "zoom": 14},
                headers=hdrs,
            )
            assert r_net.status_code == 200, r_net.text
            body = r_net.json()
            assert len(body["edges"]) >= 1
            _assert_no_forbidden_data(
                body,
                forbidden_keys=FORBIDDEN_PII_KEYS,
                forbidden_substrings=seeded_pii_values,
                context=f"GET /api/network/edges ({label})",
            )

        # 2. GET /api/network/edges/{id}/rating -> strictly caller-scoped user_rating
        r_carol_get0 = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_carol)
        assert r_carol_get0.status_code == 200, r_carol_get0.text
        assert r_carol_get0.json()["user_rating"] is None
        assert r_carol_get0.json()["report_count"] == 1
        _assert_no_forbidden_data(
            r_carol_get0.json(),
            forbidden_keys=FORBIDDEN_PII_KEYS,
            forbidden_substrings=seeded_pii_values,
            context="GET /api/network/edges/{id}/rating (carol before rating)",
        )

        r_bob_get = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_bob)
        assert r_bob_get.status_code == 200, r_bob_get.text
        assert r_bob_get.json()["user_rating"] == 1
        _assert_no_forbidden_data(
            r_bob_get.json(),
            forbidden_keys=FORBIDDEN_PII_KEYS,
            forbidden_substrings=seeded_pii_values,
            context="GET /api/network/edges/{id}/rating (bob)",
        )

        # Carol rates the edge -> Carol sees 3, Bob still sees 1, Alice still sees None
        r_carol_put = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_carol,
        )
        assert r_carol_put.status_code == 200, r_carol_put.text
        assert r_carol_put.json()["user_rating"] == 3
        assert r_carol_put.json()["avg_difficulty"] == 2.0
        _assert_no_forbidden_data(
            r_carol_put.json(),
            forbidden_keys=FORBIDDEN_PII_KEYS,
            forbidden_substrings=seeded_pii_values,
            context="PUT /api/network/edges/{id}/rating (carol)",
        )
        _assert_no_forbidden_data(
            r_bob_put.json(),
            forbidden_keys=FORBIDDEN_PII_KEYS,
            forbidden_substrings=seeded_pii_values,
            context="PUT /api/network/edges/{id}/rating (bob)",
        )

        r_carol_get1 = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_carol)
        r_bob_get1 = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_bob)
        r_alice_get1 = client.get(f"/api/network/edges/{edge_id}/rating", headers=hdr_alice)
        assert r_carol_get1.json()["user_rating"] == 3
        assert r_bob_get1.json()["user_rating"] == 1
        assert r_alice_get1.json()["user_rating"] is None

        # 3. POST /api/routes with include_diagnostics=True:
        #    - regular viewer (Carol) -> diagnostics is None
        #    - Trail Master regular (Yael) -> diagnostics is None
        #    - system admin (Dana) -> diagnostics is populated, still zero PII!
        for label, hdrs in [("carol_regular", hdr_carol), ("trail_master_regular", hdr_tm)]:
            r_route = client.post(
                "/api/routes",
                json={
                    "request_id": str(uuid4()),
                    **ROUTE_PAYLOAD_BASE,
                    "include_diagnostics": True,
                },
                headers=hdrs,
            )
            assert r_route.status_code == 200, r_route.text
            route_body = r_route.json()
            assert route_body["diagnostics"] is None
            assert any(seg["source"] == "network" for seg in route_body["segments"])
            _assert_no_forbidden_data(
                route_body,
                forbidden_keys=FORBIDDEN_PII_KEYS,
                forbidden_substrings=seeded_pii_values,
                context=f"POST /api/routes ({label})",
            )

        r_admin_route = client.post(
            "/api/routes",
            json={
                "request_id": str(uuid4()),
                **ROUTE_PAYLOAD_BASE,
                "include_diagnostics": True,
            },
            headers=hdr_dana,
        )
        assert r_admin_route.status_code == 200, r_admin_route.text
        admin_route_body = r_admin_route.json()
        assert admin_route_body["diagnostics"] is not None
        assert admin_route_body["diagnostics"]["branch"] is not None
        _assert_no_forbidden_data(
            admin_route_body,
            forbidden_keys=FORBIDDEN_PII_KEYS,
            forbidden_substrings=seeded_pii_values,
            context="POST /api/routes (dana_admin diagnostics)",
        )

        # 4. GET /api/admin/network/edges & GET /api/admin/network/nodes -> zero PII
        r_adm_edges = client.get("/api/admin/network/edges", headers=hdr_dana)
        assert r_adm_edges.status_code == 200, r_adm_edges.text
        assert len(r_adm_edges.json()["features"]) >= 1
        _assert_no_forbidden_data(
            r_adm_edges.json(),
            forbidden_keys=FORBIDDEN_PII_KEYS,
            forbidden_substrings=seeded_pii_values,
            context="GET /api/admin/network/edges",
        )

        r_adm_nodes = client.get("/api/admin/network/nodes", headers=hdr_dana)
        assert r_adm_nodes.status_code == 200, r_adm_nodes.text
        assert len(r_adm_nodes.json()["features"]) >= 2
        _assert_no_forbidden_data(
            r_adm_nodes.json(),
            forbidden_keys=FORBIDDEN_PII_KEYS,
            forbidden_substrings=seeded_pii_values,
            context="GET /api/admin/network/nodes",
        )


# ---------------------------------------------------------------------------
# 2. AC-13 & AC-103: Strict RBAC, Cross-User Ownership & Contribution Level Isolation
# ---------------------------------------------------------------------------


def test_ac13_guest_receives_401_on_every_protected_endpoint(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Unauthenticated guests must receive 401 UNAUTHORIZED on every protected route."""
    upload_dir = tmp_path / "uploads_guest"
    app, core_settings = _build_app(postgres_db_url, upload_dir)

    with TestClient(app, base_url="http://testserver") as client:
        # Seed an admin and one ingested edge so valid ETag & edge_id exist.
        _adm_id, hdr_admin, _tok = _register_and_login(
            client,
            db_session_factory,
            first_name="Admin",
            last_name="Seed",
            email="admin.seed@example.com",
            username="AdminSeed",
            role=UserRole.SYSTEM,
        )
        _upload_id, edge_ids = _upload_and_ingest_track(
            client,
            db_session_factory,
            headers=hdr_admin,
            filename="seed.gpx",
            gpx_bytes=SAMPLE_GPX_BYTES,
            overall_difficulty=2,
            upload_dir=upload_dir,
            core_settings=core_settings,
        )
        edge_id = edge_ids[0]
        etag_edges = client.get("/api/admin/network/edges", headers=hdr_admin).headers["ETag"]
        etag_nodes = client.get("/api/admin/network/nodes", headers=hdr_admin).headers["ETag"]
        sample_uuid = str(uuid4())

        guest_calls = [
            ("GET", "/api/auth/me", {}),
            ("POST", "/api/auth/logout", {"json": {}, "headers": SAME_ORIGIN_HEADERS}),
            (
                "PATCH",
                "/api/me/preferences",
                {"json": {"preferred_language": "en"}, "headers": SAME_ORIGIN_HEADERS},
            ),
            ("GET", "/api/me/entitlement", {}),
            ("GET", "/api/me/uploads", {}),
            (
                "POST",
                "/api/uploads/validate",
                {
                    "files": {"file": ("guest.gpx", SAMPLE_GPX_BYTES, "application/gpx+xml")},
                    "headers": SAME_ORIGIN_HEADERS,
                },
            ),
            (
                "POST",
                f"/api/uploads/{sample_uuid}/confirm",
                {
                    "json": {"overall_difficulty": 2},
                    "headers": {**SAME_ORIGIN_HEADERS, "Idempotency-Key": str(uuid4())},
                },
            ),
            (
                "DELETE",
                f"/api/uploads/{sample_uuid}",
                {"headers": SAME_ORIGIN_HEADERS},
            ),
            (
                "POST",
                "/api/routes",
                {
                    "json": {"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
                    "headers": SAME_ORIGIN_HEADERS,
                },
            ),
            ("GET", "/api/map/search", {"params": {"q": "Haifa", "lang": "en"}}),
            (
                "GET",
                "/api/network/edges",
                {"params": {"bbox": "35.00,32.70,35.02,32.72", "zoom": 14}},
            ),
            ("GET", f"/api/network/edges/{edge_id}/rating", {}),
            (
                "PUT",
                f"/api/network/edges/{edge_id}/rating",
                {"json": {"difficulty": 2}, "headers": SAME_ORIGIN_HEADERS},
            ),
            ("GET", "/api/admin/config", {}),
            (
                "PUT",
                "/api/admin/config",
                {
                    "json": {
                        "min_required_tracks": 2,
                        "point_simplification_distance_m": 15.0,
                        "node_snap_radius_m": 25.0,
                        "free_route_creations": 1,
                        "rejected_track_grace_period_hours": 12.0,
                    },
                    "headers": SAME_ORIGIN_HEADERS,
                },
            ),
            ("GET", "/api/admin/users", {}),
            ("GET", "/api/admin/network/edges", {}),
            ("GET", "/api/admin/network/edges", {"headers": {"If-None-Match": etag_edges}}),
            ("GET", "/api/admin/network/nodes", {}),
            ("GET", "/api/admin/network/nodes", {"headers": {"If-None-Match": etag_nodes}}),
            (
                "POST",
                "/api/admin/imports",
                {"json": {"source": "server"}, "headers": SAME_ORIGIN_HEADERS},
            ),
        ]

        for method, path, kwargs in guest_calls:
            resp = client.request(method, path, **kwargs)
            assert resp.status_code == 401, (
                f"Expected 401 for guest {method} {path}, got {resp.status_code}: {resp.text}"
            )
            assert resp.json()["code"] == ErrorCode.UNAUTHORIZED.value


def test_ac13_ac41_ac103_regular_and_trail_master_blocked_on_admin_and_cross_user_uploads(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Regular & Trail Master get 403 on all 6 admin routes (incl. ETag) & foreign drafts."""
    upload_dir = tmp_path / "uploads_rbac"
    app, core_settings = _build_app(postgres_db_url, upload_dir)

    with TestClient(app, base_url="http://testserver") as client:
        _adm_id, hdr_admin, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="Sys",
            last_name="Admin",
            email="sys.admin@example.com",
            username="SysAdmin",
            role=UserRole.SYSTEM,
        )
        _reg_id, hdr_regular, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="Regular",
            last_name="Explorer",
            email="reg.explorer@example.com",
            username="RegularExplorer",
        )
        tm_id, hdr_tm, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="Trail",
            last_name="Master",
            email="trail.master@example.com",
            username="TrailMasterUser",
        )
        _seed_active_uploads_for_user(db_session_factory, tm_id, 25, prefix="tm_rbac")

        # Confirm Trail Master identity is indeed 25 ACTIVE uploads with regular role.
        r_tm_me = client.get("/api/auth/me", headers=hdr_tm)
        assert r_tm_me.status_code == 200
        assert r_tm_me.json()["user_type"] == UserRole.REGULAR.value
        assert r_tm_me.json()["contribution_level"]["badge_key"] == (
            ContributionLevelKey.TRAIL_MASTER.value
        )
        assert r_tm_me.json()["contribution_level"]["active_count"] == 25

        # Seed a real graph edge and warm the admin network ETag caches.
        _upload_and_ingest_track(
            client,
            db_session_factory,
            headers=hdr_admin,
            filename="admin_seed.gpx",
            gpx_bytes=SAMPLE_GPX_BYTES,
            overall_difficulty=2,
            upload_dir=upload_dir,
            core_settings=core_settings,
        )
        r_adm_edges = client.get("/api/admin/network/edges", headers=hdr_admin)
        r_adm_nodes = client.get("/api/admin/network/nodes", headers=hdr_admin)
        assert r_adm_edges.status_code == 200 and r_adm_nodes.status_code == 200
        etag_edges = r_adm_edges.headers["ETag"]
        etag_nodes = r_adm_nodes.headers["ETag"]

        # Verify admin gets 304 with the same ETag (proving cache + ETag are live).
        assert (
            client.get(
                "/api/admin/network/edges",
                headers={**hdr_admin, "If-None-Match": etag_edges},
            ).status_code
            == 304
        )
        assert (
            client.get(
                "/api/admin/network/nodes",
                headers={**hdr_admin, "If-None-Match": etag_nodes},
            ).status_code
            == 304
        )

        # Both regular Explorer AND Trail Master MUST receive 403 on all 6 admin endpoints,
        # including when presenting valid admin ETags (auth-first before 304/cache hit, AC-41).
        for label, hdrs in [("regular", hdr_regular), ("trail_master", hdr_tm)]:
            assert client.get("/api/admin/config", headers=hdrs).status_code == 403, label
            assert (
                client.put(
                    "/api/admin/config",
                    json={
                        "min_required_tracks": 9,
                        "point_simplification_distance_m": 99.0,
                        "node_snap_radius_m": 99.0,
                        "free_route_creations": 9,
                        "rejected_track_grace_period_hours": 9.0,
                    },
                    headers=hdrs,
                ).status_code
                == 403
            ), label
            assert client.get("/api/admin/users", headers=hdrs).status_code == 403, label
            assert client.get("/api/admin/network/edges", headers=hdrs).status_code == 403, label
            assert (
                client.get(
                    "/api/admin/network/edges",
                    headers={**hdrs, "If-None-Match": etag_edges},
                ).status_code
                == 403
            ), f"{label} with If-None-Match edges"
            assert client.get("/api/admin/network/nodes", headers=hdrs).status_code == 403, label
            assert (
                client.get(
                    "/api/admin/network/nodes",
                    headers={**hdrs, "If-None-Match": etag_nodes},
                ).status_code
                == 403
            ), f"{label} with If-None-Match nodes"
            assert (
                client.post(
                    "/api/admin/imports",
                    json={"source": "server"},
                    headers=hdrs,
                ).status_code
                == 403
            ), label

        # Cross-user upload ownership isolation:
        # User A (regular) creates a DRAFT; User B (Trail Master) tries confirm & delete.
        r_draft = client.post(
            "/api/uploads/validate",
            files={"file": ("owner_only.gpx", SECOND_GPX_BYTES, "application/gpx+xml")},
            headers=hdr_regular,
        )
        assert r_draft.status_code == 200, r_draft.text
        draft_id = UUID(r_draft.json()["upload_id"])

        r_foreign_confirm = client.post(
            f"/api/uploads/{draft_id}/confirm",
            json={"overall_difficulty": 3},
            headers={**hdr_tm, "Idempotency-Key": str(uuid4())},
        )
        assert r_foreign_confirm.status_code in (403, 404), r_foreign_confirm.text

        r_foreign_delete = client.delete(f"/api/uploads/{draft_id}", headers=hdr_tm)
        assert r_foreign_delete.status_code in (403, 404), r_foreign_delete.text

        # Draft row MUST remain completely unmutated in DB and still confirmable by its owner.
        with db_session_factory() as db:
            draft_row = db.execute(select(Upload).where(Upload.id == draft_id)).scalar_one()
            assert draft_row.status == UploadStatus.DRAFT.value
            assert draft_row.overall_difficulty is None

        r_owner_confirm = client.post(
            f"/api/uploads/{draft_id}/confirm",
            json={"overall_difficulty": 1},
            headers={**hdr_regular, "Idempotency-Key": str(uuid4())},
        )
        assert r_owner_confirm.status_code == 202, r_owner_confirm.text


def test_ac103_contribution_level_does_not_weight_ratings_or_alter_routing(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Trail Master (25 ACTIVE) vs Explorer (0 ACTIVE) yield unweighted mean & identical routes."""
    upload_dir = tmp_path / "uploads_ac103"
    app, core_settings = _build_app(postgres_db_url, upload_dir)
    _set_app_config_value(db_session_factory, CONFIG_KEY_FREE_ROUTE_CREATIONS, 5)

    with TestClient(app, base_url="http://testserver") as client:
        _adm_id, hdr_admin, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="Seed",
            last_name="Admin",
            email="seed.ac103@example.com",
            username="SeedAdminOne",
            role=UserRole.SYSTEM,
        )
        tm_id, hdr_tm, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="Veteran",
            last_name="Rider",
            email="veteran@example.com",
            username="VeteranRider",
        )
        _seed_active_uploads_for_user(db_session_factory, tm_id, 25, prefix="tm_ac103")

        _exp_id, hdr_exp, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="Newbie",
            last_name="Rider",
            email="newbie@example.com",
            username="NewbieRider",
        )

        # Verify derived contribution levels: Trail Master (25) vs Explorer (0).
        assert (
            client.get("/api/auth/me", headers=hdr_tm).json()["contribution_level"]["badge_key"]
            == ContributionLevelKey.TRAIL_MASTER.value
        )
        assert (
            client.get("/api/auth/me", headers=hdr_exp).json()["contribution_level"]["badge_key"]
            == ContributionLevelKey.EXPLORER.value
        )

        _upload_id, edge_ids = _upload_and_ingest_track(
            client,
            db_session_factory,
            headers=hdr_admin,
            filename="shared_trail.gpx",
            gpx_bytes=SAMPLE_GPX_BYTES,
            overall_difficulty=2,
            upload_dir=upload_dir,
            core_settings=core_settings,
        )
        edge_id = edge_ids[0]

        # Trail Master rates 1, Explorer rates 3 -> strictly unweighted mean (1+3)/2 = 2.0
        r_tm_rate = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 1},
            headers=hdr_tm,
        )
        assert r_tm_rate.status_code == 200, r_tm_rate.text

        r_exp_rate = client.put(
            f"/api/network/edges/{edge_id}/rating",
            json={"difficulty": 3},
            headers=hdr_exp,
        )
        assert r_exp_rate.status_code == 200, r_exp_rate.text
        assert r_exp_rate.json()["avg_difficulty"] == 2.0
        assert r_exp_rate.json()["display_level"] == 2
        assert r_exp_rate.json()["report_count"] == 2

        # Routing produces identical segments for Trail Master vs Explorer (level has zero effect).
        r_route_tm = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_tm,
        )
        r_route_exp = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_exp,
        )
        assert r_route_tm.status_code == 200, r_route_tm.text
        assert r_route_exp.status_code == 200, r_route_exp.text
        assert r_route_tm.json()["segments"] == r_route_exp.json()["segments"]
        assert r_route_tm.json()["diagnostics"] is None
        assert r_route_exp.json()["diagnostics"] is None


# ---------------------------------------------------------------------------
# 3. AC-42: Admin Users Directory Field Redaction & Zero Password Exposure
# ---------------------------------------------------------------------------


def test_ac42_admin_users_directory_redaction_and_zero_password_or_token_exposure(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """GET /api/admin/users exposes strictly 6 fields; auth endpoints never leak hash or token."""
    upload_dir = tmp_path / "uploads_ac42"
    app, _core_settings = _build_app(postgres_db_url, upload_dir)

    secret_password = "MySecretPass9@"
    with TestClient(app, base_url="http://testserver") as client:
        _adm_id, hdr_admin, tok_admin = _register_and_login(
            client,
            db_session_factory,
            first_name="Dir",
            last_name="Admin",
            email="dir.admin@example.com",
            username="DirAdmin",
            password=secret_password,
            role=UserRole.SYSTEM,
        )
        reg_user_resp = client.post(
            "/api/auth/register",
            json={
                "first_name": "Norm",
                "last_name": "Member",
                "email": "norm.member@example.com",
                "username": "NormMember",
                "password": secret_password,
            },
            headers=SAME_ORIGIN_HEADERS,
        )
        assert reg_user_resp.status_code == 201
        login_user_resp = client.post(
            "/api/auth/login",
            json={"username": "NormMember", "password": secret_password},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_user_resp.status_code == 200
        tok_user = next(iter(login_user_resp.cookies.values()))
        cookie_user = "; ".join(f"{k}={v}" for k, v in login_user_resp.cookies.items())
        client.cookies.clear()
        hdr_user = {**SAME_ORIGIN_HEADERS, "Cookie": cookie_user}
        me_user_resp = client.get("/api/auth/me", headers=hdr_user)
        assert me_user_resp.status_code == 200

        # Also create an inactive user to verify inactive accounts serialize cleanly too.
        inact_id, _hdr_inact, tok_inact = _register_and_login(
            client,
            db_session_factory,
            first_name="Former",
            last_name="Member",
            email="former.member@example.com",
            username="FormerMember",
            password=secret_password,
        )
        with db_session_factory() as db, db.begin():
            inact_user = db.execute(select(User).where(User.id == inact_id)).scalar_one()
            inact_user.user_type = UserRole.INACTIVE.value
            inact_user.preferred_language = "en"
            hashes = list(db.scalars(select(User.password_hash)).all())
            token_hashes = list(db.scalars(select(UserSession.token_hash)).all())

        r_users = client.get("/api/admin/users", headers=hdr_admin)
        assert r_users.status_code == 200, r_users.text
        users_list = r_users.json()["users"]
        assert len(users_list) == 3

        expected_keys = {"id", "username", "first_name", "last_name", "email", "user_type"}
        for user_item in users_list:
            assert set(user_item.keys()) == expected_keys

        secret_needles = (
            secret_password,
            "$argon2",
            tok_admin,
            tok_user,
            tok_inact,
            *hashes,
            *token_hashes,
        )
        forbidden_secret_keys = frozenset(
            {"password", "password_hash", "token", "token_hash", "raw_token", "session_token"}
        )

        for label, payload in [
            ("GET /api/admin/users", r_users.json()),
            ("POST /api/auth/register", reg_user_resp.json()),
            ("POST /api/auth/login", login_user_resp.json()),
            ("GET /api/auth/me", me_user_resp.json()),
        ]:
            _assert_no_forbidden_data(
                payload,
                forbidden_keys=forbidden_secret_keys,
                forbidden_substrings=secret_needles,
                context=label,
            )


# ---------------------------------------------------------------------------
# 4. AC-47: Configuration & Public Endpoints Secret Non-Exposure
# ---------------------------------------------------------------------------


def test_ac47_config_public_health_and_validation_errors_never_leak_secrets(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admin/public/health/422 payloads never expose env secrets; invalid PUT leaves DB intact."""
    ors_secret = "ors-live-secret-token-9911"
    gh_secret = "gh-live-secret-token-8822"
    smtp_password = "smtp-live-secret-pass-7733"
    smtp_user = "smtp-secret-account-6644"
    stray_secret = "stray-db-config-secret-5566"
    db_password = make_url(postgres_db_url).password or ""

    monkeypatch.setenv("ORS_API_KEY", ors_secret)
    monkeypatch.setenv("GRAPHHOPPER_API_KEY", gh_secret)
    monkeypatch.setenv("SMTP_PASSWORD", smtp_password)
    monkeypatch.setenv("SMTP_USERNAME", smtp_user)

    # Plant a non-canonical secret row directly in app_config to prove strict key allowlisting.
    _set_app_config_value(db_session_factory, "smtp_password", stray_secret)

    upload_dir = tmp_path / "uploads_ac47"
    app, _core_settings = _build_app(postgres_db_url, upload_dir)

    secret_needles = tuple(
        s
        for s in (ors_secret, gh_secret, smtp_password, smtp_user, stray_secret, db_password)
        if s and len(s) >= 4
    )
    forbidden_secret_keys = frozenset(
        {
            "ors_api_key",
            "graphhopper_api_key",
            "smtp_password",
            "smtp_username",
            "database_url",
            "password",
            "api_key",
            "secret",
        }
    )
    expected_admin_config_keys = {
        "min_required_tracks",
        "point_simplification_distance_m",
        "node_snap_radius_m",
        "free_route_creations",
        "rejected_track_grace_period_hours",
        "updated_at",
        "updated_by",
    }

    with TestClient(app, base_url="http://testserver") as client:
        _adm_id, hdr_admin, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="Config",
            last_name="Admin",
            email="config.admin@example.com",
            username="ConfigAdmin",
            role=UserRole.SYSTEM,
        )

        r_health = client.get("/api/health")
        assert r_health.status_code == 200, r_health.text
        _assert_no_forbidden_data(
            r_health.json(),
            forbidden_keys=forbidden_secret_keys,
            forbidden_substrings=secret_needles,
            context="GET /api/health",
        )

        r_public = client.get("/api/config/public")
        assert r_public.status_code == 200, r_public.text
        _assert_no_forbidden_data(
            r_public.json(),
            forbidden_keys=forbidden_secret_keys,
            forbidden_substrings=secret_needles,
            context="GET /api/config/public",
        )

        r_cfg_get = client.get("/api/admin/config", headers=hdr_admin)
        assert r_cfg_get.status_code == 200, r_cfg_get.text
        assert set(r_cfg_get.json().keys()) == expected_admin_config_keys
        _assert_no_forbidden_data(
            r_cfg_get.json(),
            forbidden_keys=forbidden_secret_keys,
            forbidden_substrings=secret_needles,
            context="GET /api/admin/config",
        )

        # Valid update persists and returns exact 5 canonical keys + metadata.
        valid_update = {
            "min_required_tracks": 3,
            "point_simplification_distance_m": 12.5,
            "node_snap_radius_m": 22.5,
            "free_route_creations": 4,
            "rejected_track_grace_period_hours": 36.0,
        }
        r_cfg_put = client.put("/api/admin/config", json=valid_update, headers=hdr_admin)
        assert r_cfg_put.status_code == 200, r_cfg_put.text
        assert set(r_cfg_put.json().keys()) == expected_admin_config_keys
        _assert_no_forbidden_data(
            r_cfg_put.json(),
            forbidden_keys=forbidden_secret_keys,
            forbidden_substrings=secret_needles,
            context="PUT /api/admin/config (valid)",
        )

        # Invalid updates must fail with 422, leak zero secrets, and leave DB completely unchanged.
        invalid_payloads = [
            {**valid_update, "min_required_tracks": 0},
            {**valid_update, "node_snap_radius_m": -5.0},
            {**valid_update, "free_route_creations": True},
            {**valid_update, "ors_api_key": "injected"},
        ]
        for idx, bad_payload in enumerate(invalid_payloads):
            r_bad = client.put("/api/admin/config", json=bad_payload, headers=hdr_admin)
            assert r_bad.status_code == 422, f"payload {idx}: {r_bad.status_code} {r_bad.text}"
            _assert_no_forbidden_data(
                r_bad.json(),
                forbidden_keys=forbidden_secret_keys,
                forbidden_substrings=secret_needles,
                context=f"PUT /api/admin/config (422 #{idx})",
            )

        # Also check 422 validation payload on another endpoint (POST /api/routes).
        r_bad_route = client.post(
            "/api/routes",
            json={"request_id": "not-a-uuid", "start_lat": 999.0},
            headers=hdr_admin,
        )
        assert r_bad_route.status_code == 422
        _assert_no_forbidden_data(
            r_bad_route.json(),
            forbidden_keys=forbidden_secret_keys,
            forbidden_substrings=secret_needles,
            context="POST /api/routes (422)",
        )

        # Confirm DB values remain strictly equal to valid_update.
        r_cfg_after = client.get("/api/admin/config", headers=hdr_admin)
        assert r_cfg_after.status_code == 200
        for field, expected_val in valid_update.items():
            assert r_cfg_after.json()[field] == expected_val


# ---------------------------------------------------------------------------
# 5. AC-70 & AC-8: Exact Auth vs Eligibility Status Codes & Inactive Account Blocking
# ---------------------------------------------------------------------------


def test_ac70_ac8_exact_auth_vs_eligibility_status_codes_and_inactive_blocking(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Verify 403 (ineligible / expired grace / inactive session) vs 401 (revoked/expired/login)."""
    upload_dir = tmp_path / "uploads_ac70"
    app, _core_settings = _build_app(postgres_db_url, upload_dir)

    with TestClient(app, base_url="http://testserver") as client:
        # 1. Authenticated ineligible user (0 uploads, 0 free routes) -> 403 ROUTE_NOT_ALLOWED
        inelig_id, hdr_inelig, tok_inelig = _register_and_login(
            client,
            db_session_factory,
            first_name="Inelig",
            last_name="Rider",
            email="inelig@example.com",
            username="IneligRider",
        )
        r_inelig = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_inelig,
        )
        assert r_inelig.status_code == 403, r_inelig.text
        assert r_inelig.json()["code"] == ErrorCode.ROUTE_NOT_ALLOWED.value

        # 2. Authenticated user with expired rejection grace_until -> 403 ROUTE_NOT_ALLOWED
        tok_inelig_hash = hash_session_token(tok_inelig)
        with db_session_factory() as db, db.begin():
            sess = db.execute(
                select(UserSession).where(UserSession.token_hash == tok_inelig_hash)
            ).scalar_one()
            sess.grace_until = datetime.now(UTC) - timedelta(hours=1)

        r_expired_grace = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_inelig,
        )
        assert r_expired_grace.status_code == 403, r_expired_grace.text
        assert r_expired_grace.json()["code"] == ErrorCode.ROUTE_NOT_ALLOWED.value

        # 3. Logged-out session -> 401 SESSION_REVOKED
        r_logout = client.post("/api/auth/logout", json={}, headers=hdr_inelig)
        assert r_logout.status_code == 200, r_logout.text
        r_after_logout = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_inelig,
        )
        assert r_after_logout.status_code == 401, r_after_logout.text
        assert r_after_logout.json()["code"] == ErrorCode.SESSION_REVOKED.value

        # 4. Revoked session (DB revoked_at set directly) -> 401 SESSION_REVOKED
        _rev_id, hdr_rev, tok_rev = _register_and_login(
            client,
            db_session_factory,
            first_name="Revoked",
            last_name="Rider",
            email="revoked@example.com",
            username="RevokedRider",
        )
        with db_session_factory() as db, db.begin():
            rev_sess = db.execute(
                select(UserSession).where(UserSession.token_hash == hash_session_token(tok_rev))
            ).scalar_one()
            rev_sess.revoked_at = datetime.now(UTC) - timedelta(seconds=10)

        r_revoked = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_rev,
        )
        assert r_revoked.status_code == 401, r_revoked.text
        assert r_revoked.json()["code"] == ErrorCode.SESSION_REVOKED.value

        # 5. Expired session (DB expires_at in the past) -> 401 SESSION_EXPIRED
        _exp_id, hdr_exp, tok_exp = _register_and_login(
            client,
            db_session_factory,
            first_name="Expired",
            last_name="Rider",
            email="expired@example.com",
            username="ExpiredRider",
        )
        with db_session_factory() as db, db.begin():
            exp_sess = db.execute(
                select(UserSession).where(UserSession.token_hash == hash_session_token(tok_exp))
            ).scalar_one()
            exp_sess.created_at = datetime.now(UTC) - timedelta(days=10)
            exp_sess.expires_at = datetime.now(UTC) - timedelta(minutes=5)

        r_expired = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_exp,
        )
        assert r_expired.status_code == 401, r_expired.text
        assert r_expired.json()["code"] == ErrorCode.SESSION_EXPIRED.value

        # 6. Deactivated inactive account:
        #    - Existing live session -> 403 ACCOUNT_INACTIVE on /api/routes and /api/auth/me
        #    - Fresh login with valid password -> identical generic 401 INVALID_CREDENTIALS (AC-8)
        deact_password = "DeactPass1@"
        deact_id, hdr_deact, _tok_deact = _register_and_login(
            client,
            db_session_factory,
            first_name="Deact",
            last_name="Rider",
            email="deact@example.com",
            username="DeactRider",
            password=deact_password,
        )
        # Ensure user would otherwise be eligible if active.
        _seed_active_uploads_for_user(db_session_factory, deact_id, 2, prefix="deact_elig")

        with db_session_factory() as db, db.begin():
            deact_user = db.execute(select(User).where(User.id == deact_id)).scalar_one()
            deact_user.user_type = UserRole.INACTIVE.value

        r_deact_route = client.post(
            "/api/routes",
            json={"request_id": str(uuid4()), **ROUTE_PAYLOAD_BASE},
            headers=hdr_deact,
        )
        assert r_deact_route.status_code == 403, r_deact_route.text
        assert r_deact_route.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value

        r_deact_me = client.get("/api/auth/me", headers=hdr_deact)
        assert r_deact_me.status_code == 403, r_deact_me.text
        assert r_deact_me.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value

        # Compare login error for inactive account vs wrong password vs unknown user (AC-8).
        r_login_inactive = client.post(
            "/api/auth/login",
            json={"username": "DeactRider", "password": deact_password},
            headers=SAME_ORIGIN_HEADERS,
        )
        r_login_wrong_pw = client.post(
            "/api/auth/login",
            json={"username": "IneligRider", "password": "WrongPassword9@"},
            headers=SAME_ORIGIN_HEADERS,
        )
        r_login_unknown = client.post(
            "/api/auth/login",
            json={"username": "NoSuchRiderUser", "password": deact_password},
            headers=SAME_ORIGIN_HEADERS,
        )

        assert r_login_inactive.status_code == 401
        assert r_login_wrong_pw.status_code == 401
        assert r_login_unknown.status_code == 401
        assert r_login_inactive.json()["code"] == ErrorCode.INVALID_CREDENTIALS.value
        assert r_login_inactive.json()["code"] == r_login_wrong_pw.json()["code"]
        assert r_login_inactive.json()["code"] == r_login_unknown.json()["code"]
        assert r_login_inactive.json()["message"] == r_login_wrong_pw.json()["message"]
        assert r_login_inactive.json()["message"] == r_login_unknown.json()["message"]
        assert inelig_id != deact_id


# ---------------------------------------------------------------------------
# 6. AC-73: My Tracks Privacy & Safe Error Surface
# ---------------------------------------------------------------------------


class _FailingStorageAdapter:
    """Storage adapter that raises an internal-path StorageError to test AC-73 sanitization."""

    def read_bytes(self, ref: str) -> bytes:
        raise StorageError(
            f"PermissionError: failed reading /var/lib/ontrack/uploads/secret_storage_path/{ref}"
        )


def test_ac73_my_tracks_caller_isolation_draft_exclusion_and_safe_error_surface(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """GET /api/me/uploads isolates users, hides DRAFTs, and strips raw stack traces/file paths."""
    upload_dir = tmp_path / "uploads_ac73"
    app, core_settings = _build_app(postgres_db_url, upload_dir)

    with TestClient(app, base_url="http://testserver") as client:
        user_a_id, hdr_a, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="OwnerA",
            last_name="Tracker",
            email="ownera@example.com",
            username="OwnerATracker",
        )
        user_b_id, hdr_b, _ = _register_and_login(
            client,
            db_session_factory,
            first_name="OwnerB",
            last_name="Private",
            email="ownerb@example.com",
            username="OwnerBPrivate",
        )

        # User A has a real DRAFT upload (must NOT appear in GET /api/me/uploads).
        r_draft_a = client.post(
            "/api/uploads/validate",
            files={"file": ("a_secret_draft.gpx", SAMPLE_GPX_BYTES, "application/gpx+xml")},
            headers=hdr_a,
        )
        assert r_draft_a.status_code == 200, r_draft_a.text
        draft_a_id = r_draft_a.json()["upload_id"]

        # User A confirms a second upload and real worker ingestion fails with a StorageError
        # containing a raw internal filesystem path (max_attempts=1 -> TECHNICAL_FAILED).
        r_fail_val = client.post(
            "/api/uploads/validate",
            files={"file": ("a_real_worker_fail.gpx", SECOND_GPX_BYTES, "application/gpx+xml")},
            headers=hdr_a,
        )
        assert r_fail_val.status_code == 200, r_fail_val.text
        a_worker_failed_id = UUID(r_fail_val.json()["upload_id"])
        r_fail_conf = client.post(
            f"/api/uploads/{a_worker_failed_id}/confirm",
            json={"overall_difficulty": 2},
            headers={**hdr_a, "Idempotency-Key": str(uuid4())},
        )
        assert r_fail_conf.status_code == 202, r_fail_conf.text
        outcome = handle_ingest_upload(
            db_session_factory,
            a_worker_failed_id,
            storage=_FailingStorageAdapter(),  # type: ignore[arg-type]
            core_settings=core_settings,
            max_attempts=1,
        )
        assert outcome.status == UploadStatus.TECHNICAL_FAILED.value

        # Seed additional User A non-draft rows: ACTIVE, TECHNICAL_FAILED (poisoned stack trace),
        # and REJECTED (poisoned File "..." / Error: message), plus User B's private rows.
        now = datetime.now(UTC)
        a_active_id = uuid4()
        a_tech_failed_id = uuid4()
        a_rejected_id = uuid4()
        b_active_id = uuid4()
        b_pending_id = uuid4()

        with db_session_factory() as db, db.begin():
            db.add_all(
                [
                    Upload(
                        id=a_active_id,
                        user_id=user_a_id,
                        filename="a_active_trail.gpx",
                        original_ref=f"/var/lib/ontrack/private/{a_active_id}.gpx",
                        file_sha256="a1" * 32,
                        normalized_fingerprint="fa1" * 20,
                        status=UploadStatus.ACTIVE.value,
                        overall_difficulty=2,
                        accepted_at=now - timedelta(minutes=30),
                        processed_at=now - timedelta(minutes=29),
                    ),
                    Upload(
                        id=a_tech_failed_id,
                        user_id=user_a_id,
                        filename="a_failed_trail.gpx",
                        original_ref=f"/var/lib/ontrack/private/{a_tech_failed_id}.gpx",
                        file_sha256="a2" * 32,
                        normalized_fingerprint="fa2" * 20,
                        status=UploadStatus.TECHNICAL_FAILED.value,
                        overall_difficulty=3,
                        safe_error_message=(
                            "Traceback (most recent call last):\n"
                            '  File "/app/backend/app/workers/ingestion_jobs.py", line 91\n'
                            "psycopg.OperationalError: password=db_internal_secret"
                        ),
                        accepted_at=now - timedelta(minutes=20),
                        processed_at=now - timedelta(minutes=19),
                    ),
                    Upload(
                        id=a_rejected_id,
                        user_id=user_a_id,
                        filename="a_rejected_trail.gpx",
                        original_ref=f"/var/lib/ontrack/private/{a_rejected_id}.gpx",
                        file_sha256="a3" * 32,
                        normalized_fingerprint="fa3" * 20,
                        status=UploadStatus.REJECTED.value,
                        overall_difficulty=1,
                        rejection_code=RejectionCode.OUTSIDE_SERVICE_AREA.value,
                        safe_error_message=(
                            'Error: File "/var/lib/ontrack/uploads/secret_internal_path.gpx", '
                            "line 12 outside bounds"
                        ),
                        accepted_at=now - timedelta(minutes=10),
                        processed_at=now - timedelta(minutes=9),
                    ),
                    Upload(
                        id=b_active_id,
                        user_id=user_b_id,
                        filename="user_b_confidential_active.gpx",
                        original_ref=f"/var/lib/ontrack/private/{b_active_id}.gpx",
                        file_sha256="b1" * 32,
                        normalized_fingerprint="fb1" * 20,
                        status=UploadStatus.ACTIVE.value,
                        overall_difficulty=1,
                        accepted_at=now - timedelta(minutes=15),
                        processed_at=now - timedelta(minutes=14),
                    ),
                    Upload(
                        id=b_pending_id,
                        user_id=user_b_id,
                        filename="user_b_confidential_pending.gpx",
                        original_ref=f"/var/lib/ontrack/private/{b_pending_id}.gpx",
                        file_sha256="b2" * 32,
                        normalized_fingerprint="fb2" * 20,
                        status=UploadStatus.PENDING.value,
                        overall_difficulty=2,
                        accepted_at=now - timedelta(minutes=5),
                    ),
                ]
            )

        # User A calls GET /api/me/uploads
        r_my_a = client.get("/api/me/uploads", headers=hdr_a)
        assert r_my_a.status_code == 200, r_my_a.text
        body_a = r_my_a.json()
        returned_ids_a = {row["upload_id"] for row in body_a["uploads"]}

        assert returned_ids_a == {
            str(a_active_id),
            str(a_worker_failed_id),
            str(a_tech_failed_id),
            str(a_rejected_id),
        }
        assert draft_a_id not in returned_ids_a
        assert all(row["status"] != UploadStatus.DRAFT.value for row in body_a["uploads"])

        # Zero cross-user leakage and zero raw stack traces / internal paths anywhere in response
        _assert_no_forbidden_data(
            body_a,
            forbidden_keys=frozenset({"original_ref", "storage_key", "file_sha256"}),
            forbidden_substrings=(
                "user_b_confidential",
                str(b_active_id),
                str(b_pending_id),
                "ownerb",
                "a_secret_draft",
                "traceback",
                'file "',
                "/app/backend",
                "/var/lib/ontrack",
                "secret_internal_path",
                "secret_storage_path",
                "permissionerror",
                "psycopg",
                "db_internal_secret",
            ),
            context="GET /api/me/uploads (User A)",
        )

        # Verify safe fallback messages are populated and clean on TECHNICAL_FAILED and REJECTED
        by_id_a = {row["upload_id"]: row for row in body_a["uploads"]}
        worker_fail_msg = by_id_a[str(a_worker_failed_id)]["safe_error_message"]
        tech_msg = by_id_a[str(a_tech_failed_id)]["safe_error_message"]
        rej_msg = by_id_a[str(a_rejected_id)]["safe_error_message"]
        assert isinstance(worker_fail_msg, str) and len(worker_fail_msg) > 0
        assert isinstance(tech_msg, str) and len(tech_msg) > 0 and "\n" not in tech_msg
        assert isinstance(rej_msg, str) and len(rej_msg) > 0 and "\n" not in rej_msg
        assert by_id_a[str(a_active_id)]["safe_error_message"] is None

        # User B calls GET /api/me/uploads -> sees ONLY User B's rows, zero of User A's
        r_my_b = client.get("/api/me/uploads", headers=hdr_b)
        assert r_my_b.status_code == 200, r_my_b.text
        body_b = r_my_b.json()
        returned_ids_b = {row["upload_id"] for row in body_b["uploads"]}
        assert returned_ids_b == {str(b_active_id), str(b_pending_id)}
        _assert_no_forbidden_data(
            body_b,
            forbidden_keys=frozenset({"original_ref", "storage_key", "file_sha256"}),
            forbidden_substrings=(
                "a_active_trail",
                "a_failed_trail",
                "a_rejected_trail",
                "a_secret_draft",
                str(a_active_id),
                str(a_tech_failed_id),
                str(a_rejected_id),
                "ownera",
            ),
            context="GET /api/me/uploads (User B)",
        )
