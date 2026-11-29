"""Real-PostGIS/pgRouting Testcontainers integration tests for T-015 (+ real T-014 integration).

Verifies all T-015 acceptance criteria against a live PostgreSQL + PostGIS + pgRouting DB
migrated via Alembic ``upgrade head`` with real FastAPI HTTP routes, real durable storage,
real Procrastinate job enqueueing, and real T-014 ingestion & rejection-grace execution:

- AC-53: Invalid GPX/multipart rejection (empty, malformed XML, XXE, .txt, 1-point, lat=120,
  oversized 413 FILE_TOO_LARGE) leaving qualifying_count unchanged.
- AC-54: Multi-segment GPX gap preservation (2 preview segments, 1 submission).
- AC-55, AC-56: Draft cancel (DELETE), expired draft, injected coords on confirm (422),
  mandatory overall_difficulty 1..3 (0/4/null -> 422).
- AC-57, AC-61, AC-99: Confirm 202 -> real T-014 handle_ingest_upload -> ACTIVE permanent
  credit, new vs reused edge difficulty & explicit edge_ratings untouched, 0-new-edge &
  cross-user provenance.
- AC-58, AC-59, AC-91: Immediate provisional credit with worker paused; storage write failure
  (503 STORAGE_FAILURE, zero DB row/credit) and DB/enqueue failure on confirm (clean rollback
  + clean retry).
- AC-60, AC-83, AC-94: Payload-bound Idempotency-Key replay (202) & mismatch (422); canonical
  6dp normalized_fingerprint same-user duplicate (byte-identical + modified metadata -> 409
  DUPLICATE_UPLOAD; different segment boundaries accepted).
- AC-66, AC-67, AC-68: New account locked (MIN=1, FREE=0), immediate threshold increase
  (1->2), system admin exemption, cross-session credit persistence.
- AC-69, AC-70: Real T-014 DEGENERATE_GEOMETRY rejection invoking T-015
  apply_rejection_grace_in_session -> S1 bounded grace LEAST(now+24h, expires_at), S2 zero
  grace, non-extendable active grace, never-eligible user zero grace.
- AC-71, AC-72, AC-81, AC-82, AC-83: Free-allowance state machine (FREE=0 disabled; FREE=1
  release on failure, replay stored response_json at 0 remaining, 422 REQUEST_ID_CONFLICT for
  both free-allowance and contribution-eligible callers, 5 concurrent reservations -> at most
  1 settles, AC-81 expired reservation, mid-flight upload confirmation releases unconsumed,
  mid-flight revoked session releases -> session_invalid, AC-72 lowering FREE_ROUTE_CREATIONS
  does not invalidate live owned reservation).
- AC-73, AC-88, AC-92: GET /api/me/uploads across states (drafts excluded, safe messages,
  cross-user confirm/delete 403), rate/concurrency limits + MAX_ACTIVE_DRAFTS_PER_USER (429),
  concurrent cleanup_expired_drafts vs confirm_upload safety.
- AC-100..AC-103: ACTIVE-only contribution levels (5 ACTIVE + 3 in-flight + 1 REJECTED ->
  qualifying_count=8, active_count=5 Explorer -> after 1 becomes ACTIVE, Adventurer;
  boundaries up to Trail Master with next_level=None).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth import AuthSettings, CSRFMiddleware, auth_router, get_auth_settings
from app.configuration.models import (
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    CONFIG_KEY_MIN_REQUIRED_TRACKS,
    CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.contracts.common import (
    CreditState,
    EntitlementDenialReason,
    ErrorCode,
    RejectionCode,
    ReservationState,
    UploadStatus,
    UserRole,
)
from app.contracts.protocols import StoredFileRef
from app.core.config import Settings, get_settings
from app.core.models import (
    Edge,
    EdgeContribution,
    EdgeRating,
    IngestionRun,
    RouteUsage,
    Upload,
    UploadSegment,
    User,
    UserSession,
)
from app.core.rate_limit import (
    RateLimitSettings,
    get_rate_limit_settings,
    register_rate_limit_exception_handler,
)
from app.eligibility.config import get_eligibility_settings
from app.eligibility.router import router as eligibility_router
from app.eligibility.service import (
    RouteEntitlementService,
    compute_coord_fingerprint,
    evaluate_entitlement,
)
from app.integrations.storage.errors import StorageWriteError
from app.integrations.storage.local import LocalFileStorageAdapter
from app.main import create_app
from app.tracks.config import TracksSettings, get_tracks_settings
from app.tracks.router import (
    get_storage_adapter,
    reset_tracks_limiters,
)
from app.tracks.router import router as tracks_router
from app.tracks.service import TracksService
from app.workers.cleanup_jobs import cleanup_expired_drafts
from app.workers.ingestion_jobs import handle_ingest_upload
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}


def _build_gpx(
    segments: list[list[tuple[float, float, float | None]]],
    *,
    name: str = "OnTrack GPX",
    time_iso: str | None = None,
) -> bytes:
    seg_blocks: list[str] = []
    for seg in segments:
        pts: list[str] = []
        for lat, lon, ele in seg:
            ele_xml = f"<ele>{ele}</ele>" if ele is not None else ""
            time_xml = f"<time>{time_iso}</time>" if time_iso else ""
            pts.append(
                f'      <trkpt lat="{lat:.6f}" lon="{lon:.6f}">{ele_xml}{time_xml}</trkpt>'
            )
        seg_blocks.append("    <trkseg>\n" + "\n".join(pts) + "\n    </trkseg>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="OnTrackQA">\n'
        f"  <trk><name>{name}</name>\n"
        + "\n".join(seg_blocks)
        + "\n  </trk>\n</gpx>\n"
    )
    return xml.encode("utf-8")


@pytest.fixture(autouse=True)
def _clear_caches_and_limiters() -> Generator[None, None, None]:
    get_auth_settings.cache_clear()
    get_tracks_settings.cache_clear()
    get_eligibility_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    reset_tracks_limiters()
    yield
    reset_tracks_limiters()
    get_auth_settings.cache_clear()
    get_tracks_settings.cache_clear()
    get_eligibility_settings.cache_clear()
    get_rate_limit_settings.cache_clear()


@pytest.fixture(scope="module")
def t015_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(t015_db_engine: Engine) -> sessionmaker[Session]:
    with t015_db_engine.begin() as conn:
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
        bind=t015_db_engine,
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


class _FaultyStorageAdapter:
    """Real LocalFileStorageAdapter wrapper supporting write-failure injection."""

    def __init__(self, inner: LocalFileStorageAdapter) -> None:
        self._inner = inner
        self.fail_writes: bool = False

    def put_durable(self, key: str, content: bytes) -> StoredFileRef:
        if self.fail_writes:
            raise StorageWriteError("Simulated disk full error")
        return self._inner.put_durable(key, content)

    def read_bytes(self, key: str) -> bytes:
        return self._inner.read_bytes(key)

    def delete(self, key: str) -> None:
        self._inner.delete(key)

    def delete_if_exists(self, key: str) -> bool:
        return self._inner.delete_if_exists(key)


def _build_t015_app(
    database_url: str,
    storage: LocalFileStorageAdapter | _FaultyStorageAdapter,
    *,
    max_upload_mb: int = 10,
    rate_limit_settings: RateLimitSettings | None = None,
    tracks_settings: TracksSettings | None = None,
    auth_settings: AuthSettings | None = None,
) -> FastAPI:
    core_settings = Settings(
        app_env="test",
        database_url=database_url,
        cookie_secure=False,
        max_upload_mb=max_upload_mb,
    )
    resolved_auth = auth_settings or AuthSettings()
    resolved_rl = rate_limit_settings or RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_uploads_validate_max_requests=100,
        rate_limit_uploads_confirm_max_requests=100,
        max_active_drafts_per_user=10,
    )
    resolved_tracks = tracks_settings or TracksSettings(_env_file=None)  # type: ignore[call-arg]

    app = create_app(settings=core_settings)
    register_rate_limit_exception_handler(app)
    app.dependency_overrides[get_settings] = lambda: core_settings
    app.dependency_overrides[get_auth_settings] = lambda: resolved_auth
    app.dependency_overrides[get_rate_limit_settings] = lambda: resolved_rl
    app.dependency_overrides[get_tracks_settings] = lambda: resolved_tracks
    app.dependency_overrides[get_storage_adapter] = lambda: storage
    app.include_router(auth_router)
    app.include_router(tracks_router)
    app.include_router(eligibility_router)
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
) -> int:
    reg = client.post(
        "/api/auth/register",
        json={
            "first_name": "Dana",
            "last_name": "Trail",
            "email": email,
            "username": username,
            "password": password,
            "preferred_language": "he",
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
# AC-53..AC-56: Validation rejections, multi-segment, cancel, expiry, bounds
# ---------------------------------------------------------------------------


def test_ac53_ac54_ac55_ac56_validation_multisegment_cancel_expiry_and_confirm_bounds(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    app = _build_t015_app(postgres_db_url, storage, max_upload_mb=1)

    with TestClient(app, base_url="http://testserver") as client:
        _register_and_login(
            client, db_session_factory, username="ValRider", email="val@example.com"
        )

        # AC-53: Invalid uploads rejected without changing qualifying_count
        xxe_gpx = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b'<gpx><trk><trkseg><trkpt lat="32.6" lon="35.0"/></trkseg></trk></gpx>'
        )
        one_pt_gpx = _build_gpx([[(32.6000, 35.0000, 100.0)]])
        bad_lat_gpx = _build_gpx([[(120.0, 35.0, 100.0), (32.6010, 35.0, 100.0)]])

        invalid_files: list[tuple[str, bytes, int]] = [
            ("empty.gpx", b"", 422),
            ("malformed.gpx", b"<gpx><trk><broken", 422),
            ("xxe.gpx", xxe_gpx, 422),
            ("notes.txt", b"just text", 422),
            ("onept.gpx", one_pt_gpx, 422),
            ("badlat.gpx", bad_lat_gpx, 422),
            ("huge.gpx", b"<gpx>" + (b"x" * (1_100_000)) + b"</gpx>", 413),
        ]
        for fname, content, expected_status in invalid_files:
            resp = client.post(
                "/api/uploads/validate",
                files={"file": (fname, content, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            )
            assert resp.status_code == expected_status, f"{fname}: {resp.status_code} {resp.text}"
            if expected_status == 413:
                assert resp.json()["code"] == ErrorCode.FILE_TOO_LARGE.value

        ent = client.get("/api/me/entitlement")
        assert ent.status_code == 200
        assert ent.json()["qualifying_count"] == 0
        assert ent.json()["allowed"] is False

        # AC-54: Multi-segment GPX gap preservation (2 preview segments, 1 submission)
        multi_gpx = _build_gpx(
            [
                [(32.6000, 35.0000, 100.0), (32.6010, 35.0000, 110.0)],
                [(32.6050, 35.0050, 150.0), (32.6060, 35.0050, 160.0)],
            ]
        )
        r_multi = client.post(
            "/api/uploads/validate",
            files={"file": ("multi.gpx", multi_gpx, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_multi.status_code == 200, r_multi.text
        multi_body = r_multi.json()
        draft_id = UUID(multi_body["upload_id"])
        assert multi_body["status"] == UploadStatus.DRAFT.value
        assert multi_body["credit_state"] == CreditState.NONE.value
        assert len(multi_body["segments"]) == 2
        assert multi_body["point_count"] == 4

        with db_session_factory() as db:
            seg_rows = db.execute(
                select(UploadSegment).where(UploadSegment.upload_id == draft_id)
            ).scalars().all()
            assert len(seg_rows) == 2
            up_row = db.get(Upload, draft_id)
            assert up_row is not None
            stored_ref = up_row.original_ref
            assert (tmp_path / "uploads" / stored_ref).exists() is True

        # AC-55 & AC-56: Injected coords & invalid difficulty (0, 4, null, missing) -> 422
        for bad_payload in (
            {"overall_difficulty": 2, "segments": []},
            {"overall_difficulty": 0},
            {"overall_difficulty": 4},
            {"overall_difficulty": None},
            {},
        ):
            r_bad = client.post(
                f"/api/uploads/{draft_id}/confirm",
                json=bad_payload,
                headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": f"bad-{uuid4().hex}"},
            )
            assert r_bad.status_code == 422, f"{bad_payload}: {r_bad.text}"

        # AC-55: Draft cancel (DELETE) removes DB row and unlinks storage file
        r_del = client.delete(f"/api/uploads/{draft_id}", headers=SAME_ORIGIN_HEADERS)
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True
        assert (tmp_path / "uploads" / stored_ref).exists() is False
        with db_session_factory() as db:
            assert db.get(Upload, draft_id) is None

        # AC-55: Expired draft cannot be confirmed -> 409
        r_exp = client.post(
            "/api/uploads/validate",
            files={"file": ("exp.gpx", multi_gpx, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_exp.status_code == 200
        exp_id = UUID(r_exp.json()["upload_id"])
        with db_session_factory() as db, db.begin():
            exp_row = db.get(Upload, exp_id)
            assert exp_row is not None
            exp_row.draft_expires_at = datetime.now(UTC) - timedelta(minutes=5)

        r_exp_confirm = client.post(
            f"/api/uploads/{exp_id}/confirm",
            json={"overall_difficulty": 2},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": f"exp-{uuid4().hex}"},
        )
        assert r_exp_confirm.status_code == 409


# ---------------------------------------------------------------------------
# AC-57, AC-61, AC-99: Real T-015 confirm -> real T-014 ingestion -> ACTIVE
# ---------------------------------------------------------------------------


def test_ac57_ac61_ac99_confirm_to_real_t014_ingestion_difficulty_and_provenance(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    app = _build_t015_app(postgres_db_url, storage)
    core_settings = Settings(app_env="test", database_url=postgres_db_url)

    trail_gpx = _build_gpx(
        [[(32.6000, 35.0000, 210.5), (32.6010, 35.0000, 230.0), (32.6020, 35.0000, 250.0)]]
    )

    with TestClient(app, base_url="http://testserver") as client:
        # User 1 validates & confirms with overall_difficulty = 3
        u1_id = _register_and_login(
            client, db_session_factory, username="RiderAlpha", email="alpha@example.com"
        )
        v1 = client.post(
            "/api/uploads/validate",
            files={"file": ("alpha.gpx", trail_gpx, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert v1.status_code == 200
        up1_id = UUID(v1.json()["upload_id"])

        c1 = client.post(
            f"/api/uploads/{up1_id}/confirm",
            json={"overall_difficulty": 3},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "confirm-alpha-1"},
        )
        assert c1.status_code == 202
        assert c1.json()["credit_state"] == CreditState.PROVISIONAL.value
        assert c1.json()["entitlement"]["qualifying_count"] == 1
        assert c1.json()["entitlement"]["allowed"] is True

        # Execute real T-014 handle_ingest_upload
        out1 = handle_ingest_upload(
            db_session_factory, up1_id, storage=storage, core_settings=core_settings
        )
        assert out1.status == UploadStatus.ACTIVE.value
        assert out1.ingestion_result is not None
        assert out1.ingestion_result.edges_created == 2

        # Permanent credit: qualifying_count stays 1, credit_state == PERMANENT
        my1 = client.get("/api/me/uploads")
        assert my1.status_code == 200
        assert my1.json()["entitlement"]["qualifying_count"] == 1
        assert my1.json()["uploads"][0]["status"] == UploadStatus.ACTIVE.value
        assert my1.json()["uploads"][0]["credit_state"] == CreditState.PERMANENT.value
        assert my1.json()["uploads"][0]["latest_ingestion_run"]["status"] == "COMPLETED"

        # Seed explicit EdgeRating on first edge
        with db_session_factory() as db, db.begin():
            edges = db.execute(select(Edge).order_by(Edge.id.asc())).scalars().all()
            assert len(edges) == 2
            assert all(e.initial_difficulty == 3 for e in edges)
            rated_edge_id = int(edges[0].id)
            db.add(EdgeRating(edge_id=rated_edge_id, user_id=u1_id, difficulty=1))

        # User 2 uploads identical GPX with difficulty=1 -> 0 new edges, distinct provenance
        _register_and_login(
            client, db_session_factory, username="RiderBeta", email="beta@example.com"
        )
        v2 = client.post(
            "/api/uploads/validate",
            files={"file": ("beta.gpx", trail_gpx, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert v2.status_code == 200
        up2_id = UUID(v2.json()["upload_id"])

        c2 = client.post(
            f"/api/uploads/{up2_id}/confirm",
            json={"overall_difficulty": 1},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "confirm-beta-1"},
        )
        assert c2.status_code == 202

        out2 = handle_ingest_upload(
            db_session_factory, up2_id, storage=storage, core_settings=core_settings
        )
        assert out2.status == UploadStatus.ACTIVE.value
        assert out2.ingestion_result is not None
        assert out2.ingestion_result.edges_created == 0
        assert out2.ingestion_result.edges_reused == 2

        with db_session_factory() as db:
            edges_after = db.execute(select(Edge).order_by(Edge.id.asc())).scalars().all()
            assert all(e.initial_difficulty == 3 for e in edges_after)
            rating_after = db.execute(
                select(EdgeRating).where(EdgeRating.edge_id == rated_edge_id)
            ).scalar_one()
            assert rating_after.difficulty == 1
            runs = db.execute(select(IngestionRun)).scalars().all()
            assert len(runs) == 2
            contribs = db.execute(select(EdgeContribution)).scalars().all()
            assert len(contribs) == 4
            assert len({(c.edge_id, c.ingestion_run_id) for c in contribs}) == 4


# ---------------------------------------------------------------------------
# AC-58, AC-59, AC-91: Provisional credit, storage failure, DB confirm rollback
# ---------------------------------------------------------------------------


def test_ac58_ac59_ac91_provisional_credit_storage_failure_and_db_confirm_failure(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    inner_storage = LocalFileStorageAdapter(tmp_path / "uploads")
    faulty_storage = _FaultyStorageAdapter(inner_storage)
    app = _build_t015_app(postgres_db_url, faulty_storage)
    gpx = _build_gpx([[(32.6100, 35.0100, 100.0), (32.6110, 35.0100, 110.0)]])

    with TestClient(app, base_url="http://testserver") as client:
        uid = _register_and_login(
            client, db_session_factory, username="DurRider", email="dur@example.com"
        )

        # AC-91(a): Storage write failure -> 503 STORAGE_FAILURE, zero DB rows, zero credit
        faulty_storage.fail_writes = True
        r_fail = client.post(
            "/api/uploads/validate",
            files={"file": ("fail.gpx", gpx, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_fail.status_code == 503
        assert r_fail.json()["code"] == ErrorCode.STORAGE_FAILURE.value
        with db_session_factory() as db:
            assert db.execute(select(Upload)).scalars().all() == []
        assert client.get("/api/me/entitlement").json()["qualifying_count"] == 0

        # Restore storage -> validate succeeds
        faulty_storage.fail_writes = False
        r_ok = client.post(
            "/api/uploads/validate",
            files={"file": ("ok.gpx", gpx, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_ok.status_code == 200
        draft_id = UUID(r_ok.json()["upload_id"])

        # AC-91(b): DB/enqueue failure during confirm rolls back atomically (still DRAFT)
        def _boom_enqueue(_db: Session, _uid: UUID) -> int:
            raise RuntimeError("Simulated DB enqueue failure")

        with db_session_factory() as db:
            svc_fail = TracksService(db=db, storage=inner_storage, enqueue_fn=_boom_enqueue)
            with pytest.raises(RuntimeError, match="Simulated DB enqueue failure"):
                svc_fail.confirm_upload_for_http(
                    uid, draft_id, 2, idempotency_key="retry-after-fail"
                )

        with db_session_factory() as db:
            row = db.get(Upload, draft_id)
            assert row is not None
            assert row.status == UploadStatus.DRAFT.value
            jobs = int(db.execute(text("SELECT COUNT(*) FROM procrastinate_jobs")).scalar_one())
            assert jobs == 0
        assert client.get("/api/me/entitlement").json()["qualifying_count"] == 0

        # Clean retry succeeds (AC-58/59: immediate provisional credit with worker paused)
        r_confirm = client.post(
            f"/api/uploads/{draft_id}/confirm",
            json={"overall_difficulty": 2},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "retry-after-fail"},
        )
        assert r_confirm.status_code == 202
        ent = client.get("/api/me/entitlement").json()
        assert ent["allowed"] is True
        assert ent["contribution_eligible"] is True
        assert ent["qualifying_count"] == 1


# ---------------------------------------------------------------------------
# AC-60, AC-83, AC-94: Idempotent confirm & canonical 6dp fingerprint duplicates
# ---------------------------------------------------------------------------


def test_ac60_ac83_ac94_idempotent_confirm_and_canonical_fingerprint_duplicates(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    app = _build_t015_app(postgres_db_url, storage)

    gpx_base = _build_gpx(
        [[(32.6200, 35.0200, 100.0), (32.6210, 35.0200, 110.0), (32.6220, 35.0200, 120.0)]],
        name="Original Name",
        time_iso="2026-01-01T08:00:00Z",
    )
    # Different XML metadata/ele/time/name -> SAME 6dp normalized_fingerprint
    gpx_meta_changed = _build_gpx(
        [[(32.6200, 35.0200, 999.0), (32.6210, 35.0200, None), (32.6220, 35.0200, 500.0)]],
        name="Renamed Copy",
        time_iso="2026-06-01T15:30:00Z",
    )
    # Same points split across 2 segments -> DIFFERENT normalized_fingerprint!
    gpx_diff_segments = _build_gpx(
        [
            [(32.6200, 35.0200, 100.0), (32.6210, 35.0200, 110.0)],
            [(32.6210, 35.0200, 110.0), (32.6220, 35.0200, 120.0)],
        ],
        name="Split Segments",
    )

    with TestClient(app, base_url="http://testserver") as client:
        _register_and_login(
            client, db_session_factory, username="DupRider", email="dup@example.com"
        )

        # Validate & confirm first upload
        d1 = UUID(
            client.post(
                "/api/uploads/validate",
                files={"file": ("base.gpx", gpx_base, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        c1 = client.post(
            f"/api/uploads/{d1}/confirm",
            json={"overall_difficulty": 2},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "idem-key-1"},
        )
        assert c1.status_code == 202

        # AC-60: Replay with identical key & payload -> 202 identical response, no extra job
        c1_replay = client.post(
            f"/api/uploads/{d1}/confirm",
            json={"overall_difficulty": 2},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "idem-key-1"},
        )
        assert c1_replay.status_code == 202
        assert c1_replay.json()["upload_id"] == c1.json()["upload_id"]
        with db_session_factory() as db:
            jobs = int(db.execute(text("SELECT COUNT(*) FROM procrastinate_jobs")).scalar_one())
            assert jobs == 1

        # AC-83: Same key + altered difficulty -> 422 IDEMPOTENCY_KEY_MISMATCH
        c1_mismatch = client.post(
            f"/api/uploads/{d1}/confirm",
            json={"overall_difficulty": 3},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "idem-key-1"},
        )
        assert c1_mismatch.status_code == 422
        assert c1_mismatch.json()["code"] == ErrorCode.IDEMPOTENCY_KEY_MISMATCH.value

        # AC-94: Same user byte-identical GPX -> 409 DUPLICATE_UPLOAD
        d_same = UUID(
            client.post(
                "/api/uploads/validate",
                files={"file": ("copy.gpx", gpx_base, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        c_dup1 = client.post(
            f"/api/uploads/{d_same}/confirm",
            json={"overall_difficulty": 2},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "idem-key-2"},
        )
        assert c_dup1.status_code == 409
        assert c_dup1.json()["code"] == ErrorCode.DUPLICATE_UPLOAD.value

        # AC-94: Same user metadata-modified GPX -> 409 DUPLICATE_UPLOAD
        d_meta = UUID(
            client.post(
                "/api/uploads/validate",
                files={"file": ("meta.gpx", gpx_meta_changed, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        c_dup2 = client.post(
            f"/api/uploads/{d_meta}/confirm",
            json={"overall_difficulty": 1},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "idem-key-3"},
        )
        assert c_dup2.status_code == 409
        assert c_dup2.json()["code"] == ErrorCode.DUPLICATE_UPLOAD.value

        # AC-94: Different segment boundaries -> different fingerprint -> accepted 202!
        d_split = UUID(
            client.post(
                "/api/uploads/validate",
                files={"file": ("split.gpx", gpx_diff_segments, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        c_split = client.post(
            f"/api/uploads/{d_split}/confirm",
            json={"overall_difficulty": 1},
            headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "idem-key-4"},
        )
        assert c_split.status_code == 202


# ---------------------------------------------------------------------------
# AC-66, AC-67, AC-68: Thresholds, admin exemption, cross-session persistence
# ---------------------------------------------------------------------------


def test_ac66_ac67_ac68_thresholds_admin_exempt_and_cross_session_persistence(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    app = _build_t015_app(postgres_db_url, storage)
    gpx = _build_gpx([[(32.6300, 35.0300, 100.0), (32.6310, 35.0300, 110.0)]])

    with TestClient(app, base_url="http://testserver") as client:
        # AC-66: New regular user locked under MIN_REQUIRED_TRACKS=1, FREE_ROUTE_CREATIONS=0
        _register_and_login(
            client, db_session_factory, username="GateRider", email="gate@example.com"
        )
        e0 = client.get("/api/me/entitlement").json()
        assert e0["allowed"] is False
        assert e0["reason"] == EntitlementDenialReason.BELOW_THRESHOLD.value
        assert e0["min_required_tracks"] == 1
        assert e0["free_allowance_limit"] == 0

        # Confirm 1 track -> unlocked
        d1 = UUID(
            client.post(
                "/api/uploads/validate",
                files={"file": ("g1.gpx", gpx, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        assert (
            client.post(
                f"/api/uploads/{d1}/confirm",
                json={"overall_difficulty": 2},
                headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "gate-1"},
            ).status_code
            == 202
        )
        assert client.get("/api/me/entitlement").json()["allowed"] is True

        # AC-67: Raising MIN_REQUIRED_TRACKS 1 -> 2 immediately locks account
        with db_session_factory() as db, db.begin():
            _set_app_config(db, CONFIG_KEY_MIN_REQUIRED_TRACKS, 2)
        e_raised = client.get("/api/me/entitlement").json()
        assert e_raised["allowed"] is False
        assert e_raised["min_required_tracks"] == 2
        assert e_raised["qualifying_count"] == 1

        # Lower back to 1, logout, login in a fresh session -> credit persists (AC-68)
        with db_session_factory() as db, db.begin():
            _set_app_config(db, CONFIG_KEY_MIN_REQUIRED_TRACKS, 1)
        assert client.post("/api/auth/logout", headers=SAME_ORIGIN_HEADERS).status_code == 200
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "GateRider", "password": "Trail1@Pass"},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 200
        )
        e_fresh = client.get("/api/me/entitlement").json()
        assert e_fresh["allowed"] is True
        assert e_fresh["qualifying_count"] == 1

        # AC-68: System admin exempt with 0 uploads
        _register_and_login(
            client,
            db_session_factory,
            username="GateAdmin",
            email="gate.admin@example.com",
            role=UserRole.SYSTEM.value,
        )
        e_admin = client.get("/api/me/entitlement").json()
        assert e_admin["allowed"] is True
        assert e_admin["admin_exempt"] is True
        assert e_admin["qualifying_count"] == 0


# ---------------------------------------------------------------------------
# AC-69, AC-70: Real T-014 rejection -> T-015 bounded session grace
# ---------------------------------------------------------------------------


def test_ac69_ac70_real_t014_rejection_grace_bounded_and_non_extendable(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    core_settings = Settings(app_env="test", database_url=postgres_db_url)
    app = _build_t015_app(postgres_db_url, storage)

    # Degenerate tracks: two points ~4m apart under 20m snap radius -> DEGENERATE_GEOMETRY
    deg_gpx_1 = _build_gpx([[(32.650000, 35.050000, 100.0), (32.650035, 35.050000, 100.0)]])
    deg_gpx_2 = _build_gpx([[(32.660000, 35.060000, 100.0), (32.660035, 35.060000, 100.0)]])

    with TestClient(app, base_url="http://testserver") as client_s1:
        uid = _register_and_login(
            client_s1, db_session_factory, username="GraceRider", email="grace@example.com"
        )
        # Shorten S1 expires_at to 8h (< 24h grace) so LEAST(now+24h, expires_at) == expires_at!
        with db_session_factory() as db, db.begin():
            s1_init = db.execute(
                select(UserSession).where(UserSession.user_id == uid)
            ).scalar_one()
            s1_init.expires_at = datetime.now(UTC) + timedelta(hours=8)
        # Confirm degenerate upload 1 -> qualifying_count becomes 1 (>= MIN=1)
        d1 = UUID(
            client_s1.post(
                "/api/uploads/validate",
                files={"file": ("deg1.gpx", deg_gpx_1, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        assert (
            client_s1.post(
                f"/api/uploads/{d1}/confirm",
                json={"overall_difficulty": 1},
                headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "grace-1"},
            ).status_code
            == 202
        )

        # Real T-014 handle_ingest_upload (default hook lazily calls T-015 apply_rejection_grace!)
        out1 = handle_ingest_upload(
            db_session_factory, d1, storage=storage, core_settings=core_settings
        )
        assert out1.status == UploadStatus.REJECTED.value
        assert out1.error_category == RejectionCode.DEGENERATE_GEOMETRY.value

        # S1 MUST have bounded grace == S1.expires_at (since 8h < 24h) and remain allowed=True
        e_s1 = client_s1.get("/api/me/entitlement").json()
        assert e_s1["allowed"] is True
        assert e_s1["qualifying_count"] == 0
        assert e_s1["grace_until"] is not None

        with db_session_factory() as db:
            s1_row = db.execute(
                select(UserSession).where(UserSession.user_id == uid)
            ).scalar_one()
            assert s1_row.grace_until is not None
            assert s1_row.grace_until == s1_row.expires_at
            first_grace_until = s1_row.grace_until

        # Fresh session S2 created AFTER rejection gets NO grace (allowed=False)
        with TestClient(app, base_url="http://testserver") as client_s2:
            assert (
                client_s2.post(
                    "/api/auth/login",
                    json={"username": "GraceRider", "password": "Trail1@Pass"},
                    headers=SAME_ORIGIN_HEADERS,
                ).status_code
                == 200
            )
            e_s2 = client_s2.get("/api/me/entitlement").json()
            assert e_s2["allowed"] is False
            assert e_s2["grace_until"] is None

        # Shorten S1 grace_until (still active) & trigger 2nd rejection -> non-extendable!
        earlier_grace = datetime.now(UTC) + timedelta(hours=2)
        with db_session_factory() as db, db.begin():
            s1_edit = db.get(UserSession, s1_row.token_hash)
            assert s1_edit is not None
            s1_edit.grace_until = earlier_grace

        d2 = UUID(
            client_s1.post(
                "/api/uploads/validate",
                files={"file": ("deg2.gpx", deg_gpx_2, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        assert (
            client_s1.post(
                f"/api/uploads/{d2}/confirm",
                json={"overall_difficulty": 1},
                headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "grace-2"},
            ).status_code
            == 202
        )
        out2 = handle_ingest_upload(
            db_session_factory, d2, storage=storage, core_settings=core_settings
        )
        assert out2.status == UploadStatus.REJECTED.value

        with db_session_factory() as db:
            s1_check = db.get(UserSession, s1_row.token_hash)
            assert s1_check is not None
            assert s1_check.grace_until == earlier_grace
            assert first_grace_until > earlier_grace

        # Never-eligible user (MIN_REQUIRED_TRACKS=2, submits 1 degenerate track) gets ZERO grace
        with db_session_factory() as db, db.begin():
            _set_app_config(db, CONFIG_KEY_MIN_REQUIRED_TRACKS, 2)
            _set_app_config(db, CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS, 24)

        with TestClient(app, base_url="http://testserver") as client_never:
            _register_and_login(
                client_never,
                db_session_factory,
                username="NeverElig",
                email="never@example.com",
            )
            dn = UUID(
                client_never.post(
                    "/api/uploads/validate",
                    files={"file": ("degn.gpx", deg_gpx_1, "application/gpx+xml")},
                    headers=SAME_ORIGIN_HEADERS,
                ).json()["upload_id"]
            )
            assert (
                client_never.post(
                    f"/api/uploads/{dn}/confirm",
                    json={"overall_difficulty": 1},
                    headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "never-1"},
                ).status_code
                == 202
            )
            out_n = handle_ingest_upload(
                db_session_factory, dn, storage=storage, core_settings=core_settings
            )
            assert out_n.status == UploadStatus.REJECTED.value
            e_never = client_never.get("/api/me/entitlement").json()
            assert e_never["allowed"] is False
            assert e_never["grace_until"] is None


# ---------------------------------------------------------------------------
# AC-71, AC-72, AC-81, AC-82, AC-83: Free-allowance state machine & races
# ---------------------------------------------------------------------------


def test_ac71_ac72_ac81_ac82_ac83_free_allowance_state_machine_and_races(
    db_session_factory: sessionmaker[Session],
) -> None:
    svc = RouteEntitlementService(db_session_factory)
    fp_a = compute_coord_fingerprint(32.6000, 35.0000, 32.6100, 35.0100)
    fp_b = compute_coord_fingerprint(32.7000, 35.1000, 32.7100, 35.1100)
    now = datetime.now(UTC)

    def _seed_user_and_session(username: str, email: str) -> tuple[int, UUID, str]:
        with db_session_factory() as db, db.begin():
            u = User(
                username=username,
                email=email,
                first_name="A",
                last_name="B",
                password_hash="hash",
                user_type="regular",
                preferred_language="he",
            )
            db.add(u)
            db.flush()
            tok = f"tok_{uuid4().hex}"
            sid = uuid4()
            db.add(
                UserSession(
                    token_hash=tok,
                    session_id=sid,
                    user_id=int(u.id),
                    created_at=now,
                    expires_at=now + timedelta(hours=8),
                )
            )
            return int(u.id), sid, tok

    u1, s1, _ = _seed_user_and_session("FreeOne", "free1@example.com")

    # 1. FREE_ROUTE_CREATIONS = 0 -> disabled
    r0 = svc.reserve_free_allowance(u1, uuid4(), fp_a, ttl_seconds=60, session_id=s1, now=now)
    assert r0.outcome == "denied"
    assert r0.denial_reason == EntitlementDenialReason.BELOW_THRESHOLD

    # Enable FREE_ROUTE_CREATIONS = 1
    with db_session_factory() as db, db.begin():
        _set_app_config(db, CONFIG_KEY_FREE_ROUTE_CREATIONS, 1)

    # 2. Reserve -> release on failure -> slot stays available
    req_rel = uuid4()
    r_rel = svc.reserve_free_allowance(u1, req_rel, fp_a, ttl_seconds=60, session_id=s1, now=now)
    assert r_rel.outcome == "reserved" and r_rel.attempt_id is not None
    assert svc.release_free_allowance(u1, req_rel, r_rel.attempt_id, now=now) is True
    assert svc.evaluate(u1, session_id=s1, now=now).free_allowance_remaining == 1

    # 3. Reserve -> settle -> CONSUMED (diagnostics stripped) -> replay at 0 remaining (AC-82)
    req_ok = uuid4()
    r_ok = svc.reserve_free_allowance(u1, req_ok, fp_a, ttl_seconds=60, session_id=s1, now=now)
    assert r_ok.outcome == "reserved" and r_ok.attempt_id is not None
    settle_ok = svc.settle_free_allowance(
        u1,
        req_ok,
        r_ok.attempt_id,
        {"route_id": str(uuid4()), "diagnostics": {"debug": True}},
        session_id=s1,
        replay_window_seconds=600,
        now=now,
    )
    assert settle_ok.outcome == "consumed"
    assert settle_ok.consumed is True
    assert svc.evaluate(u1, session_id=s1, now=now).free_allowance_remaining == 0

    replay = svc.reserve_free_allowance(
        u1, req_ok, fp_a, ttl_seconds=60, session_id=s1, now=now + timedelta(seconds=30)
    )
    assert replay.outcome == "replayed"
    assert replay.replayed_response is not None
    assert replay.replayed_response["diagnostics"] is None

    # AC-83: Same request_id with different coords -> conflict (free-allowance caller)
    conflict_free = svc.reserve_free_allowance(
        u1, req_ok, fp_b, ttl_seconds=60, session_id=s1, now=now + timedelta(seconds=30)
    )
    assert conflict_free.outcome == "conflict"

    # AC-83: Contribution-eligible caller ALSO gets conflict on same request_id + different coords
    u_elig, s_elig, _ = _seed_user_and_session("EligOne", "elig1@example.com")
    with db_session_factory() as db, db.begin():
        db.add(
            Upload(
                id=uuid4(),
                user_id=u_elig,
                filename="t.gpx",
                original_ref="uploads/elig.gpx",
                file_sha256="sha",
                normalized_fingerprint="fp",
                status=UploadStatus.ACTIVE.value,
                overall_difficulty=2,
            )
        )
    req_elig = uuid4()
    r_non = svc.reserve_free_allowance(
        u_elig, req_elig, fp_a, ttl_seconds=60, session_id=s_elig, now=now
    )
    assert r_non.outcome == "non_allowance"
    r_non_conflict = svc.reserve_free_allowance(
        u_elig, req_elig, fp_b, ttl_seconds=60, session_id=s_elig, now=now
    )
    assert r_non_conflict.outcome == "conflict"

    # 4. Concurrency: 5 parallel reservation attempts with FREE=1 -> exactly 1 reserved, 4 denied
    u_race, s_race, _ = _seed_user_and_session("RaceFree", "racefree@example.com")
    barrier = threading.Barrier(5)

    def _try_reserve() -> str:
        barrier.wait(timeout=5.0)
        res = svc.reserve_free_allowance(
            u_race, uuid4(), fp_a, ttl_seconds=60, session_id=s_race, now=now
        )
        return res.outcome

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = [f.result(timeout=15.0) for f in [pool.submit(_try_reserve) for _ in range(5)]]
    assert outcomes.count("reserved") == 1
    assert outcomes.count("denied") == 4

    # 5. AC-81: Expired reservation cannot settle -> reservation_expired
    u_exp, s_exp, _ = _seed_user_and_session("ExpFree", "expfree@example.com")
    req_exp = uuid4()
    r_exp = svc.reserve_free_allowance(
        u_exp, req_exp, fp_a, ttl_seconds=10, session_id=s_exp, now=now
    )
    assert r_exp.outcome == "reserved" and r_exp.attempt_id is not None
    settle_exp = svc.settle_free_allowance(
        u_exp,
        req_exp,
        r_exp.attempt_id,
        {"ok": True},
        session_id=s_exp,
        replay_window_seconds=600,
        now=now + timedelta(seconds=15),
    )
    assert settle_exp.outcome == "reservation_expired"
    assert settle_exp.consumed is False

    # 6. Mid-flight upload confirmation -> released_independent_eligibility (unconsumed!)
    u_mid, s_mid, _ = _seed_user_and_session("MidUpload", "midup@example.com")
    req_mid = uuid4()
    r_mid = svc.reserve_free_allowance(
        u_mid, req_mid, fp_a, ttl_seconds=60, session_id=s_mid, now=now
    )
    assert r_mid.outcome == "reserved" and r_mid.attempt_id is not None
    with db_session_factory() as db, db.begin():
        db.add(
            Upload(
                id=uuid4(),
                user_id=u_mid,
                filename="mid.gpx",
                original_ref="uploads/mid.gpx",
                file_sha256="sha_m",
                normalized_fingerprint="fp_m",
                status=UploadStatus.PENDING.value,
                overall_difficulty=2,
            )
        )
    settle_mid = svc.settle_free_allowance(
        u_mid,
        req_mid,
        r_mid.attempt_id,
        {"ok": True},
        session_id=s_mid,
        replay_window_seconds=600,
        now=now,
    )
    assert settle_mid.outcome == "released_independent_eligibility"
    assert settle_mid.consumed is False
    assert svc.evaluate(u_mid, session_id=s_mid, now=now).free_allowance_remaining == 1

    # 7. Mid-flight revoked session -> releases reservation & returns session_invalid
    u_rev, s_rev, tok_rev = _seed_user_and_session("RevMid", "revmid@example.com")
    req_rev = uuid4()
    r_rev = svc.reserve_free_allowance(
        u_rev, req_rev, fp_a, ttl_seconds=60, session_id=s_rev, now=now
    )
    assert r_rev.outcome == "reserved" and r_rev.attempt_id is not None
    with db_session_factory() as db, db.begin():
        sess_row = db.get(UserSession, tok_rev)
        assert sess_row is not None
        sess_row.revoked_at = now
    settle_rev = svc.settle_free_allowance(
        u_rev,
        req_rev,
        r_rev.attempt_id,
        {"ok": True},
        session_id=s_rev,
        replay_window_seconds=600,
        now=now,
    )
    assert settle_rev.outcome == "session_invalid"
    assert settle_rev.consumed is False
    with db_session_factory() as db:
        ru = db.execute(select(RouteUsage).where(RouteUsage.request_id == req_rev)).scalar_one()
        assert ru.state == ReservationState.RELEASED.value

    # 8. AC-72: Lowering FREE_ROUTE_CREATIONS (1 -> 0) does NOT invalidate live owned reservation
    u_low, s_low, _ = _seed_user_and_session("LowerFree", "lower@example.com")
    req_low = uuid4()
    r_low = svc.reserve_free_allowance(
        u_low, req_low, fp_a, ttl_seconds=60, session_id=s_low, now=now
    )
    assert r_low.outcome == "reserved" and r_low.attempt_id is not None
    with db_session_factory() as db, db.begin():
        _set_app_config(db, CONFIG_KEY_FREE_ROUTE_CREATIONS, 0)
    settle_low = svc.settle_free_allowance(
        u_low,
        req_low,
        r_low.attempt_id,
        {"ok": True},
        session_id=s_low,
        replay_window_seconds=600,
        now=now,
    )
    assert settle_low.outcome == "consumed"
    assert settle_low.consumed is True


# ---------------------------------------------------------------------------
# AC-73, AC-88, AC-92: My Tracks, cross-user 403, limits, cleanup vs confirm
# ---------------------------------------------------------------------------


def test_ac73_ac88_ac92_my_uploads_cross_user_rate_limits_and_cleanup_race(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "uploads")
    rl_settings = RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_uploads_validate_max_requests=5,
        rate_limit_uploads_validate_window_seconds=60,
        rate_limit_uploads_confirm_max_requests=10,
        max_active_drafts_per_user=2,
    )
    app = _build_t015_app(postgres_db_url, storage, rate_limit_settings=rl_settings)
    gpx1 = _build_gpx([[(32.6700, 35.0700, 100.0), (32.6710, 35.0700, 110.0)]])
    gpx2 = _build_gpx([[(32.6720, 35.0700, 100.0), (32.6730, 35.0700, 110.0)]])
    gpx3 = _build_gpx([[(32.6740, 35.0700, 100.0), (32.6750, 35.0700, 110.0)]])

    with TestClient(app, base_url="http://testserver") as client_a:
        ua_id = _register_and_login(
            client_a, db_session_factory, username="OwnerAlpha", email="own.a@example.com"
        )

        # AC-88: MAX_ACTIVE_DRAFTS_PER_USER = 2 -> 3rd draft returns 429 DRAFT_LIMIT_EXCEEDED
        d1 = UUID(
            client_a.post(
                "/api/uploads/validate",
                files={"file": ("d1.gpx", gpx1, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        d2 = UUID(
            client_a.post(
                "/api/uploads/validate",
                files={"file": ("d2.gpx", gpx2, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            ).json()["upload_id"]
        )
        r_draft_lim = client_a.post(
            "/api/uploads/validate",
            files={"file": ("d3.gpx", gpx3, "application/gpx+xml")},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_draft_lim.status_code == 429
        assert r_draft_lim.json()["code"] == ErrorCode.DRAFT_LIMIT_EXCEEDED.value

        # AC-73: Cross-user confirm & delete return 403
        with TestClient(app, base_url="http://testserver") as client_b:
            _register_and_login(
                client_b, db_session_factory, username="OtherBeta", email="other.b@example.com"
            )
            r_x_conf = client_b.post(
                f"/api/uploads/{d1}/confirm",
                json={"overall_difficulty": 2},
                headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "steal-1"},
            )
            assert r_x_conf.status_code == 403
            r_x_del = client_b.delete(f"/api/uploads/{d1}", headers=SAME_ORIGIN_HEADERS)
            assert r_x_del.status_code == 403

        # Seed uploads in various statuses (including unsafe message to verify sanitization)
        with db_session_factory() as db, db.begin():
            db.add_all(
                [
                    Upload(
                        id=uuid4(),
                        user_id=ua_id,
                        filename="retry.gpx",
                        original_ref="uploads/r1.gpx",
                        file_sha256="s1",
                        normalized_fingerprint="f1",
                        status=UploadStatus.RETRY.value,
                        overall_difficulty=2,
                        safe_error_message="Traceback: psycopg error on line 99",
                    ),
                    Upload(
                        id=uuid4(),
                        user_id=ua_id,
                        filename="techfail.gpx",
                        original_ref="uploads/r2.gpx",
                        file_sha256="s2",
                        normalized_fingerprint="f2",
                        status=UploadStatus.TECHNICAL_FAILED.value,
                        overall_difficulty=1,
                        safe_error_message="SQLSTATE 40001 details",
                    ),
                    Upload(
                        id=uuid4(),
                        user_id=ua_id,
                        filename="rej.gpx",
                        original_ref="uploads/r3.gpx",
                        file_sha256="s3",
                        normalized_fingerprint="f3",
                        status=UploadStatus.REJECTED.value,
                        overall_difficulty=3,
                        rejection_code=RejectionCode.DEGENERATE_GEOMETRY.value,
                        safe_error_message="Exception: raw internal crash",
                    ),
                ]
            )

        # AC-73: GET /api/me/uploads excludes DRAFTs (d1, d2) and sanitizes error messages
        my_resp = client_a.get("/api/me/uploads")
        assert my_resp.status_code == 200
        items = my_resp.json()["uploads"]
        assert len(items) == 3
        assert all(item["status"] != UploadStatus.DRAFT.value for item in items)
        for item in items:
            msg = item["safe_error_message"] or ""
            assert "Traceback" not in msg
            assert "psycopg" not in msg
            assert "SQLSTATE" not in msg
            assert "Exception:" not in msg

        # AC-88: Exhaust validate rate limit (5 requests/window -> 6th returns 429 RATE_LIMIT)
        assert client_a.delete(f"/api/uploads/{d2}", headers=SAME_ORIGIN_HEADERS).status_code == 200
        statuses = []
        for _ in range(4):
            r = client_a.post(
                "/api/uploads/validate",
                files={"file": ("lim.gpx", gpx3, "application/gpx+xml")},
                headers=SAME_ORIGIN_HEADERS,
            )
            statuses.append(r.status_code)
            if r.status_code == 200:
                uid_tmp = r.json()["upload_id"]
                client_a.delete(f"/api/uploads/{uid_tmp}", headers=SAME_ORIGIN_HEADERS)
        assert 429 in statuses

        # AC-92: Concurrent cleanup_expired_drafts vs confirm_upload safety
        with db_session_factory() as db, db.begin():
            row_d1 = db.get(Upload, d1)
            assert row_d1 is not None
            d1_ref = row_d1.original_ref
            # Set draft_expires_at slightly in future for confirm, slightly in past for cleanup
            row_d1.draft_expires_at = datetime.now(UTC) + timedelta(seconds=10)

        race_barrier = threading.Barrier(2)

        def _run_cleanup() -> int:
            race_barrier.wait(timeout=5.0)
            res = cleanup_expired_drafts(
                db_session_factory,
                storage,
                now=datetime.now(UTC) + timedelta(seconds=30),
            )
            return res.deleted_count

        def _run_confirm() -> int:
            race_barrier.wait(timeout=5.0)
            resp = client_a.post(
                f"/api/uploads/{d1}/confirm",
                json={"overall_difficulty": 2},
                headers={**SAME_ORIGIN_HEADERS, "Idempotency-Key": "race-confirm-d1"},
            )
            return resp.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_clean = pool.submit(_run_cleanup)
            f_conf = pool.submit(_run_confirm)
            deleted_cnt = f_clean.result(timeout=15.0)
            confirm_status = f_conf.result(timeout=15.0)

        # Exactly one outcome: either confirm won (202 & file preserved) or cleanup deleted (404)
        if confirm_status == 202:
            assert deleted_cnt == 0
            assert (tmp_path / "uploads" / d1_ref).exists() is True
        else:
            assert confirm_status in (404, 409)
            assert deleted_cnt == 1
            assert (tmp_path / "uploads" / d1_ref).exists() is False


# ---------------------------------------------------------------------------
# AC-100..AC-103: ACTIVE-only contribution levels in DB
# ---------------------------------------------------------------------------


def test_ac100_ac103_active_only_contribution_levels_db(
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db, db.begin():
        u = User(
            username="LevelRider",
            email="level@example.com",
            first_name="Lev",
            last_name="Rider",
            password_hash="hash",
            user_type="regular",
            preferred_language="he",
        )
        db.add(u)
        db.flush()

        # 5 ACTIVE + 3 in-flight (PENDING, PROCESSING, RETRY) + 1 REJECTED
        for i in range(5):
            db.add(
                Upload(
                    id=uuid4(),
                    user_id=int(u.id),
                    filename=f"active_{i}.gpx",
                    original_ref=f"uploads/a_{i}.gpx",
                    file_sha256=f"sa_{i}",
                    normalized_fingerprint=f"fa_{i}",
                    status=UploadStatus.ACTIVE.value,
                    overall_difficulty=2,
                )
            )
        in_flight_ids: list[UUID] = []
        for idx, st in enumerate(
            (UploadStatus.PENDING.value, UploadStatus.PROCESSING.value, UploadStatus.RETRY.value)
        ):
            uid = uuid4()
            in_flight_ids.append(uid)
            db.add(
                Upload(
                    id=uid,
                    user_id=int(u.id),
                    filename=f"inflight_{idx}.gpx",
                    original_ref=f"uploads/if_{idx}.gpx",
                    file_sha256=f"sif_{idx}",
                    normalized_fingerprint=f"fif_{idx}",
                    status=st,
                    overall_difficulty=2,
                )
            )
        db.add(
            Upload(
                id=uuid4(),
                user_id=int(u.id),
                filename="rej.gpx",
                original_ref="uploads/rej.gpx",
                file_sha256="srej",
                normalized_fingerprint="frej",
                status=UploadStatus.REJECTED.value,
                overall_difficulty=1,
                rejection_code=RejectionCode.DEGENERATE_GEOMETRY.value,
            )
        )
        db.flush()

        # qualifying_count = 8 (5 ACTIVE + 3 in-flight), active_count = 5 -> Explorer
        d_before = evaluate_entitlement(db, int(u.id))
        assert d_before.qualifying_count == 8
        assert d_before.active_count == 5
        assert d_before.contribution_level.badge_key.value == "explorer"
        assert d_before.contribution_level.level == "Explorer"
        assert d_before.contribution_level.next_level == "Adventurer"

        # Transition 1 in-flight upload -> ACTIVE: active_count = 6 -> Adventurer
        up_promote = db.get(Upload, in_flight_ids[0])
        assert up_promote is not None
        up_promote.status = UploadStatus.ACTIVE.value
        db.flush()

        d_after = evaluate_entitlement(db, int(u.id))
        assert d_after.qualifying_count == 8
        assert d_after.active_count == 6
        assert d_after.contribution_level.badge_key.value == "adventurer"
        assert d_after.contribution_level.level == "Adventurer"
        assert d_after.contribution_level.next_level == "Trailblazer"

        # Promote up to 20 ACTIVE -> Trail Master (next_level = None)
        for i in range(14):
            db.add(
                Upload(
                    id=uuid4(),
                    user_id=int(u.id),
                    filename=f"master_{i}.gpx",
                    original_ref=f"uploads/m_{i}.gpx",
                    file_sha256=f"sm_{i}",
                    normalized_fingerprint=f"fm_{i}",
                    status=UploadStatus.ACTIVE.value,
                    overall_difficulty=2,
                )
            )
        db.flush()

        d_master = evaluate_entitlement(db, int(u.id))
        assert d_master.active_count == 20
        assert d_master.contribution_level.badge_key.value == "trail_master"
        assert d_master.contribution_level.level == "Trail Master"
        assert d_master.contribution_level.next_level is None
