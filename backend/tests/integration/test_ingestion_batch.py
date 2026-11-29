"""Real-PostGIS/pgRouting Testcontainers integration tests for T-014.

Independently verifies every T-014 acceptance criterion against a live PostgreSQL + PostGIS +
pgRouting database migrated via Alembic ``upgrade head`` (with native Procrastinate 3 schema):

- AC-43: ``POST /api/admin/imports`` 202 async start, duplicate active batch lock
  (``409 BATCH_IMPORT_ALREADY_RUNNING``) + concurrent race safety, ``require_admin`` 401/403.
- AC-44: Batch GPX + KML (``lon,lat`` axis order fixed to lat ~32.6, lon ~35.0), ``.twl`` /
  unsupported skipped (``SKIPPED``) without aborting valid files, source endpoints preserved
  after simplification, plus S3 cloud source end-to-end.
- AC-45 & AC-111: Batch success & early source-scan failure emails rendered in initiating
  admin's ``preferred_language`` (``he`` RTL vs ``en`` LTR), ``email_sent_at`` duplicate
  suppression.
- AC-57: New edges get upload ``overall_difficulty`` (batch gets ``1``); reused edges retain
  existing ``initial_difficulty`` and explicit ``edge_ratings`` untouched.
- AC-61: Async upload ingestion ``PENDING -> PROCESSING -> ACTIVE``, ``ele`` captured on new
  nodes, ``graph_metadata.revision`` incremented atomically.
- AC-63, AC-79, AC-80: Abandoned ``PROCESSING`` recovery, healthy heartbeat non-reclamation,
  universal ``active_attempt_id`` stale-worker fencing (``ACTIVE``/``REJECTED``/``RETRY``/
  ``TECHNICAL_FAILED``), ``TECHNICAL_FAILED`` operational alert hook (post-commit, zero PII).
- AC-64, AC-65, AC-77: Node snapping (radius boundary, deterministic tie-break, same-job node
  visibility, reverse unordered edge reuse, no self-loops, straight-line geometry matching
  ``length_m``), retry config snapshot immutability (``20/20`` kept on retry after DB config
  changes to ``10/10``), ``DEGENERATE_GEOMETRY`` rejection invoking ``on_upload_rejected`` hook.
- AC-89, AC-90: Interrupted 5-file batch recovery (2 completed not re-ingested, 3 remaining
  finish, exact ``batch_imports`` counts, decoupled email retry without re-ingesting), user
  upload priority > queued batch files.
- AC-99: Multi-user identical ``normalized_fingerprint``, 0-new-edge upload, re-ingestion under
  different ``NODE_SNAP_RADIUS_M`` -> distinct ``ingestion_runs`` and
  ``(edge_id, ingestion_run_id)`` provenance with zero PK collisions.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth import AuthSettings, CSRFMiddleware, auth_router, get_auth_settings
from app.configuration.models import (
    CONFIG_KEY_NODE_SNAP_RADIUS_M,
    CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.contracts.common import (
    BatchFileStatus,
    BatchImportSource,
    BatchImportStatus,
    ErrorCode,
    RejectionCode,
    UploadStatus,
    UserRole,
)
from app.contracts.protocols import StoredFileRef, TrackSource
from app.core.config import Settings
from app.core.models import (
    BatchFile,
    BatchImport,
    Edge,
    EdgeContribution,
    EdgeRating,
    IngestionRun,
    Node,
    Track,
    Upload,
    User,
    UserSession,
)
from app.domain.geo.geodesy import geodesic_distance_m
from app.domain.geo.models import SnappingConfig
from app.domain.geo.parser import compute_file_sha256, parse_gpx
from app.ingestion.config import get_ingestion_settings
from app.ingestion.router import get_track_source_factory
from app.ingestion.router import router as ingestion_router
from app.ingestion.service import (
    IngestionPipelineService,
    deliver_batch_import_email,
    start_batch_import,
    try_finalize_batch_import,
)
from app.ingestion.sources import (
    InMemoryTrackSource,
    LocalDirectoryTrackSource,
    S3TrackSource,
    TrackSourceError,
)
from app.integrations.mail.config import get_mail_settings
from app.integrations.mail.sender import InMemoryMailSender
from app.integrations.storage.errors import StorageError
from app.integrations.storage.local import LocalFileStorageAdapter
from app.integrations.storage.s3 import FakeS3Client
from app.main import create_app
from app.workers.app import (
    ALL_WORKER_QUEUES,
    WorkerSettings,
    enqueue_upload_ingestion,
    get_worker_settings,
    run_worker,
)
from app.workers.ingestion_jobs import (
    build_ingestion_worker_handlers,
    handle_ingest_batch_file,
    handle_ingest_upload,
    handle_reconcile_stalled_jobs,
    handle_send_batch_email,
)
from app.workers.lease import (
    LeaseHeartbeatThread,
    StaleAttemptError,
    TechnicalFailureAlert,
    claim_upload_attempt,
    mark_upload_rejected,
    record_upload_technical_failure,
)
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}


# ---------------------------------------------------------------------------
# GPX / KML builders
# ---------------------------------------------------------------------------


def _build_gpx(
    segments: list[list[tuple[float, float, float | None]]],
    *,
    name: str = "Test Track",
) -> bytes:
    seg_blocks: list[str] = []
    for seg in segments:
        pts: list[str] = []
        for lat, lon, ele in seg:
            ele_xml = f"<ele>{ele}</ele>" if ele is not None else ""
            pts.append(f'      <trkpt lat="{lat:.6f}" lon="{lon:.6f}">{ele_xml}</trkpt>')
        seg_blocks.append("    <trkseg>\n" + "\n".join(pts) + "\n    </trkseg>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="OnTrackQA">\n'
        f"  <trk><name>{name}</name>\n"
        + "\n".join(seg_blocks)
        + "\n  </trk>\n</gpx>\n"
    )
    return xml.encode("utf-8")


def _build_kml(
    points: list[tuple[float, float, float | None]],
    *,
    name: str = "Test KML Track",
) -> bytes:
    """Build KML using canonical KML ``lon,lat[,ele]`` coordinate order."""
    coord_lines: list[str] = []
    for lat, lon, ele in points:
        if ele is not None:
            coord_lines.append(f"{lon:.6f},{lat:.6f},{ele}")
        else:
            coord_lines.append(f"{lon:.6f},{lat:.6f}")
    coords_str = " ".join(coord_lines)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2">\n'
        "  <Document>\n"
        "    <Placemark>\n"
        f"      <name>{name}</name>\n"
        "      <LineString>\n"
        f"        <coordinates>{coords_str}</coordinates>\n"
        "      </LineString>\n"
        "    </Placemark>\n"
        "  </Document>\n"
        "</kml>\n"
    )
    return xml.encode("utf-8")


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_all_settings_caches() -> Generator[None, None, None]:
    get_auth_settings.cache_clear()
    get_worker_settings.cache_clear()
    get_ingestion_settings.cache_clear()
    get_mail_settings.cache_clear()
    yield
    get_auth_settings.cache_clear()
    get_worker_settings.cache_clear()
    get_ingestion_settings.cache_clear()
    get_mail_settings.cache_clear()


@pytest.fixture(scope="module")
def ingestion_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(ingestion_db_engine: Engine) -> sessionmaker[Session]:
    with ingestion_db_engine.begin() as conn:
        conn.execute(
            text(
                """
                TRUNCATE TABLE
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
        bind=ingestion_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


class _RecordingAlertHook:
    def __init__(self) -> None:
        self.alerts: list[TechnicalFailureAlert] = []

    def emit(self, alert: TechnicalFailureAlert) -> None:
        self.alerts.append(alert)


class _FlakyStorageAdapter:
    """Wraps a real LocalFileStorageAdapter with configurable transient read failures."""

    def __init__(self, inner: LocalFileStorageAdapter) -> None:
        self._inner = inner
        self.fail_reads_remaining: int = 0
        self.always_fail_reads: bool = False

    def put_durable(self, key: str, content: bytes) -> StoredFileRef:
        return self._inner.put_durable(key, content)

    def read_bytes(self, key: str) -> bytes:
        if self.always_fail_reads:
            raise StorageError(f"Simulated persistent storage failure for {key}")
        if self.fail_reads_remaining > 0:
            self.fail_reads_remaining -= 1
            raise StorageError(f"Simulated transient storage failure for {key}")
        return self._inner.read_bytes(key)

    def delete(self, key: str) -> None:
        self._inner.delete(key)

    def exists(self, key: str) -> bool:
        return self._inner.exists(key)


def _create_user(
    db: Session,
    *,
    username: str = "RiderOne",
    email: str = "rider1@example.com",
    user_type: str = UserRole.REGULAR.value,
    preferred_language: str = "he",
) -> User:
    user = User(
        username=username,
        email=email,
        first_name="Dana",
        last_name="Rider",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA",
        user_type=user_type,
        preferred_language=preferred_language,
    )
    db.add(user)
    db.flush()
    return user


def _create_pending_upload(
    db: Session,
    storage: LocalFileStorageAdapter | _FlakyStorageAdapter,
    *,
    user_id: int,
    gpx_bytes: bytes,
    filename: str = "trail.gpx",
    overall_difficulty: int = 2,
    status: str = UploadStatus.PENDING.value,
) -> Upload:
    parsed = parse_gpx(gpx_bytes)
    key = f"uploads/{uuid4().hex}/{filename}"
    storage.put_durable(key, gpx_bytes)
    upload = Upload(
        id=uuid4(),
        user_id=user_id,
        filename=filename,
        original_ref=key,
        file_sha256=compute_file_sha256(gpx_bytes),
        normalized_fingerprint=parsed.normalized_fingerprint,
        status=status,
        overall_difficulty=overall_difficulty,
        accepted_at=datetime.now(UTC),
    )
    db.add(upload)
    db.flush()
    return upload


def _set_app_config(db: Session, key: str, value: float | int) -> None:
    row = db.get(AppConfig, key)
    if row is None:
        db.add(AppConfig(key=key, value=value))
    else:
        row.value = value
    db.flush()


def _get_graph_revision(db: Session) -> int:
    return int(db.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one())


def _build_admin_test_app(
    database_url: str,
    *,
    track_source_factory: Callable[[BatchImportSource], TrackSource],
) -> FastAPI:
    settings = Settings(app_env="test", database_url=database_url, cookie_secure=False)
    auth_settings = AuthSettings()
    app = create_app(settings=settings)
    app.dependency_overrides[get_auth_settings] = lambda: auth_settings
    app.dependency_overrides[get_track_source_factory] = lambda: track_source_factory
    app.include_router(auth_router)
    app.include_router(ingestion_router)
    app.add_middleware(CSRFMiddleware, auth_settings=auth_settings)
    return app


def _register_and_login(
    client: TestClient,
    db_session_factory: sessionmaker[Session],
    *,
    username: str,
    email: str,
    password: str = "Trail1@Pass",
    role: str = UserRole.REGULAR.value,
    preferred_language: str = "he",
) -> int:
    reg = client.post(
        "/api/auth/register",
        json={
            "first_name": "Test",
            "last_name": "User",
            "email": email,
            "username": username,
            "password": password,
            "preferred_language": preferred_language,
        },
        headers=SAME_ORIGIN_HEADERS,
    )
    assert reg.status_code == 201, reg.text
    user_id = int(reg.json()["user_id"])

    if role != UserRole.REGULAR.value:
        with db_session_factory() as db, db.begin():
            user = db.get(User, user_id)
            assert user is not None
            user.user_type = role

    login = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert login.status_code == 200, login.text
    return user_id


# ---------------------------------------------------------------------------
# AC-43: POST /api/admin/imports, RBAC 401/403, 409 duplicate active batch lock
# ---------------------------------------------------------------------------


def test_ac43_admin_imports_rbac_async_start_and_duplicate_lock(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    gpx = _build_gpx([[(32.6000, 35.0000, 100.0), (32.6010, 35.0000, 110.0)]])
    mem_source = InMemoryTrackSource({"route_a.gpx": gpx, "route_b.gpx": gpx})
    app = _build_admin_test_app(postgres_db_url, track_source_factory=lambda _src: mem_source)

    with TestClient(app, base_url="http://testserver") as client:
        # Unauthenticated -> 401
        r_unauth = client.post(
            "/api/admin/imports",
            json={"source": "server"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_unauth.status_code == 401

        # Regular user -> 403
        _register_and_login(
            client,
            db_session_factory,
            username="RegularRider",
            email="regular@example.com",
            role=UserRole.REGULAR.value,
        )
        r_regular = client.post(
            "/api/admin/imports",
            json={"source": "server"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_regular.status_code == 403
        assert r_regular.json()["code"] == ErrorCode.FORBIDDEN.value

        # Admin user -> 202 Accepted
        _register_and_login(
            client,
            db_session_factory,
            username="SystemAdmin",
            email="admin@example.com",
            role=UserRole.SYSTEM.value,
        )

        # Invalid source -> 422
        r_invalid = client.post(
            "/api/admin/imports",
            json={"source": "ftp"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_invalid.status_code == 422

        r_start = client.post(
            "/api/admin/imports",
            json={"source": "server"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_start.status_code == 202, r_start.text
        body = r_start.json()
        batch_id = UUID(body["batch_id"])
        assert body["source"] == "server"
        assert body["status"] == BatchImportStatus.QUEUED.value
        assert body["total_files"] == 2
        assert body["imported_count"] == 0
        assert body["skipped_count"] == 0
        assert body["failed_count"] == 0
        assert body["finished_at"] is None

        # Verify durable batch_files & Procrastinate jobs created atomically
        with db_session_factory() as db:
            bf_count = db.execute(
                select(BatchFile).where(BatchFile.batch_id == batch_id)
            ).scalars().all()
            assert len(bf_count) == 2
            job_count = int(
                db.execute(
                    text(
                        "SELECT COUNT(*) FROM procrastinate_jobs "
                        "WHERE queue_name = 'batch_files' AND status = 'todo'"
                    )
                ).scalar_one()
            )
            assert job_count == 2

        # Duplicate start while QUEUED -> 409 BATCH_IMPORT_ALREADY_RUNNING
        r_dup_queued = client.post(
            "/api/admin/imports",
            json={"source": "server"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_dup_queued.status_code == 409
        assert r_dup_queued.json()["code"] == ErrorCode.BATCH_IMPORT_ALREADY_RUNNING.value

        # Transition active batch to RUNNING -> duplicate start STILL 409
        with db_session_factory() as db, db.begin():
            b_row = db.get(BatchImport, batch_id)
            assert b_row is not None
            b_row.status = BatchImportStatus.RUNNING.value

        r_dup_running = client.post(
            "/api/admin/imports",
            json={"source": "cloud"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_dup_running.status_code == 409
        assert r_dup_running.json()["code"] == ErrorCode.BATCH_IMPORT_ALREADY_RUNNING.value

        # Once batch reaches terminal status, concurrent starts serialize cleanly (1x 202, 1x 409)
        with db_session_factory() as db, db.begin():
            b_row = db.get(BatchImport, batch_id)
            assert b_row is not None
            b_row.status = BatchImportStatus.COMPLETED.value
            b_row.finished_at = datetime.now(UTC)

        barrier = threading.Barrier(2)

        def _race_post() -> int:
            barrier.wait(timeout=5.0)
            resp = client.post(
                "/api/admin/imports",
                json={"source": "server"},
                headers=SAME_ORIGIN_HEADERS,
            )
            return resp.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_race_post)
            f2 = pool.submit(_race_post)
            statuses = sorted([f1.result(timeout=15.0), f2.result(timeout=15.0)])
        assert statuses == [202, 409]


# ---------------------------------------------------------------------------
# AC-44: Batch GPX + KML (lon,lat fixed), .twl skipped, endpoints preserved, S3
# ---------------------------------------------------------------------------


def test_ac44_batch_gpx_kml_twl_skip_endpoints_and_s3_source(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    # Prepare local tracks directory with valid GPX, valid KML (lon,lat), .twl, .txt, corrupt GPX
    tracks_dir = tmp_path / "server_tracks"
    tracks_dir.mkdir()

    # GPX with intermediate points dropped by 20m reduction while source endpoints are preserved
    # (end point is >20m from last retained intermediate so it forms its own snapped endpoint node)
    gpx_start = (32.600000, 35.000000, 210.0)
    gpx_end = (32.600750, 35.000000, 235.0)
    gpx_bytes = _build_gpx(
        [
            [
                gpx_start,
                (32.600045, 35.000000, 211.0),  # ~5m from start -> dropped by 20m reduction
                (32.600500, 35.000000, 222.0),  # ~55m -> kept
                (32.600545, 35.000000, 224.0),  # ~5m from prev -> dropped by 20m reduction
                gpx_end,  # ~27.7m from 32.600500 -> preserved as distinct endpoint node
            ]
        ],
        name="Carmel GPX",
    )
    (tracks_dir / "01_carmel.gpx").write_bytes(gpx_bytes)

    # KML in canonical lon,lat order around Israel (lat ~32.62, lon ~35.02)
    kml_start = (32.620000, 35.020000, 300.0)
    kml_end = (32.621200, 35.020800, 340.0)
    kml_bytes = _build_kml(
        [
            kml_start,
            (32.620040, 35.020020, 301.0),
            (32.620600, 35.020400, 320.0),
            kml_end,
        ],
        name="Galilee KML",
    )
    (tracks_dir / "02_galilee.kml").write_bytes(kml_bytes)
    (tracks_dir / "03_legacy.twl").write_bytes(b"TWL binary placeholder")
    (tracks_dir / "04_notes.txt").write_bytes(b"readme")
    (tracks_dir / "05_broken.gpx").write_bytes(b"<gpx><trk><broken")

    mail_sender = InMemoryMailSender()
    local_source = LocalDirectoryTrackSource(tracks_dir)
    storage = LocalFileStorageAdapter(tmp_path / "uploads_store")

    with db_session_factory() as db, db.begin():
        admin = _create_user(
            db,
            username="BatchAdmin",
            email="batch.admin@example.com",
            user_type=UserRole.SYSTEM.value,
            preferred_language="he",
        )
        start_resp = start_batch_import(
            db,
            initiated_by=int(admin.id),
            source="server",
            track_source_or_factory=local_source,
        )
        batch_id = start_resp.batch_id

    core_settings = Settings(app_env="test", database_url=postgres_db_url)
    handlers = build_ingestion_worker_handlers(
        storage=storage,
        track_source_factory=lambda _src: local_source,
        mail_sender=mail_sender,
        core_settings=core_settings,
    )
    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=handlers,
    )

    with db_session_factory() as db:
        batch = db.get(BatchImport, batch_id)
        assert batch is not None
        assert batch.status == BatchImportStatus.COMPLETED_WITH_ERRORS.value
        assert batch.total_files == 5
        assert batch.imported_count == 2
        assert batch.skipped_count == 2
        assert batch.failed_count == 1
        assert batch.finished_at is not None
        assert batch.email_sent_at is not None

        files_by_ref = {
            bf.source_ref: bf
            for bf in db.execute(
                select(BatchFile).where(BatchFile.batch_id == batch_id)
            ).scalars()
        }
        assert files_by_ref["01_carmel.gpx"].status == BatchFileStatus.COMPLETED.value
        assert files_by_ref["02_galilee.kml"].status == BatchFileStatus.COMPLETED.value
        assert files_by_ref["03_legacy.twl"].status == BatchFileStatus.SKIPPED.value
        assert files_by_ref["04_notes.txt"].status == BatchFileStatus.SKIPPED.value
        assert files_by_ref["05_broken.gpx"].status == BatchFileStatus.FAILED.value

        # Verify KML axis order (lat ~32.62, lon ~35.02) and preserved source endpoints in PostGIS
        node_coords = db.execute(
            text("SELECT ST_Y(geom) AS lat, ST_X(geom) AS lon, ele FROM nodes ORDER BY id ASC")
        ).mappings().all()
        assert len(node_coords) >= 4
        # Every stored node must lie in northern Israel lat ~32.6, lon ~35.0 (never swapped!)
        for nc in node_coords:
            assert 32.59 <= float(nc["lat"]) <= 32.63
            assert 34.99 <= float(nc["lon"]) <= 35.03

        def _has_node_near(lat: float, lon: float, tol_m: float = 1.0) -> bool:
            return any(
                geodesic_distance_m(float(nc["lat"]), float(nc["lon"]), lat, lon) <= tol_m
                for nc in node_coords
            )

        # Endpoints preserved after simplification for both GPX and KML
        assert _has_node_near(gpx_start[0], gpx_start[1])
        assert _has_node_near(gpx_end[0], gpx_end[1])
        assert _has_node_near(kml_start[0], kml_start[1])
        assert _has_node_near(kml_end[0], kml_end[1])

    # Also verify cloud S3TrackSource end-to-end with FakeS3Client
    fake_s3 = FakeS3Client()
    cloud_kml = _build_kml([(32.6300, 35.0300, 180.0), (32.6310, 35.0300, 190.0)], name="Cloud KML")
    fake_s3.put_object(Bucket="ontrack-seed", Key="seed/cloud_track.kml", Body=cloud_kml)
    fake_s3.put_object(Bucket="ontrack-seed", Key="seed/ignore.twl", Body=b"twl")
    s3_source = S3TrackSource(fake_s3, bucket="ontrack-seed", prefix="seed")

    with db_session_factory() as db, db.begin():
        admin_row = db.execute(select(User).where(User.username == "BatchAdmin")).scalar_one()
        cloud_start = start_batch_import(
            db,
            initiated_by=int(admin_row.id),
            source="cloud",
            track_source_or_factory=s3_source,
        )
        cloud_batch_id = cloud_start.batch_id

    cloud_handlers = build_ingestion_worker_handlers(
        storage=storage,
        track_source_factory=lambda _src: s3_source,
        mail_sender=mail_sender,
        core_settings=core_settings,
    )
    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=cloud_handlers,
    )

    with db_session_factory() as db:
        cb = db.get(BatchImport, cloud_batch_id)
        assert cb is not None
        assert cb.status == BatchImportStatus.COMPLETED.value
        assert cb.total_files == 2
        assert cb.imported_count == 1
        assert cb.skipped_count == 1
        assert cb.failed_count == 0


# ---------------------------------------------------------------------------
# AC-45 & AC-111: Localized emails (he RTL vs en LTR), scan failure, dedup
# ---------------------------------------------------------------------------


def test_ac45_ac111_localized_batch_emails_scan_failure_and_duplicate_suppression(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    gpx = _build_gpx([[(32.6000, 35.0000, 100.0), (32.6010, 35.0000, 120.0)]])
    mail_sender = InMemoryMailSender()
    storage = LocalFileStorageAdapter(tmp_path / "store")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    # 1. Hebrew admin (RTL) successful batch
    he_source = InMemoryTrackSource({"a.gpx": gpx})
    with db_session_factory() as db, db.begin():
        he_admin = _create_user(
            db,
            username="HebrewAdmin",
            email="he.admin@example.com",
            user_type=UserRole.SYSTEM.value,
            preferred_language="he",
        )
        en_admin = _create_user(
            db,
            username="EnglishAdmin",
            email="en.admin@example.com",
            user_type=UserRole.SYSTEM.value,
            preferred_language="en",
        )
        he_batch = start_batch_import(
            db,
            initiated_by=int(he_admin.id),
            source="server",
            track_source_or_factory=he_source,
        )

    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=build_ingestion_worker_handlers(
            storage=storage,
            track_source_factory=lambda _s: he_source,
            mail_sender=mail_sender,
            core_settings=core_settings,
        ),
    )

    assert len(mail_sender.sent_payloads) == 1
    he_payload = mail_sender.sent_payloads[0]
    assert he_payload.to_email == "he.admin@example.com"
    assert he_payload.language == "he"
    assert 'lang="he" dir="rtl"' in he_payload.html_body
    assert "ייבוא מסלולים אצווה הושלם" in he_payload.subject

    # Duplicate suppression via email_sent_at
    dup_outcome = handle_send_batch_email(
        db_session_factory,
        he_batch.batch_id,
        mail_sender=mail_sender,
        core_settings=core_settings,
    )
    assert dup_outcome.sent is False
    assert dup_outcome.skipped_already_sent is True
    assert len(mail_sender.sent_payloads) == 1

    # 2. English admin (LTR) early source-scan failure -> FAILED + localized failure email
    failing_source = InMemoryTrackSource()
    failing_source.fail_list_with = TrackSourceError("S3 bucket unreachable")
    with db_session_factory() as db, db.begin():
        en_fail_batch = start_batch_import(
            db,
            initiated_by=int(en_admin.id),
            source="cloud",
            track_source_or_factory=failing_source,
        )
        assert en_fail_batch.status == BatchImportStatus.FAILED
        assert en_fail_batch.total_files == 0
        assert en_fail_batch.finished_at is not None

    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=build_ingestion_worker_handlers(
            storage=storage,
            track_source_factory=lambda _s: failing_source,
            mail_sender=mail_sender,
            core_settings=core_settings,
        ),
    )

    assert len(mail_sender.sent_payloads) == 2
    en_fail_payload = mail_sender.sent_payloads[1]
    assert en_fail_payload.to_email == "en.admin@example.com"
    assert en_fail_payload.language == "en"
    assert 'lang="en" dir="ltr"' in en_fail_payload.html_body
    assert "Batch Track Import Failed" in en_fail_payload.subject
    assert "Scanning the track source failed" in en_fail_payload.text_body

    # 3. Hebrew admin early source-scan failure -> Hebrew RTL failure email
    with db_session_factory() as db, db.begin():
        he_fail_batch = start_batch_import(
            db,
            initiated_by=int(he_admin.id),
            source="server",
            track_source_or_factory=failing_source,
        )
        assert he_fail_batch.status == BatchImportStatus.FAILED

    res = deliver_batch_import_email(
        db_session_factory,
        he_fail_batch.batch_id,
        mail_sender=mail_sender,
    )
    assert res.sent is True
    assert res.language == "he"
    assert len(mail_sender.sent_payloads) == 3
    assert 'lang="he" dir="rtl"' in mail_sender.sent_payloads[2].html_body
    assert "נכשל" in mail_sender.sent_payloads[2].subject


# ---------------------------------------------------------------------------
# AC-57 & AC-61: Difficulty assignment, reused edge preservation, ele & revision
# ---------------------------------------------------------------------------


def test_ac57_ac61_upload_lifecycle_ele_revision_and_difficulty_preservation(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "store")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    # Track 1: A -> B with explicit elevation on A and None on B, overall_difficulty = 3
    pt_a = (32.600000, 35.000000, 245.5)
    pt_b = (32.601000, 35.000000, None)
    pt_c = (32.602000, 35.000000, 312.25)
    pt_d = (32.603000, 35.000000, 350.0)

    gpx_1 = _build_gpx([[pt_a, pt_b]], name="Hard Trail")
    gpx_2 = _build_gpx([[pt_a, pt_b, pt_c]], name="Easy Extension")
    gpx_batch = _build_gpx([[pt_b, pt_c, pt_d]], name="Batch Extension")

    with db_session_factory() as db, db.begin():
        u1 = _create_user(db, username="RiderA", email="a@example.com")
        u2 = _create_user(db, username="RiderB", email="b@example.com")
        admin = _create_user(
            db,
            username="AdminDiff",
            email="admindiff@example.com",
            user_type=UserRole.SYSTEM.value,
        )
        upload_1 = _create_pending_upload(
            db,
            storage,
            user_id=int(u1.id),
            gpx_bytes=gpx_1,
            filename="hard.gpx",
            overall_difficulty=3,
        )
        enqueue_upload_ingestion(db, upload_1.id)
        rev0 = _get_graph_revision(db)
        assert rev0 == 0

    handlers = build_ingestion_worker_handlers(
        storage=storage,
        track_source_factory=lambda _s: InMemoryTrackSource({"batch_ext.gpx": gpx_batch}),
        mail_sender=InMemoryMailSender(),
        core_settings=core_settings,
    )
    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=handlers,
    )

    with db_session_factory() as db, db.begin():
        refreshed_u1 = db.get(Upload, upload_1.id)
        assert refreshed_u1 is not None
        assert refreshed_u1.status == UploadStatus.ACTIVE.value
        assert refreshed_u1.active_attempt_id is None
        assert refreshed_u1.processed_at is not None
        assert refreshed_u1.track_id is not None

        assert _get_graph_revision(db) == 1
        run_1 = db.execute(
            select(IngestionRun).where(IngestionRun.upload_id == upload_1.id)
        ).scalar_one()
        assert run_1.graph_revision_before == 0
        assert run_1.completed_at is not None

        # Verify ele captured on A (245.5) and NULL on B
        nodes = db.execute(select(Node).order_by(Node.id.asc())).scalars().all()
        assert len(nodes) == 2
        eles = [n.ele for n in nodes]
        assert any(e is not None and abs(e - 245.5) < 0.01 for e in eles)
        assert any(e is None for e in eles)

        # Edge A-B gets initial_difficulty = 3
        edge_ab = db.execute(select(Edge)).scalar_one()
        assert edge_ab.initial_difficulty == 3
        edge_ab_id = int(edge_ab.id)

        # Insert an explicit EdgeRating on A-B and verify it remains untouched after reuse
        rating = EdgeRating(edge_id=edge_ab_id, user_id=int(u2.id), difficulty=2)
        db.add(rating)
        db.flush()

        # Enqueue Upload 2 (overall_difficulty=2, reuses A-B + creates B-C)
        upload_2 = _create_pending_upload(
            db,
            storage,
            user_id=int(u2.id),
            gpx_bytes=gpx_2,
            filename="ext.gpx",
            overall_difficulty=2,
        )
        enqueue_upload_ingestion(db, upload_2.id)

    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=handlers,
    )

    with db_session_factory() as db, db.begin():
        assert _get_graph_revision(db) == 2
        # Now run a batch import reusing B-C and creating C-D (batch default difficulty = 1)
        batch_source = InMemoryTrackSource({"batch_ext.gpx": gpx_batch})
        start_batch_import(
            db,
            initiated_by=int(admin.id),
            source="server",
            track_source_or_factory=batch_source,
        )

    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=handlers,
    )

    with db_session_factory() as db:
        assert _get_graph_revision(db) == 3
        all_edges = db.execute(select(Edge).order_by(Edge.id.asc())).scalars().all()
        assert len(all_edges) == 3
        # Edge 1 (A-B): created by Upload 1 (diff 3) -> retained 3 despite Upload 2 (diff 2)
        assert all_edges[0].id == edge_ab_id
        assert all_edges[0].initial_difficulty == 3
        # Edge 2 (B-C): created by Upload 2 (diff 2) -> retained 2 despite Batch (diff 1)
        assert all_edges[1].initial_difficulty == 2
        # Edge 3 (C-D): created by Batch -> gets default difficulty 1
        assert all_edges[2].initial_difficulty == 1

        # Explicit edge_ratings row on edge_ab untouched
        ratings = db.execute(
            select(EdgeRating).where(EdgeRating.edge_id == edge_ab_id)
        ).scalars().all()
        assert len(ratings) == 1
        assert ratings[0].difficulty == 2


# ---------------------------------------------------------------------------
# AC-64 & AC-65: Snapping radius, tie-break, same-job visibility, reverse reuse,
#                no self-loops, 2-point straight geometry == geodesic length_m
# ---------------------------------------------------------------------------


def test_ac64_ac65_snapping_invariants_and_geometry_accuracy(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "store")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)
    service = IngestionPipelineService(
        session_factory=db_session_factory,
        storage=storage,
        core_settings=core_settings,
    )
    cfg = SnappingConfig(point_simplification_distance_m=20.0, node_snap_radius_m=20.0)

    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="SnapRider", email="snap@example.com")

        # 1. Seed two equidistant nodes east/west of (32.600000, 35.000000) within 20m (~9.4m each)
        #    Node 1 (lower ID) is at lon 34.999900; Node 2 (higher ID) is at lon 35.000100.
        n1_id = int(
            db.execute(
                text(
                    "INSERT INTO nodes (geom, ele) "
                    "VALUES (ST_SetSRID(ST_MakePoint(34.999900, 32.600000), 4326), 100.0) "
                    "RETURNING id"
                )
            ).scalar_one()
        )
        n2_id = int(
            db.execute(
                text(
                    "INSERT INTO nodes (geom, ele) "
                    "VALUES (ST_SetSRID(ST_MakePoint(35.000100, 32.600000), 4326), 105.0) "
                    "RETURNING id"
                )
            ).scalar_one()
        )
        assert n1_id < n2_id

        # Track 1 tests:
        # - Pt 0: midpoint (32.600000, 35.000000) -> equidistant to n1 & n2 -> picks n1_id.
        # - Pt 1: (32.600000, 34.999750) is ~23.5m from Pt 0 (kept by 20m reduction) and
        #   ~14.1m from n1 (<20m snap radius, snaps to n1) -> SELF-LOOP (n1 -> n1) skipped.
        # - Pt 2: (32.601000, 34.999900) ~111m north -> creates new node N_north.
        # - Pt 3: (32.601000, 35.001000) ~103m east -> creates new node N_ne.
        # - Pt 4: (32.601050, 34.999900) ~5.5m north of Pt 2 (N_north from SAME job) ->
        #   snaps to N_north (same-job node visibility) and reuses N_north-N_ne in reverse!
        # - Pt 5: (32.601300, 34.999900) ~33m north of N_north (>20m) -> creates new node.
        gpx_complex = _build_gpx(
            [
                [
                    (32.600000, 35.000000, 100.0),
                    (32.600000, 34.999750, 100.0),
                    (32.601000, 34.999900, 120.0),
                    (32.601000, 35.001000, 130.0),
                    (32.601050, 34.999900, 121.0),
                    (32.601300, 34.999900, 125.0),
                ]
            ]
        )
        u_complex = _create_pending_upload(
            db, storage, user_id=int(user.id), gpx_bytes=gpx_complex, filename="complex.gpx"
        )
        claim1 = claim_upload_attempt(db, u_complex.id)
        assert claim1.claimed and claim1.attempt_id is not None

    res1 = service.ingest_upload(u_complex.id, claim1.attempt_id, config_snapshot=cfg)
    # Deterministic tie-break picked lower id n1_id for Pt 0
    assert res1.snapped_segments[0][0] == n1_id
    # Pt 1 snapped to n1_id too -> 1 self-loop skipped
    assert res1.snapped_segments[0][1] == n1_id
    assert res1.self_loops_skipped == 1
    # Same-job node visibility: Pt 4 snapped back to Pt 2's newly created node
    n_north_id = res1.snapped_segments[0][2]
    assert res1.snapped_segments[0][4] == n_north_id
    # Boundary outside 20m (~33m): Pt 5 created a distinct new node
    n_far_id = res1.snapped_segments[0][5]
    assert n_far_id != n_north_id
    assert res1.nodes_created == 3  # N_north, N_ne, N_far
    # Edges: (n1, N_north) new, (N_north, N_ne) new, (N_ne, N_north) reused, (N_north, N_far) new
    assert res1.edges_created == 3
    assert res1.edges_reused == 1

    # 2. Second upload traversing (N_far -> N_north -> n1) in exact reverse order
    gpx_reverse = _build_gpx(
        [
            [
                (32.601300, 34.999900, 125.0),
                (32.601000, 34.999900, 120.0),
                (32.600000, 34.999900, 100.0),
            ]
        ]
    )
    with db_session_factory() as db, db.begin():
        u_rev = _create_pending_upload(
            db, storage, user_id=int(user.id), gpx_bytes=gpx_reverse, filename="reverse.gpx"
        )
        claim2 = claim_upload_attempt(db, u_rev.id)
        assert claim2.claimed and claim2.attempt_id is not None

    res2 = service.ingest_upload(u_rev.id, claim2.attempt_id, config_snapshot=cfg)
    assert res2.edges_created == 0
    assert res2.edges_reused == 2

    # 3. Verify straight-line 2-point geometry, no self-loops, and exact geodesic length_m in DB
    with db_session_factory() as db:
        edge_checks = db.execute(
            text(
                """
                SELECT
                    e.id,
                    e.source,
                    e.target,
                    e.length_m,
                    ST_NPoints(e.geom) AS npts,
                    ST_Equals(ST_StartPoint(e.geom), ns.geom) AS start_ok,
                    ST_Equals(ST_EndPoint(e.geom), nt.geom) AS end_ok,
                    ST_Length(e.geom::geography) AS actual_geog_len
                FROM edges e
                JOIN nodes ns ON ns.id = e.source
                JOIN nodes nt ON nt.id = e.target
                """
            )
        ).mappings().all()
        assert len(edge_checks) == 3
        for ec in edge_checks:
            assert ec["source"] != ec["target"]
            assert int(ec["npts"]) == 2
            assert bool(ec["start_ok"]) is True
            assert bool(ec["end_ok"]) is True
            assert abs(float(ec["length_m"]) - float(ec["actual_geog_len"])) < 0.05


# ---------------------------------------------------------------------------
# AC-77: Retry config snapshot immutability (20/20 kept after DB -> 10/10)
#        & DEGENERATE_GEOMETRY rejection calling on_upload_rejected hook
# ---------------------------------------------------------------------------


def test_ac77_retry_config_snapshot_immutability_and_degenerate_rejection_hook(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    inner_storage = LocalFileStorageAdapter(tmp_path / "store")
    flaky_storage = _FlakyStorageAdapter(inner_storage)
    core_settings = Settings(app_env="test", database_url=postgres_db_url)
    worker_settings = WorkerSettings(worker_retry_backoff_base_s=0.0)

    # Seed an existing node at (32.600000, 35.000000).
    # Track starts ~15m north (32.600135, 35.000000):
    # - Under 20m snap radius: snaps to existing node (reuses it!).
    # - Under 10m snap radius: would NOT snap (would create a new node!).
    gpx_15m = _build_gpx(
        [
            [
                (32.600135, 35.000000, 100.0),
                (32.601000, 35.000000, 120.0),
            ]
        ]
    )

    with db_session_factory() as db, db.begin():
        _set_app_config(db, CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M, 20.0)
        _set_app_config(db, CONFIG_KEY_NODE_SNAP_RADIUS_M, 20.0)
        seed_node_id = int(
            db.execute(
                text(
                    "INSERT INTO nodes (geom, ele) "
                    "VALUES (ST_SetSRID(ST_MakePoint(35.000000, 32.600000), 4326), 99.0) "
                    "RETURNING id"
                )
            ).scalar_one()
        )
        user = _create_user(db, username="SnapshotRider", email="snap2@example.com")
        upload = _create_pending_upload(
            db, flaky_storage, user_id=int(user.id), gpx_bytes=gpx_15m, filename="retry_cfg.gpx"
        )

    # Attempt 1: fail storage read AFTER config snapshot (20/20) is persisted
    flaky_storage.fail_reads_remaining = 1
    out1 = handle_ingest_upload(
        db_session_factory,
        upload.id,
        storage=flaky_storage,
        core_settings=core_settings,
        worker_settings=worker_settings,
    )
    assert out1.claimed is True
    assert out1.status == UploadStatus.RETRY.value
    assert out1.retry_scheduled is True

    # Change live DB app_config to 10/10 BEFORE Attempt 2!
    with db_session_factory() as db, db.begin():
        u_mid = db.get(Upload, upload.id)
        assert u_mid is not None
        assert u_mid.ingestion_config_snapshot == {
            "node_snap_radius_m": 20.0,
            "point_simplification_distance_m": 20.0,
        }
        _set_app_config(db, CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M, 10.0)
        _set_app_config(db, CONFIG_KEY_NODE_SNAP_RADIUS_M, 10.0)

    # Attempt 2: succeeds and MUST honor persisted 20/20 snapshot, NOT 10/10
    out2 = handle_ingest_upload(
        db_session_factory,
        upload.id,
        storage=flaky_storage,
        core_settings=core_settings,
        worker_settings=worker_settings,
    )
    assert out2.status == UploadStatus.ACTIVE.value
    assert out2.ingestion_result is not None
    # Because 20m snapshot was preserved, start point (~15m away) snapped to seed_node_id!
    assert out2.ingestion_result.snapped_segments[0][0] == seed_node_id
    assert out2.ingestion_result.nodes_reused == 1

    with db_session_factory() as db:
        run_row = db.execute(
            select(IngestionRun).where(IngestionRun.upload_id == upload.id)
        ).scalar_one()
        assert run_row.config_snapshot == {
            "node_snap_radius_m": 20.0,
            "point_simplification_distance_m": 20.0,
        }

    # --- DEGENERATE_GEOMETRY rejection + on_upload_rejected hook ---
    # Two points ~5m apart under 10m snap radius collapse to one node (zero usable edges)
    gpx_degenerate = _build_gpx(
        [
            [
                (32.650000, 35.050000, 100.0),
                (32.650040, 35.050000, 100.5),
            ]
        ]
    )
    hook_calls: list[tuple[int, UUID]] = []

    def _on_rejected(session: Session, uid: int, up_id: UUID) -> None:
        hook_calls.append((uid, up_id))
        # Simulate grace write on user's active session inside the same fenced transaction
        session.execute(
            text(
                "UPDATE sessions SET grace_until = now() + interval '24 hours' "
                "WHERE user_id = :uid AND revoked_at IS NULL"
            ),
            {"uid": uid},
        )

    with db_session_factory() as db, db.begin():
        user_row = db.execute(select(User).where(User.username == "SnapshotRider")).scalar_one()
        now = datetime.now(UTC)
        sess = UserSession(
            token_hash=f"tok_{uuid4().hex}",
            session_id=uuid4(),
            user_id=int(user_row.id),
            created_at=now,
            expires_at=now + timedelta(hours=8),
        )
        db.add(sess)
        deg_upload = _create_pending_upload(
            db,
            inner_storage,
            user_id=int(user_row.id),
            gpx_bytes=gpx_degenerate,
            filename="degenerate.gpx",
        )
        rev_before = _get_graph_revision(db)
        nodes_before = int(db.execute(text("SELECT COUNT(*) FROM nodes")).scalar_one())

    deg_outcome = handle_ingest_upload(
        db_session_factory,
        deg_upload.id,
        storage=inner_storage,
        on_upload_rejected=_on_rejected,
        core_settings=core_settings,
    )
    assert deg_outcome.status == UploadStatus.REJECTED.value
    assert deg_outcome.error_category == RejectionCode.DEGENERATE_GEOMETRY.value
    assert hook_calls == [(int(user_row.id), deg_upload.id)]

    with db_session_factory() as db:
        u_deg = db.get(Upload, deg_upload.id)
        assert u_deg is not None
        assert u_deg.status == UploadStatus.REJECTED.value
        assert u_deg.rejection_code == RejectionCode.DEGENERATE_GEOMETRY.value
        assert u_deg.active_attempt_id is None
        assert u_deg.processed_at is not None
        # Zero graph mutations committed!
        assert _get_graph_revision(db) == rev_before
        assert int(db.execute(text("SELECT COUNT(*) FROM nodes")).scalar_one()) == nodes_before
        # Hook side effect committed atomically with REJECTED transition
        refreshed_sess = db.execute(
            select(UserSession).where(UserSession.user_id == int(user_row.id))
        ).scalar_one()
        assert refreshed_sess.grace_until is not None


# ---------------------------------------------------------------------------
# AC-63, AC-79, AC-80: Crash recovery, healthy heartbeat non-reclamation,
#                      universal fencing, TECHNICAL_FAILED alert hook
# ---------------------------------------------------------------------------


def test_ac63_ac79_ac80_crash_recovery_heartbeat_fencing_and_alert_hook(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    inner_storage = LocalFileStorageAdapter(tmp_path / "store")
    flaky_storage = _FlakyStorageAdapter(inner_storage)
    core_settings = Settings(app_env="test", database_url=postgres_db_url)
    worker_settings = WorkerSettings(worker_retry_backoff_base_s=0.0)
    alert_hook = _RecordingAlertHook()

    gpx_abandoned = _build_gpx([[(32.6100, 35.0100, 100.0), (32.6110, 35.0100, 110.0)]])
    gpx_healthy = _build_gpx([[(32.6120, 35.0120, 105.0), (32.6130, 35.0120, 115.0)]])
    gpx_deg = _build_gpx([[(32.6150, 35.0150, 100.0), (32.61503, 35.0150, 100.0)]])

    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="FenceRider", email="fence@example.com")
        now = datetime.now(UTC)
        sess = UserSession(
            token_hash=f"fence_tok_{uuid4().hex}",
            session_id=uuid4(),
            user_id=int(user.id),
            created_at=now,
            expires_at=now + timedelta(hours=8),
        )
        db.add(sess)

        # 1. Abandoned PROCESSING upload (expired lease)
        abandoned = _create_pending_upload(
            db,
            inner_storage,
            user_id=int(user.id),
            gpx_bytes=gpx_abandoned,
            filename="abandoned.gpx",
        )
        abandoned_claim = claim_upload_attempt(db, abandoned.id, lease_duration_s=1.0)
        assert abandoned_claim.attempt_id is not None
        db.execute(
            text(
                "UPDATE uploads SET lease_expires_at = now() - interval '60 seconds' "
                "WHERE id = :id"
            ),
            {"id": abandoned.id},
        )

        # 2. Healthy long-running upload (old processing_started_at, renewed by heartbeat)
        healthy = _create_pending_upload(
            db,
            inner_storage,
            user_id=int(user.id),
            gpx_bytes=gpx_healthy,
            filename="healthy.gpx",
        )
        healthy_claim = claim_upload_attempt(db, healthy.id, lease_duration_s=10.0)
        assert healthy_claim.attempt_id is not None
        db.execute(
            text(
                "UPDATE uploads SET processing_started_at = now() - interval '1 hour' "
                "WHERE id = :id"
            ),
            {"id": healthy.id},
        )

    # Keep healthy upload renewed via real LeaseHeartbeatThread while running reconciler
    with LeaseHeartbeatThread(
        db_session_factory,
        entity_type="upload",
        entity_id=healthy.id,
        attempt_id=healthy_claim.attempt_id,
        lease_duration_s=5.0,
        heartbeat_interval_s=0.1,
    ) as hb:
        deadline = time.monotonic() + 3.0
        while hb.renewals_succeeded < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert hb.renewals_succeeded >= 1

        rec = handle_reconcile_stalled_jobs(db_session_factory, alert_hook=alert_hook)
        assert abandoned.id in rec.reclaimed_upload_ids
        assert healthy.id not in rec.reclaimed_upload_ids
        assert rec.skipped_healthy_uploads >= 1

    # Reclaimed abandoned upload recovers to ACTIVE via worker
    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=build_ingestion_worker_handlers(
            storage=inner_storage,
            mail_sender=InMemoryMailSender(),
            core_settings=core_settings,
            worker_settings=worker_settings,
        ),
    )
    with db_session_factory() as db:
        u_ab = db.get(Upload, abandoned.id)
        assert u_ab is not None
        assert u_ab.status == UploadStatus.ACTIVE.value
        assert u_ab.attempt_count == 2

    # 3. Universal active_attempt_id fencing (ACTIVE, REJECTED, RETRY, TECHNICAL_FAILED)
    stale_attempt_id = uuid4()
    service = IngestionPipelineService(
        session_factory=db_session_factory,
        storage=inner_storage,
        core_settings=core_settings,
    )
    cfg = SnappingConfig(point_simplification_distance_m=20.0, node_snap_radius_m=20.0)

    # Stale ACTIVE attempt via IngestionPipelineService
    with pytest.raises(StaleAttemptError):
        service.ingest_upload(healthy.id, stale_attempt_id, config_snapshot=cfg)

    # Stale REJECTED attempt: pre_commit_work side-effect MUST roll back!
    with db_session_factory() as db, db.begin(), pytest.raises(StaleAttemptError):
        mark_upload_rejected(
            db,
            healthy.id,
            stale_attempt_id,
            rejection_code=RejectionCode.DEGENERATE_GEOMETRY,
            pre_commit_work=lambda s: s.execute(
                text(
                    "UPDATE sessions SET grace_until = now() + interval '1 hour' "
                    "WHERE user_id = :u"
                ),
                {"u": int(user.id)},
            ),
        )
    with db_session_factory() as db:
        s_check = db.execute(
            select(UserSession).where(UserSession.user_id == int(user.id))
        ).scalar_one()
        assert s_check.grace_until is None

    # Stale RETRY & TECHNICAL_FAILED attempts fenced out
    with db_session_factory() as db, db.begin():
        with pytest.raises(StaleAttemptError):
            record_upload_technical_failure(
                db, healthy.id, stale_attempt_id, attempt_count=1, max_attempts=5
            )
        with pytest.raises(StaleAttemptError):
            record_upload_technical_failure(
                db, healthy.id, stale_attempt_id, attempt_count=5, max_attempts=5
            )

    # Healthy upload is STILL untouched in PROCESSING owned by healthy_claim.attempt_id
    with db_session_factory() as db:
        u_h = db.get(Upload, healthy.id)
        assert u_h is not None
        assert u_h.status == UploadStatus.PROCESSING.value
        assert u_h.active_attempt_id == healthy_claim.attempt_id

    # 4. Technical retry exhaustion -> TECHNICAL_FAILED + post-commit OperationalAlertHook
    flaky_storage.always_fail_reads = True
    with db_session_factory() as db, db.begin():
        exhaust_upload = _create_pending_upload(
            db, inner_storage, user_id=int(user.id), gpx_bytes=gpx_deg, filename="exhaust.gpx"
        )

    out_try1 = handle_ingest_upload(
        db_session_factory,
        exhaust_upload.id,
        storage=flaky_storage,
        alert_hook=alert_hook,
        core_settings=core_settings,
        worker_settings=worker_settings,
        max_attempts=2,
    )
    assert out_try1.status == UploadStatus.RETRY.value
    assert len(alert_hook.alerts) == 0

    out_try2 = handle_ingest_upload(
        db_session_factory,
        exhaust_upload.id,
        storage=flaky_storage,
        alert_hook=alert_hook,
        core_settings=core_settings,
        worker_settings=worker_settings,
        max_attempts=2,
    )
    assert out_try2.status == UploadStatus.TECHNICAL_FAILED.value
    assert len(alert_hook.alerts) == 1
    alert = alert_hook.alerts[0]
    assert alert.entity_type == "upload"
    assert alert.entity_id == str(exhaust_upload.id)
    assert alert.attempt_count == 2
    assert alert.credit_preserved is True
    assert "fence@example.com" not in alert.safe_message


# ---------------------------------------------------------------------------
# AC-89 & AC-90: Interrupted 5-file batch recovery, decoupled email retry,
#                and user upload priority > queued batch files
# ---------------------------------------------------------------------------


def test_ac89_interrupted_5_file_batch_recovery_and_decoupled_email_retry(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    files: dict[str, bytes] = {}
    for idx in range(5):
        base_lat = 32.6000 + idx * 0.005
        files[f"track_{idx}.gpx"] = _build_gpx(
            [[(base_lat, 35.0000, 100.0 + idx), (base_lat + 0.001, 35.0000, 110.0 + idx)]],
            name=f"Batch Track {idx}",
        )
    source = InMemoryTrackSource(files)
    storage = LocalFileStorageAdapter(tmp_path / "store")
    mail_sender = InMemoryMailSender()
    # Fail first email send attempt to verify decoupled email retry without re-ingesting files!
    mail_sender.fail_next_count = 1
    core_settings = Settings(app_env="test", database_url=postgres_db_url)
    worker_settings = WorkerSettings(worker_retry_backoff_base_s=0.0)

    with db_session_factory() as db, db.begin():
        admin = _create_user(
            db,
            username="ResumeAdmin",
            email="resume@example.com",
            user_type=UserRole.SYSTEM.value,
            preferred_language="en",
        )
        start_resp = start_batch_import(
            db,
            initiated_by=int(admin.id),
            source="server",
            track_source_or_factory=source,
        )
        batch_id = start_resp.batch_id
        batch_files = (
            db.execute(
                select(BatchFile)
                .where(BatchFile.batch_id == batch_id)
                .order_by(BatchFile.id.asc())
            )
            .scalars()
            .all()
        )
        assert len(batch_files) == 5
        bf_ids = [int(bf.id) for bf in batch_files]

    # Step 1: Process ONLY first 2 files cleanly to COMPLETED
    for bf_id in bf_ids[:2]:
        outcome = handle_ingest_batch_file(
            db_session_factory,
            bf_id,
            track_source_factory=lambda _s: source,
            storage=storage,
            core_settings=core_settings,
            worker_settings=worker_settings,
        )
        assert outcome.status == BatchFileStatus.COMPLETED.value

    # Step 2: Simulate worker crash mid-PROCESSING on file 3 (expired lease)
    with db_session_factory() as db, db.begin():
        db.execute(
            text(
                """
                UPDATE batch_files
                SET status = 'PROCESSING',
                    active_attempt_id = :aid,
                    attempt_count = 1,
                    processing_started_at = now() - interval '10 minutes',
                    last_heartbeat_at = now() - interval '10 minutes',
                    lease_expires_at = now() - interval '5 minutes'
                WHERE id = :id
                """
            ),
            {"id": bf_ids[2], "aid": uuid4()},
        )
        # Clear any old todo job for bf_ids[2] to verify reconciler re-enqueues it cleanly
        db.execute(
            text("DELETE FROM procrastinate_jobs WHERE queueing_lock = :lk"),
            {"lk": f"batch_file:{bf_ids[2]}"},
        )

    # Step 3: Reconcile stalled jobs -> file 3 reclaimed to RETRY & re-enqueued
    rec = handle_reconcile_stalled_jobs(db_session_factory)
    assert bf_ids[2] in rec.reclaimed_batch_file_ids

    # Step 4: Run worker to finish remaining 3 files + decoupled email retry
    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        worker_settings=worker_settings,
        session_factory=db_session_factory,
        handlers=build_ingestion_worker_handlers(
            storage=storage,
            track_source_factory=lambda _s: source,
            mail_sender=mail_sender,
            core_settings=core_settings,
            worker_settings=worker_settings,
        ),
    )

    with db_session_factory() as db:
        batch = db.get(BatchImport, batch_id)
        assert batch is not None
        assert batch.status == BatchImportStatus.COMPLETED.value
        assert batch.total_files == 5
        assert batch.imported_count == 5
        assert batch.skipped_count == 0
        assert batch.failed_count == 0
        assert batch.finished_at is not None
        assert batch.email_sent_at is not None

        all_bfs = (
            db.execute(
                select(BatchFile)
                .where(BatchFile.batch_id == batch_id)
                .order_by(BatchFile.id.asc())
            )
            .scalars()
            .all()
        )
        # First 2 already-completed files were NEVER re-ingested (attempt_count stayed 1)
        assert all_bfs[0].attempt_count == 1
        assert all_bfs[1].attempt_count == 1
        # Crashed file 3 recovered on attempt 2; files 4 & 5 completed on attempt 1
        assert all_bfs[2].attempt_count == 2
        assert all_bfs[3].attempt_count == 1
        assert all_bfs[4].attempt_count == 1

        # Exactly 5 ingestion_runs (one per file, zero re-ingestion during email retry)
        run_count = int(db.execute(text("SELECT COUNT(*) FROM ingestion_runs")).scalar_one())
        assert run_count == 5

    # Exactly 1 email successfully delivered on retry
    assert len(mail_sender.sent_payloads) == 1
    assert mail_sender.sent_payloads[0].language == "en"
    assert mail_sender.sent_payloads[0].to_email == "resume@example.com"


def test_ac90_user_upload_prioritized_ahead_of_queued_batch_files(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "store")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    batch_files_map: dict[str, bytes] = {
        f"b_{i}.gpx": _build_gpx(
            [[(32.7000 + i * 0.002, 35.1000, 100.0), (32.7010 + i * 0.002, 35.1000, 110.0)]]
        )
        for i in range(4)
    }
    source = InMemoryTrackSource(batch_files_map)
    user_gpx = _build_gpx([[(32.7500, 35.1500, 200.0), (32.7510, 35.1500, 210.0)]])

    with db_session_factory() as db, db.begin():
        admin = _create_user(
            db,
            username="PrioAdmin",
            email="prio.admin@example.com",
            user_type=UserRole.SYSTEM.value,
        )
        rider = _create_user(db, username="PrioRider", email="prio.rider@example.com")
        # Enqueue 4 batch files FIRST
        start_batch_import(
            db,
            initiated_by=int(admin.id),
            source="server",
            track_source_or_factory=source,
        )
        # Enqueue 1 user upload AFTER all batch files
        upload = _create_pending_upload(
            db, storage, user_id=int(rider.id), gpx_bytes=user_gpx, filename="priority.gpx"
        )
        enqueue_upload_ingestion(db, upload.id)

    execution_order: list[str] = []
    base_handlers = build_ingestion_worker_handlers(
        storage=storage,
        track_source_factory=lambda _s: source,
        mail_sender=InMemoryMailSender(),
        core_settings=core_settings,
    )

    def _wrapped_upload(sf: Callable[[], Session], uid: UUID) -> Any:
        execution_order.append(f"upload:{uid}")
        assert base_handlers.on_ingest_upload is not None
        return base_handlers.on_ingest_upload(sf, uid)

    def _wrapped_batch(sf: Callable[[], Session], bfid: int) -> Any:
        execution_order.append(f"batch_file:{bfid}")
        assert base_handlers.on_ingest_batch_file is not None
        return base_handlers.on_ingest_batch_file(sf, bfid)

    wrapped_handlers = type(base_handlers)(
        on_ingest_upload=_wrapped_upload,
        on_ingest_batch_file=_wrapped_batch,
        on_send_batch_email=base_handlers.on_send_batch_email,
        on_reconcile=base_handlers.on_reconcile,
    )

    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=wrapped_handlers,
    )

    assert len(execution_order) == 5
    # High-priority user upload (100) MUST execute before all queued batch files (10)
    assert execution_order[0] == f"upload:{upload.id}"
    assert all(item.startswith("batch_file:") for item in execution_order[1:])


# ---------------------------------------------------------------------------
# AC-99: Separated provenance (multi-user identical fingerprint, 0 new edges,
#        re-ingestion under different NODE_SNAP_RADIUS_M, zero PK collisions)
# ---------------------------------------------------------------------------


def test_ac99_separated_provenance_identical_fingerprint_and_reingestion_under_new_radius(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "store")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    # Identical trail geometry uploaded by User A, User B, and later a batch file under new radius
    shared_gpx = _build_gpx(
        [
            [
                (32.640000, 35.040000, 150.0),
                (32.641000, 35.040000, 165.0),
                (32.642000, 35.040000, 180.0),
            ]
        ],
        name="Shared Popular Trail",
    )

    with db_session_factory() as db, db.begin():
        user_a = _create_user(db, username="UserAlpha", email="alpha@example.com")
        user_b = _create_user(db, username="UserBeta", email="beta@example.com")
        admin = _create_user(
            db,
            username="ProvAdmin",
            email="prov.admin@example.com",
            user_type=UserRole.SYSTEM.value,
        )
        up_a = _create_pending_upload(
            db, storage, user_id=int(user_a.id), gpx_bytes=shared_gpx, filename="alpha.gpx"
        )
        up_b = _create_pending_upload(
            db, storage, user_id=int(user_b.id), gpx_bytes=shared_gpx, filename="beta.gpx"
        )
        assert up_a.normalized_fingerprint == up_b.normalized_fingerprint

    # Run User A upload under default NODE_SNAP_RADIUS_M = 20
    out_a = handle_ingest_upload(
        db_session_factory, up_a.id, storage=storage, core_settings=core_settings
    )
    assert out_a.status == UploadStatus.ACTIVE.value
    assert out_a.ingestion_result is not None
    assert out_a.ingestion_result.edges_created == 2
    assert out_a.ingestion_result.edges_reused == 0

    # Run User B identical upload -> 0 new edges, still succeeds & creates distinct ingestion_run!
    out_b = handle_ingest_upload(
        db_session_factory, up_b.id, storage=storage, core_settings=core_settings
    )
    assert out_b.status == UploadStatus.ACTIVE.value
    assert out_b.ingestion_result is not None
    assert out_b.ingestion_result.edges_created == 0
    assert out_b.ingestion_result.edges_reused == 2

    # Now change NODE_SNAP_RADIUS_M to 5.0 and re-ingest the exact same track via a batch import
    source = InMemoryTrackSource({"reingest.gpx": shared_gpx})
    with db_session_factory() as db, db.begin():
        _set_app_config(db, CONFIG_KEY_NODE_SNAP_RADIUS_M, 5.0)
        b_start = start_batch_import(
            db,
            initiated_by=int(admin.id),
            source="server",
            track_source_or_factory=source,
        )
        bf = db.execute(
            select(BatchFile).where(BatchFile.batch_id == b_start.batch_id)
        ).scalar_one()

    out_c = handle_ingest_batch_file(
        db_session_factory,
        int(bf.id),
        track_source_factory=lambda _s: source,
        storage=storage,
        core_settings=core_settings,
    )
    assert out_c.status == BatchFileStatus.COMPLETED.value
    assert out_c.ingestion_result is not None
    assert out_c.ingestion_result.edges_created == 0
    assert out_c.ingestion_result.edges_reused == 2

    with db_session_factory() as db:
        # 1 canonical track row
        tracks = db.execute(select(Track)).scalars().all()
        assert len(tracks) == 1
        canonical_track_id = tracks[0].id

        # 3 distinct ingestion_runs (upload A, upload B, batch_file C)
        runs = db.execute(
            select(IngestionRun).order_by(IngestionRun.completed_at.asc())
        ).scalars().all()
        assert len(runs) == 3
        run_ids = {r.id for r in runs}
        assert len(run_ids) == 3
        assert all(r.track_id == canonical_track_id for r in runs)

        # Verify distinct config_snapshot persisted for re-ingestion under radius 5.0
        batch_run = next(r for r in runs if r.source_type == "batch_file")
        assert batch_run.config_snapshot["node_snap_radius_m"] == 5.0
        upload_runs = [r for r in runs if r.source_type == "upload"]
        assert len(upload_runs) == 2
        assert all(r.config_snapshot["node_snap_radius_m"] == 20.0 for r in upload_runs)

        # 2 edges x 3 ingestion_runs = 6 distinct (edge_id, ingestion_run_id) rows
        contribs = db.execute(select(EdgeContribution)).scalars().all()
        assert len(contribs) == 6
        assert len({(c.edge_id, c.ingestion_run_id) for c in contribs}) == 6
        assert all(c.track_id == canonical_track_id for c in contribs)

        # try_finalize_batch_import is idempotent on already-terminal batch
        fin_again = try_finalize_batch_import(db, b_start.batch_id)
        assert fin_again.already_terminal is True
        assert fin_again.finalized is False
