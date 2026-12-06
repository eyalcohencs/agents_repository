"""Batch 11 Pre-Production Cutover Readiness integration suite (T-028 / T-029 prep).

Tests live PostGIS + pgRouting (via Testcontainers ``pgrouting/pgrouting:16-3.5-3.7``) for:
1. Wired ``app.workers.app.main(["--one-shot", "--queues", "user_uploads"])`` runtime
   processing both a valid upload (``ACTIVE`` + real graph nodes/edges/provenance) and
   a degenerate-geometry upload (``REJECTED`` + ``AC-69`` current-session grace).
2. Live ``run_maintenance(run_reconcile=True, run_cleanup=True)`` sweeping an expired
   draft, aged orphan file, expired session, expired route reservation/replay, expired
   idempotency record, and orphaned ``PENDING`` upload.
3. Live ``run_smoke_tests(..., strict_prod=True)`` against ``create_app(...)`` configured
   with ``APP_ENV=production`` and ``COOKIE_SECURE=True`` over ``httpx.ASGITransport``.
4. Real PostgreSQL + PostGIS + pgRouting ``pg_dump -Fc`` / ``pg_restore --exit-on-error``
   backup & restore drill with extension, revision, count, and live ``pgr_dijkstra`` checks.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
import anyio.from_thread
import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient
from geoalchemy2.elements import WKTElement
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker
from testcontainers.core.container import ExecConfig
from testcontainers.postgres import PostgresContainer

from app.admin import reset_admin_network_cache
from app.auth import AuthSettings, get_auth_settings
from app.auth.dependencies import hash_session_token
from app.auth.passwords import hash_password
from app.configuration.models import (
    CONFIG_KEY_MIN_REQUIRED_TRACKS,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.contracts.common import RejectionCode, ReservationState, UploadStatus
from app.core.config import Settings, get_settings
from app.core.models import (
    Edge,
    EdgeContribution,
    EdgeRating,
    IdempotencyRecord,
    IngestionRun,
    Node,
    RouteUsage,
    Track,
    Upload,
    User,
    UserSession,
)
from app.core.rate_limit import RateLimitSettings, get_rate_limit_settings
from app.ingestion.config import get_ingestion_settings
from app.integrations.geocoding import FakeGeocodingProvider, GeocodingSettings
from app.integrations.geocoding.config import get_geocoding_settings
from app.integrations.storage.config import get_storage_settings
from app.main import create_app
from app.network import reset_network_limiters
from app.ops.smoke_test import run_smoke_tests
from app.ratings import reset_ratings_limiters
from app.routing.router import reset_routing_limiters
from app.search import get_geocoding_provider, reset_search_limiters
from app.tracks.router import reset_tracks_limiters
from app.workers.app import get_worker_settings
from app.workers.app import main as worker_main
from app.workers.maintenance import run_maintenance
from tests.conftest import PGROUTING_IMAGE, build_alembic_config, to_psycopg_url

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}

VALID_CARMEL_GPX: bytes = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<gpx version="1.1" creator="OnTrackCutoverSuite">\n'
    b"  <trk><name>Carmel Cutover Trail</name>\n"
    b"    <trkseg>\n"
    b'      <trkpt lat="32.710000" lon="35.010000"><ele>150.0</ele></trkpt>\n'
    b'      <trkpt lat="32.712000" lon="35.012000"><ele>175.0</ele></trkpt>\n'
    b'      <trkpt lat="32.714000" lon="35.014000"><ele>200.0</ele></trkpt>\n'
    b"    </trkseg>\n"
    b"  </trk>\n"
    b"</gpx>\n"
)

DEGENERATE_GPX: bytes = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<gpx version="1.1" creator="OnTrackCutoverSuite">\n'
    b"  <trk><name>Degenerate Spur</name>\n"
    b"    <trkseg>\n"
    b'      <trkpt lat="32.650000" lon="35.050000"><ele>100.0</ele></trkpt>\n'
    b'      <trkpt lat="32.650035" lon="35.050000"><ele>100.0</ele></trkpt>\n'
    b"    </trkseg>\n"
    b"  </trk>\n"
    b"</gpx>\n"
)


def _clear_all_settings_caches() -> None:
    get_settings.cache_clear()
    get_worker_settings.cache_clear()
    get_storage_settings.cache_clear()
    get_ingestion_settings.cache_clear()
    get_auth_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    get_geocoding_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_caches_and_limiters() -> Generator[None, None, None]:
    _clear_all_settings_caches()
    reset_admin_network_cache()
    reset_network_limiters()
    reset_ratings_limiters()
    reset_routing_limiters()
    reset_search_limiters()
    reset_tracks_limiters()
    yield
    _clear_all_settings_caches()
    reset_admin_network_cache()


@pytest.fixture(scope="module")
def cutover_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Upgrade the session Testcontainers PostGIS/pgRouting DB to Alembic head."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(cutover_db_engine: Engine) -> sessionmaker[Session]:
    """Reset all application + Procrastinate tables and seed canonical app_config."""
    with cutover_db_engine.begin() as conn:
        conn.execute(
            text(
                """
                TRUNCATE TABLE
                    idempotency_records,
                    route_usage,
                    edge_ratings,
                    edge_contributions,
                    ingestion_runs,
                    upload_segments,
                    batch_files,
                    batch_imports,
                    uploads,
                    tracks,
                    edges,
                    nodes,
                    sessions,
                    app_config,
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

    factory = sessionmaker(
        bind=cutover_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    with factory() as db, db.begin():
        for key, value in DEFAULT_APP_CONFIG.items():
            db.add(AppConfig(key=key, value=value))
    return factory


class _SyncASGITransport(httpx.BaseTransport):
    """Bridge synchronous ``httpx.Client`` calls onto ``httpx.ASGITransport`` via AnyIO."""

    def __init__(
        self,
        portal: anyio.from_thread.BlockingPortal,
        asgi_transport: httpx.ASGITransport,
    ) -> None:
        self._portal = portal
        self._asgi_transport = asgi_transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        async def _send() -> httpx.Response:
            response = await self._asgi_transport.handle_async_request(request)
            try:
                body = await response.aread()
            finally:
                await response.aclose()
            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                content=body,
            )

        return self._portal.call(_send)

    def close(self) -> None:
        self._portal.call(self._asgi_transport.aclose)


# ---------------------------------------------------------------------------
# 1. Wired worker runtime (app.workers.app.main(["--one-shot"]))
# ---------------------------------------------------------------------------


def test_wired_worker_main_one_shot_ingests_valid_and_rejects_degenerate_with_grace(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("DATABASE_URL", postgres_db_url)
    monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(uploads_dir))
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    _clear_all_settings_caches()

    app = create_app(
        Settings(
            app_env="test",
            database_url=postgres_db_url,
            upload_storage_dir=str(uploads_dir),
        ),
        auth_settings=AuthSettings(),
        rate_limit_settings=RateLimitSettings(rate_limit_enabled=False),
        csrf_allowed_origins=("http://testserver",),
        enable_csrf=True,
        enable_rate_limit=False,
    )

    with (
        TestClient(app, base_url="http://testserver") as valid_client,
        TestClient(app, base_url="http://testserver") as deg_client_s1,
    ):
        for client, uname, email in (
            (valid_client, "ValidCutoverRider", "valid.cutover@example.com"),
            (deg_client_s1, "DegenerateCutoverRider", "deg.cutover@example.com"),
        ):
            reg = client.post(
                "/api/auth/register",
                json={
                    "username": uname,
                    "email": email,
                    "first_name": "Test",
                    "last_name": "Rider",
                    "password": "Trail1@Password",
                    "preferred_language": "en",
                },
                headers=SAME_ORIGIN_HEADERS,
            )
            assert reg.status_code == 201, reg.text
            login = client.post(
                "/api/auth/login",
                json={"username": uname, "password": "Trail1@Password"},
                headers=SAME_ORIGIN_HEADERS,
            )
            assert login.status_code == 200, login.text

        # Enqueue valid user upload
        val_resp = valid_client.post(
            "/api/uploads/validate",
            files={"file": ("carmel.gpx", VALID_CARMEL_GPX, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert val_resp.status_code == 200, val_resp.text
        valid_upload_id = val_resp.json()["upload_id"]
        conf_valid = valid_client.post(
            f"/api/uploads/{valid_upload_id}/confirm",
            json={"overall_difficulty": 2},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "cutover-valid-1"},
        )
        assert conf_valid.status_code == 202, conf_valid.text
        assert conf_valid.json()["status"] == UploadStatus.PENDING.value

        # Enqueue degenerate upload in Session S1
        deg_val = deg_client_s1.post(
            "/api/uploads/validate",
            files={"file": ("deg.gpx", DEGENERATE_GPX, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert deg_val.status_code == 200, deg_val.text
        deg_upload_id = deg_val.json()["upload_id"]
        conf_deg = deg_client_s1.post(
            f"/api/uploads/{deg_upload_id}/confirm",
            json={"overall_difficulty": 1},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "cutover-deg-1"},
        )
        assert conf_deg.status_code == 202, conf_deg.text
        assert deg_client_s1.get("/api/me/entitlement").json()["qualifying_count"] == 1

        # Run real wired worker CLI entrypoint with NO manual handler injection
        exit_code = worker_main(["--one-shot", "--queues", "user_uploads"])
        assert exit_code == 0

        # Verify valid upload is ACTIVE with real graph nodes, edges & provenance
        with db_session_factory() as db:
            valid_row = db.get(Upload, valid_upload_id)
            assert valid_row is not None
            assert valid_row.status == UploadStatus.ACTIVE.value
            assert valid_row.track_id is not None
            assert db.get(Track, valid_row.track_id) is not None

            node_count = int(db.execute(select(func.count()).select_from(Node)).scalar_one())
            edge_count = int(db.execute(select(func.count()).select_from(Edge)).scalar_one())
            run_row = db.execute(
                select(IngestionRun).where(IngestionRun.upload_id == valid_row.id)
            ).scalar_one()
            contrib_count = int(
                db.execute(
                    select(func.count())
                    .select_from(EdgeContribution)
                    .where(EdgeContribution.ingestion_run_id == run_row.id)
                ).scalar_one()
            )
            revision = int(
                db.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one()
            )
            assert node_count >= 2
            assert edge_count >= 1
            assert contrib_count == edge_count
            assert revision >= 1

            # Verify degenerate upload became REJECTED and applied AC-69 session grace
            deg_row = db.get(Upload, deg_upload_id)
            assert deg_row is not None
            assert deg_row.status == UploadStatus.REJECTED.value
            assert deg_row.rejection_code == RejectionCode.DEGENERATE_GEOMETRY.value

            deg_user = db.execute(
                select(User).where(User.username == "DegenerateCutoverRider")
            ).scalar_one()
            deg_sessions = db.execute(
                select(UserSession).where(UserSession.user_id == deg_user.id)
            ).scalars().all()
            assert len(deg_sessions) == 1
            assert deg_sessions[0].grace_until is not None

        # Session S1 still allowed under grace even though qualifying_count dropped to 0
        s1_ent = deg_client_s1.get("/api/me/entitlement").json()
        assert s1_ent["qualifying_count"] == 0
        assert s1_ent["allowed"] is True
        assert s1_ent["grace_until"] is not None

        # Fresh Session S2 has zero grace and is blocked with 403 on POST /api/routes (AC-69)
        with TestClient(app, base_url="http://testserver") as deg_client_s2:
            login_s2 = deg_client_s2.post(
                "/api/auth/login",
                json={"username": "DegenerateCutoverRider", "password": "Trail1@Password"},
                headers=SAME_ORIGIN_HEADERS,
            )
            assert login_s2.status_code == 200
            s2_ent = deg_client_s2.get("/api/me/entitlement").json()
            assert s2_ent["allowed"] is False
            assert s2_ent["grace_until"] is None
            route_s2 = deg_client_s2.post(
                "/api/routes",
                json={
                    "start_lat": 32.7100,
                    "start_lng": 35.0100,
                    "end_lat": 32.7140,
                    "end_lng": 35.0140,
                    "request_id": str(uuid4()),
                },
                headers=SAME_ORIGIN_HEADERS,
            )
            assert route_s2.status_code == 403


# ---------------------------------------------------------------------------
# 2. Live maintenance execution (reconcile + all 5 cleanup sweeps)
# ---------------------------------------------------------------------------


def test_live_maintenance_executes_reconcile_and_all_cleanup_sweeps(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("DATABASE_URL", postgres_db_url)
    monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(uploads_dir))
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("ORPHAN_FILE_GRACE_MINUTES", "30")
    monkeypatch.setenv("WORKER_RECONCILE_PENDING_GRACE_S", "30")
    _clear_all_settings_caches()

    now = datetime.now(UTC)
    expired_draft_id = uuid4()
    orphan_pending_id = uuid4()
    expired_draft_key = f"uploads/1/{expired_draft_id}.gpx"
    orphan_file_key = "uploads/1/unreferenced_aged.gpx"
    pending_file_key = f"uploads/1/{orphan_pending_id}.gpx"

    for rel_key, body in (
        (expired_draft_key, b"<gpx>draft</gpx>"),
        (orphan_file_key, b"<gpx>orphan</gpx>"),
        (pending_file_key, b"<gpx>pending</gpx>"),
    ):
        file_path = uploads_dir / rel_key
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(body)

    # Backdate aged orphan file past 30-minute grace window
    aged_epoch = (now - timedelta(hours=2)).timestamp()
    os.utime(uploads_dir / orphan_file_key, (aged_epoch, aged_epoch))

    expired_token_hash = hash_session_token("expired-token-1")
    active_token_hash = hash_session_token("active-token-1")

    with db_session_factory() as db, db.begin():
        user = User(
            username="MaintRider",
            email="maint@example.com",
            first_name="Maint",
            last_name="User",
            password_hash="$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA",
            user_type="regular",
            preferred_language="en",
        )
        db.add(user)
        db.flush()

        # 1. Expired DRAFT upload
        db.add(
            Upload(
                id=expired_draft_id,
                user_id=user.id,
                filename="expired_draft.gpx",
                original_ref=expired_draft_key,
                file_sha256="a" * 64,
                normalized_fingerprint="fp-expired-draft",
                status=UploadStatus.DRAFT.value,
                draft_expires_at=now - timedelta(minutes=10),
            )
        )
        # 2. Orphaned PENDING upload (older than WORKER_RECONCILE_PENDING_GRACE_S, no todo job)
        db.add(
            Upload(
                id=orphan_pending_id,
                user_id=user.id,
                filename="orphan_pending.gpx",
                original_ref=pending_file_key,
                file_sha256="b" * 64,
                normalized_fingerprint="fp-orphan-pending",
                status=UploadStatus.PENDING.value,
                overall_difficulty=2,
                accepted_at=now - timedelta(minutes=5),
                created_at=now - timedelta(minutes=5),
            )
        )
        # 3. Expired session (+ active session that must remain)
        db.add(
            UserSession(
                token_hash=expired_token_hash,
                session_id=uuid4(),
                user_id=user.id,
                created_at=now - timedelta(days=8),
                expires_at=now - timedelta(hours=1),
            )
        )
        db.add(
            UserSession(
                token_hash=active_token_hash,
                session_id=uuid4(),
                user_id=user.id,
                created_at=now - timedelta(hours=1),
                expires_at=now + timedelta(days=6),
            )
        )
        # 4. Expired RESERVED route usage + CONSUMED row with expired replay payload
        reserved_req = uuid4()
        consumed_req = uuid4()
        db.add(
            RouteUsage(
                user_id=user.id,
                request_id=reserved_req,
                coord_fingerprint="fp-reserved",
                attempt_id=uuid4(),
                state=ReservationState.RESERVED.value,
                expires_at=now - timedelta(minutes=5),
            )
        )
        db.add(
            RouteUsage(
                user_id=user.id,
                request_id=consumed_req,
                coord_fingerprint="fp-consumed",
                attempt_id=uuid4(),
                state=ReservationState.CONSUMED.value,
                response_json={"route_id": str(uuid4())},
                replay_expires_at=now - timedelta(minutes=5),
                settled_at=now - timedelta(minutes=15),
            )
        )
        # 5. Expired idempotency record
        db.add(
            IdempotencyRecord(
                user_id=user.id,
                operation="upload_confirm",
                key="expired-idem-key",
                payload_fingerprint="fp-idem",
                status_code=202,
                response_json={"upload_id": str(uuid4())},
                expires_at=now - timedelta(minutes=10),
            )
        )

    summary = run_maintenance(run_reconcile=True, run_cleanup=True, now=now)

    assert summary["status"] == "ok"
    assert summary["executed"] == ["reconcile", "cleanup"]

    reconcile = summary["reconcile"]
    assert str(orphan_pending_id) in reconcile["reenqueued_upload_ids"]
    assert len(reconcile["reenqueued_job_ids"]) >= 1

    cleanup = summary["cleanup"]
    assert cleanup["drafts"]["deleted_count"] == 1
    assert cleanup["drafts"]["deleted_draft_ids"] == [str(expired_draft_id)]
    assert cleanup["drafts"]["deleted_file_keys"] == [expired_draft_key]

    assert cleanup["orphans"]["deleted_count"] == 1
    assert cleanup["orphans"]["deleted_file_keys"] == [orphan_file_key]

    assert cleanup["sessions"]["deleted_count"] == 1
    assert cleanup["route_usage"]["expired_reservations_count"] == 1
    assert cleanup["route_usage"]["cleared_replays_count"] == 1
    assert cleanup["idempotency"]["deleted_count"] == 1

    # Verify live DB + storage state post-maintenance
    assert not (uploads_dir / expired_draft_key).exists()
    assert not (uploads_dir / orphan_file_key).exists()
    assert (uploads_dir / pending_file_key).exists()

    with db_session_factory() as db:
        assert db.get(Upload, expired_draft_id) is None
        assert db.get(UserSession, expired_token_hash) is None
        assert db.get(UserSession, active_token_hash) is not None
        consumed_row = db.execute(
            select(RouteUsage).where(RouteUsage.request_id == consumed_req)
        ).scalar_one()
        assert consumed_row.state == ReservationState.CONSUMED.value
        assert consumed_row.response_json is None
        assert consumed_row.replay_expires_at is None
        reserved_row = db.execute(
            select(RouteUsage).where(RouteUsage.request_id == reserved_req)
        ).scalar_one()
        assert reserved_row.state == ReservationState.EXPIRED.value
        assert (
            db.execute(
                select(func.count()).select_from(IdempotencyRecord)
            ).scalar_one()
            == 0
        )
        todo_job_count = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM procrastinate_jobs "
                    "WHERE queueing_lock = :lock AND status = 'todo'"
                ),
                {"lock": f"upload:{orphan_pending_id}"},
            ).scalar_one()
        )
        assert todo_job_count == 1


# ---------------------------------------------------------------------------
# 3. Live smoke test runner against APP_ENV=production FastAPI app
# ---------------------------------------------------------------------------


def test_live_smoke_tests_strict_prod_against_production_fastapi_app(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    smoke_username = "prod_smoke_rider"
    smoke_password = "ProdSmoke!Password99"

    with db_session_factory() as db, db.begin():
        db.add(
            User(
                username=smoke_username,
                email="prod.smoke@ontrack.example.com",
                first_name="Prod",
                last_name="Smoke",
                password_hash=hash_password(smoke_password),
                user_type="regular",
                preferred_language="en",
            )
        )
        n1 = Node(geom=WKTElement("POINT(35.01 32.61)", srid=4326), ele=120.0)
        n2 = Node(geom=WKTElement("POINT(35.02 32.62)", srid=4326), ele=140.0)
        db.add_all([n1, n2])
        db.flush()
        db.add(
            Edge(
                source=n1.id,
                target=n2.id,
                geom=WKTElement("LINESTRING(35.01 32.61, 35.02 32.62)", srid=4326),
                length_m=1450.0,
                initial_difficulty=2,
            )
        )

    prod_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="production",
        database_url=postgres_db_url,
        cookie_secure=True,
        support_email="ops@ontrack.example.com",
    )
    prod_auth = AuthSettings(
        _env_file=None,  # type: ignore[call-arg]
        csrf_allowed_origins=("https://ontrack.example.com",),
    )
    prod_app = create_app(
        prod_settings,
        auth_settings=prod_auth,
        rate_limit_settings=RateLimitSettings(rate_limit_enabled=False),
        csrf_allowed_origins=("https://ontrack.example.com",),
        enable_csrf=True,
        enable_rate_limit=False,
    )
    prod_app.dependency_overrides[get_geocoding_settings] = lambda: GeocodingSettings(
        _env_file=None,  # type: ignore[call-arg]
        geocoding_provider="fake",
    )
    prod_app.dependency_overrides[get_geocoding_provider] = lambda: FakeGeocodingProvider()

    # Simulate Nginx serving /privacy-and-terms-of-use while routing /api/* & docs checks to FastAPI
    async def nginx_plus_api_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope["type"] == "http"
            and scope.get("method") == "GET"
            and scope.get("path") == "/privacy-and-terms-of-use"
        ):
            body = b"<!doctype html><html><body>OnTrack Privacy & Terms</body></html>"
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await prod_app(scope, receive, send)

    with (
        anyio.from_thread.start_blocking_portal() as portal,
        portal.wrap_async_context_manager(prod_app.router.lifespan_context(prod_app)),
    ):
        asgi_transport = httpx.ASGITransport(app=nginx_plus_api_asgi)
        sync_transport = _SyncASGITransport(portal, asgi_transport)
        with httpx.Client(transport=sync_transport, follow_redirects=False) as client:
            report = run_smoke_tests(
                "https://ontrack.example.com",
                strict_prod=True,
                username=smoke_username,
                password=smoke_password,
                client=client,
            )

    assert report.passed is True, [c.to_dict() for c in report.checks if not c.passed]
    assert report.status == "ok"
    assert report.authenticated is True
    assert [c.name for c in report.checks] == [
        "health",
        "public_config",
        "docs_disabled",
        "redoc_disabled",
        "openapi_disabled",
        "spa_fallback",
        "auth_login",
        "auth_me",
        "map_search",
        "network_edges",
        "auth_logout",
    ]
    by_name = {c.name: c for c in report.checks}
    assert by_name["docs_disabled"].status_code == 404
    assert by_name["redoc_disabled"].status_code == 404
    assert by_name["openapi_disabled"].status_code == 404
    assert by_name["auth_login"].status_code == 200
    assert by_name["auth_me"].status_code == 200
    assert by_name["map_search"].status_code == 200
    assert by_name["network_edges"].status_code == 200
    assert by_name["auth_logout"].status_code == 200


# ---------------------------------------------------------------------------
# 4. Real PostgreSQL + PostGIS + pgRouting Backup & Restore Drill
# ---------------------------------------------------------------------------


def test_postgres_postgis_pgrouting_backup_and_restore_drill() -> None:
    with PostgresContainer(PGROUTING_IMAGE) as container:
        source_url = to_psycopg_url(container.get_connection_url())
        command.upgrade(build_alembic_config(source_url), "head")

        src_engine = create_engine(source_url, pool_pre_ping=True)
        try:
            src_sf = sessionmaker(
                bind=src_engine,
                autocommit=False,
                autoflush=False,
                expire_on_commit=False,
            )
            with src_sf() as db, db.begin():
                rider = User(
                    username="BackupRider",
                    email="backup.rider@example.com",
                    first_name="Backup",
                    last_name="Rider",
                    password_hash=hash_password("BackupPass!123"),
                    user_type="regular",
                    preferred_language="he",
                )
                admin = User(
                    username="BackupAdmin",
                    email="backup.admin@example.com",
                    first_name="Backup",
                    last_name="Admin",
                    password_hash=hash_password("BackupAdmin!123"),
                    user_type="system",
                    preferred_language="en",
                )
                db.add_all([rider, admin])
                db.flush()

                n1 = Node(geom=WKTElement("POINT(35.010 32.710)", srid=4326), ele=150.0)
                n2 = Node(geom=WKTElement("POINT(35.012 32.712)", srid=4326), ele=175.0)
                n3 = Node(geom=WKTElement("POINT(35.014 32.714)", srid=4326), ele=200.0)
                db.add_all([n1, n2, n3])
                db.flush()
                start_node_id = n1.id
                end_node_id = n3.id

                e1 = Edge(
                    source=n1.id,
                    target=n2.id,
                    geom=WKTElement("LINESTRING(35.010 32.710, 35.012 32.712)", srid=4326),
                    length_m=290.0,
                    initial_difficulty=1,
                )
                e2 = Edge(
                    source=n2.id,
                    target=n3.id,
                    geom=WKTElement("LINESTRING(35.012 32.712, 35.014 32.714)", srid=4326),
                    length_m=310.0,
                    initial_difficulty=2,
                )
                db.add_all([e1, e2])
                db.flush()

                db.add_all(
                    [
                        EdgeRating(edge_id=e1.id, user_id=rider.id, difficulty=2),
                        EdgeRating(edge_id=e2.id, user_id=admin.id, difficulty=3),
                    ]
                )
                track = Track(
                    id="backup-drill-fp-1",
                    normalized_geom=WKTElement(
                        "MULTILINESTRING((35.010 32.710, 35.012 32.712, 35.014 32.714))",
                        srid=4326,
                    ),
                )
                db.add(track)
                db.flush()

                db.add(
                    Upload(
                        id=uuid4(),
                        user_id=rider.id,
                        filename="carmel_backup.gpx",
                        original_ref="uploads/1/carmel_backup.gpx",
                        file_sha256="c" * 64,
                        normalized_fingerprint="backup-drill-fp-1",
                        status=UploadStatus.ACTIVE.value,
                        overall_difficulty=2,
                        track_id=track.id,
                    )
                )
                for cfg_key, cfg_val in DEFAULT_APP_CONFIG.items():
                    val = 2 if cfg_key == CONFIG_KEY_MIN_REQUIRED_TRACKS else cfg_val
                    db.merge(AppConfig(key=cfg_key, value=val, updated_by=admin.id))
                db.execute(text("UPDATE graph_metadata SET revision = 7 WHERE id = 1"))

            with src_engine.connect() as conn:
                src_alembic = str(
                    conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                )
        finally:
            src_engine.dispose()

        pg_env = {"PGPASSWORD": container.password}
        dump_res = container.exec(
            ExecConfig(
                command=[
                    "pg_dump",
                    "-U",
                    container.username,
                    "-d",
                    container.dbname,
                    "-Fc",
                    "--no-owner",
                    "--no-acl",
                    "-f",
                    "/tmp/ontrack_drill.dump",
                ],
                environment=pg_env,
            )
        )
        assert dump_res.exit_code == 0, dump_res.output.decode("utf-8", errors="replace")

        target_db = "ontrack_restored"
        recreate_res = container.exec(
            ExecConfig(
                command=[
                    "psql",
                    "-U",
                    container.username,
                    "-d",
                    "postgres",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    f"DROP DATABASE IF EXISTS {target_db};",
                    "-c",
                    f"CREATE DATABASE {target_db};",
                ],
                environment=pg_env,
            )
        )
        assert recreate_res.exit_code == 0, recreate_res.output.decode("utf-8", errors="replace")

        ext_res = container.exec(
            ExecConfig(
                command=[
                    "psql",
                    "-U",
                    container.username,
                    "-d",
                    target_db,
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    "CREATE EXTENSION IF NOT EXISTS postgis; "
                    "CREATE EXTENSION IF NOT EXISTS pgrouting;",
                ],
                environment=pg_env,
            )
        )
        assert ext_res.exit_code == 0, ext_res.output.decode("utf-8", errors="replace")

        restore_res = container.exec(
            ExecConfig(
                command=[
                    "pg_restore",
                    "-U",
                    container.username,
                    "-d",
                    target_db,
                    "--no-owner",
                    "--no-acl",
                    "--exit-on-error",
                    "/tmp/ontrack_drill.dump",
                ],
                environment=pg_env,
            )
        )
        assert restore_res.exit_code == 0, restore_res.output.decode("utf-8", errors="replace")

        restored_url = f"{source_url.rsplit('/', 1)[0]}/{target_db}"
        restored_engine = create_engine(restored_url, pool_pre_ping=True)
        try:
            with restored_engine.connect() as conn:
                extensions = {
                    row[0]
                    for row in conn.execute(
                        text(
                            "SELECT extname FROM pg_extension "
                            "WHERE extname IN ('postgis', 'pgrouting')"
                        )
                    )
                }
                assert extensions == {"postgis", "pgrouting"}
                assert (
                    str(conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one())
                    == src_alembic
                )
                assert (
                    int(
                        conn.execute(
                            text("SELECT revision FROM graph_metadata WHERE id = 1")
                        ).scalar_one()
                    )
                    == 7
                )

                counts = conn.execute(
                    text(
                        """
                        SELECT
                            (SELECT COUNT(*) FROM users) AS users,
                            (SELECT COUNT(*) FROM nodes) AS nodes,
                            (SELECT COUNT(*) FROM edges) AS edges,
                            (SELECT COUNT(*) FROM edge_ratings) AS edge_ratings,
                            (SELECT COUNT(*) FROM uploads) AS uploads,
                            (SELECT COUNT(*) FROM app_config) AS app_config
                        """
                    )
                ).mappings().one()
                assert dict(counts) == {
                    "users": 2,
                    "nodes": 3,
                    "edges": 2,
                    "edge_ratings": 2,
                    "uploads": 1,
                    "app_config": len(DEFAULT_APP_CONFIG),
                }

                # Execute live pgr_dijkstra shortest-path query on restored graph
                path_rows = conn.execute(
                    text(
                        """
                        SELECT seq, node, edge, cost, agg_cost
                        FROM pgr_dijkstra(
                            'SELECT id, source, target, length_m AS cost, '
                            'length_m AS reverse_cost FROM edges',
                            :start_node,
                            :end_node,
                            directed => false
                        )
                        ORDER BY seq
                        """
                    ),
                    {"start_node": start_node_id, "end_node": end_node_id},
                ).mappings().all()
                assert len(path_rows) == 3
                assert [int(r["node"]) for r in path_rows] == [
                    start_node_id,
                    path_rows[1]["node"],
                    end_node_id,
                ]
                assert float(path_rows[-1]["agg_cost"]) == pytest.approx(600.0)
        finally:
            restored_engine.dispose()
