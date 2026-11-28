"""Real-PostgreSQL Testcontainers integration tests for T-012 (Worker Infra, Fencing & Recovery).

Independently verifies every T-012 acceptance criterion against a live PostGIS/pgRouting
PostgreSQL database migrated via Alembic ``upgrade head`` (including native Procrastinate 3
schema):

- Transactional enqueue & rollback atomicity (``AC-58``–``AC-60`` queue infra): same-connection
  SQLAlchemy commit/rollback for ``uploads``, ``batch_files``, ``emails``, and ``maintenance``,
  plus duplicate ``queueing_lock`` rejection (``AlreadyEnqueued``).
- Priority queues (``AC-90``): ``user_uploads`` (priority 100) dequeued ahead of queued
  ``batch_files`` (priority 10) by a live Procrastinate worker without preempting an in-flight
  batch file transaction.
- Worker crash mid-``PROCESSING`` recovery & healthy long-running non-reclamation
  (``AC-63``, ``AC-79``): abandoned leases reclaimed to ``RETRY`` and recovered to
  ``ACTIVE``/``COMPLETED`` without duplicate graph writes; healthy long-running jobs renewing
  via ``LeaseHeartbeatThread`` never reclaimed even when ``processing_started_at`` exceeds lease;
  aged orphaned ``PENDING``/``RETRY`` rows re-enqueued via indexed ``queueing_lock``; attempt
  exhaustion transitions to ``TECHNICAL_FAILED`` (uploads, preserving credit) / ``FAILED``
  (batch_files) with post-commit ``OperationalAlertHook`` dispatch and zero PII.
- Universal stale-worker fencing (``AC-80``): every transition on ``uploads`` (``ACTIVE``,
  ``REJECTED``, ``RETRY``, ``TECHNICAL_FAILED``) and ``batch_files`` (``COMPLETED``,
  ``SKIPPED``, ``RETRY``, ``FAILED``) plus lease renewals fenced by ``active_attempt_id``,
  raising ``StaleAttemptError`` and rolling back ``pre_commit_work`` side effects.
"""

from __future__ import annotations

import time
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from geoalchemy2.elements import WKTElement
from procrastinate import exceptions as procrastinate_exceptions
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.contracts.common import BatchFileStatus, RejectionCode, UploadStatus
from app.core.config import Settings
from app.core.models import BatchFile, BatchImport, Track, Upload, User
from app.workers.app import (
    ALL_WORKER_QUEUES,
    PRIORITY_BATCH_FILE,
    PRIORITY_EMAIL,
    PRIORITY_MAINTENANCE,
    PRIORITY_USER_UPLOAD,
    QUEUE_BATCH_FILES,
    QUEUE_EMAILS,
    QUEUE_MAINTENANCE,
    QUEUE_USER_UPLOADS,
    WorkerTaskHandlers,
    batch_email_queueing_lock,
    batch_file_queueing_lock,
    enqueue_batch_email,
    enqueue_batch_file_ingestion,
    enqueue_maintenance_job,
    enqueue_upload_ingestion,
    get_worker_settings,
    run_worker,
    upload_queueing_lock,
)
from app.workers.lease import (
    BatchFileTerminalOrRetryStatus,
    LeaseHeartbeatThread,
    StaleAttemptError,
    TechnicalFailureAlert,
    UploadTerminalOrRetryStatus,
    claim_batch_file_attempt,
    claim_upload_attempt,
    mark_batch_file_completed,
    mark_upload_active,
    renew_batch_file_lease,
    renew_upload_lease,
    transition_batch_file_fenced,
    transition_upload_fenced,
)
from app.workers.reconciler import reconcile_stalled_jobs
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _clear_worker_settings_cache() -> Generator[None, None, None]:
    """Ensure cached WorkerSettings never leak across tests."""
    get_worker_settings.cache_clear()
    yield
    get_worker_settings.cache_clear()


@pytest.fixture(scope="module")
def worker_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Upgrade the Testcontainers PostGIS/pgRouting database to Alembic head."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(worker_db_engine: Engine) -> sessionmaker[Session]:
    """Reset worker/domain/Procrastinate tables before each test."""
    with worker_db_engine.begin() as conn:
        conn.execute(
            text(
                """
                TRUNCATE TABLE
                    edge_contributions,
                    ingestion_runs,
                    batch_files,
                    batch_imports,
                    uploads,
                    tracks,
                    edges,
                    nodes,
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
    return sessionmaker(
        bind=worker_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _create_user(
    db: Session,
    *,
    username: str = "WorkerRider",
    email: str = "worker.rider@example.com",
    user_type: str = "regular",
) -> User:
    user = User(
        username=username,
        email=email,
        first_name="Avi",
        last_name="Trail",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA",
        user_type=user_type,
        preferred_language="he",
    )
    db.add(user)
    db.flush()
    return user


def _create_upload(
    db: Session,
    *,
    user_id: int,
    status: str = UploadStatus.PENDING.value,
    suffix: str = "u",
    accepted_at: datetime | None = None,
    attempt_count: int = 0,
    active_attempt_id: UUID | None = None,
    processing_started_at: datetime | None = None,
    last_heartbeat_at: datetime | None = None,
    lease_expires_at: datetime | None = None,
) -> Upload:
    upload = Upload(
        id=uuid4(),
        user_id=user_id,
        filename=f"track_{suffix}.gpx",
        original_ref=f"uploads/track_{suffix}_{uuid4().hex}.gpx",
        file_sha256=f"sha_{suffix}_{uuid4().hex}",
        normalized_fingerprint=f"fp_{suffix}_{uuid4().hex}",
        status=status,
        overall_difficulty=2 if status != UploadStatus.DRAFT.value else None,
        accepted_at=accepted_at,
        attempt_count=attempt_count,
        active_attempt_id=active_attempt_id,
        processing_started_at=processing_started_at,
        last_heartbeat_at=last_heartbeat_at,
        lease_expires_at=lease_expires_at,
    )
    db.add(upload)
    db.flush()
    return upload


def _create_batch_and_files(
    db: Session,
    *,
    admin_id: int,
    count: int,
    status: str = BatchFileStatus.PENDING.value,
    started_at: datetime | None = None,
    prefix: str = "batch",
) -> tuple[BatchImport, list[BatchFile]]:
    batch = BatchImport(
        id=uuid4(),
        initiated_by=admin_id,
        source="server",
        status="RUNNING",
        total_files=count,
    )
    if started_at is not None:
        batch.started_at = started_at
    db.add(batch)
    db.flush()

    files: list[BatchFile] = []
    for idx in range(count):
        bf = BatchFile(
            batch_id=batch.id,
            source_ref=f"batch/{prefix}_{idx}_{uuid4().hex}.gpx",
            status=status,
            started_at=started_at,
        )
        db.add(bf)
        files.append(bf)
    db.flush()
    return batch, files


def _insert_dummy_track_and_bump_revision(db: Session, track_id: str) -> None:
    """Simulate a real graph write + revision increment inside a worker transaction."""
    db.add(
        Track(
            id=track_id,
            normalized_geom=WKTElement(
                "MULTILINESTRING((35.0 32.6, 35.01 32.61))",
                srid=4326,
            ),
        )
    )
    db.flush()
    db.execute(text("UPDATE graph_metadata SET revision = revision + 1 WHERE id = 1"))


def _get_graph_revision(db: Session) -> int:
    return int(db.execute(text("SELECT revision FROM graph_metadata WHERE id = 1")).scalar_one())


def _count_tracks(db: Session) -> int:
    return int(db.execute(text("SELECT COUNT(*) FROM tracks")).scalar_one())


def _fetch_jobs_by_lock(db: Session, lock: str) -> list[dict[str, Any]]:
    rows = db.execute(
        text(
            """
            SELECT id, queue_name, task_name, priority, status, queueing_lock, args
            FROM procrastinate_jobs
            WHERE queueing_lock = :lock
            ORDER BY id ASC
            """
        ),
        {"lock": lock},
    ).mappings().all()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 1. Transactional Enqueue, Rollback Atomicity & Duplicate queueing_lock
# ---------------------------------------------------------------------------


def test_transactional_enqueue_commit_rollback_and_queueing_lock(
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="EnqueueUser", email="enqueue@example.com")
        admin = _create_user(
            db,
            username="EnqueueAdmin",
            email="enqueue.admin@example.com",
            user_type="system",
        )
        upload_commit = _create_upload(
            db, user_id=user.id, status=UploadStatus.DRAFT.value, suffix="commit"
        )
        upload_rollback = _create_upload(
            db, user_id=user.id, status=UploadStatus.DRAFT.value, suffix="rollback"
        )
        batch, batch_files = _create_batch_and_files(db, admin_id=admin.id, count=2, prefix="tx")
        u_commit_id = upload_commit.id
        u_rollback_id = upload_rollback.id
        bf_commit_id = batch_files[0].id
        bf_rollback_id = batch_files[1].id
        batch_id = batch.id

    # (a) Same-connection atomic commit for upload, batch_file, email, and maintenance
    with db_session_factory() as db, db.begin():
        row_u = db.get(Upload, u_commit_id)
        assert row_u is not None
        row_u.status = UploadStatus.PENDING.value
        row_u.overall_difficulty = 2
        row_u.accepted_at = datetime.now(UTC)
        db.flush()

        u_job_id = enqueue_upload_ingestion(db, u_commit_id)
        bf_job_id = enqueue_batch_file_ingestion(db, bf_commit_id)
        email_job_id = enqueue_batch_email(db, batch_id)
        maint_job_id = enqueue_maintenance_job(db, queueing_lock="maint:test")

    with db_session_factory() as db:
        u_jobs = _fetch_jobs_by_lock(db, upload_queueing_lock(u_commit_id))
        assert len(u_jobs) == 1
        assert u_jobs[0]["id"] == u_job_id
        assert u_jobs[0]["queue_name"] == QUEUE_USER_UPLOADS
        assert u_jobs[0]["priority"] == PRIORITY_USER_UPLOAD
        assert u_jobs[0]["status"] == "todo"

        bf_jobs = _fetch_jobs_by_lock(db, batch_file_queueing_lock(bf_commit_id))
        assert len(bf_jobs) == 1
        assert bf_jobs[0]["id"] == bf_job_id
        assert bf_jobs[0]["queue_name"] == QUEUE_BATCH_FILES
        assert bf_jobs[0]["priority"] == PRIORITY_BATCH_FILE
        assert bf_jobs[0]["status"] == "todo"

        email_jobs = _fetch_jobs_by_lock(db, batch_email_queueing_lock(batch_id))
        assert len(email_jobs) == 1
        assert email_jobs[0]["id"] == email_job_id
        assert email_jobs[0]["queue_name"] == QUEUE_EMAILS
        assert email_jobs[0]["priority"] == PRIORITY_EMAIL

        maint_jobs = _fetch_jobs_by_lock(db, "maint:test")
        assert len(maint_jobs) == 1
        assert maint_jobs[0]["id"] == maint_job_id
        assert maint_jobs[0]["queue_name"] == QUEUE_MAINTENANCE
        assert maint_jobs[0]["priority"] == PRIORITY_MAINTENANCE

    # (b) Same-connection atomic rollback -> zero phantom jobs & domain state restored
    with (
        pytest.raises(RuntimeError, match="Simulated post-enqueue DB failure"),
        db_session_factory() as db,
        db.begin(),
    ):
        row_rb = db.get(Upload, u_rollback_id)
        assert row_rb is not None
        row_rb.status = UploadStatus.PENDING.value
        row_rb.overall_difficulty = 3
        db.flush()
        enqueue_upload_ingestion(db, u_rollback_id)
        enqueue_batch_file_ingestion(db, bf_rollback_id)
        raise RuntimeError("Simulated post-enqueue DB failure")

    with db_session_factory() as db:
        reloaded_rb = db.get(Upload, u_rollback_id)
        assert reloaded_rb is not None
        assert reloaded_rb.status == UploadStatus.DRAFT.value
        assert _fetch_jobs_by_lock(db, upload_queueing_lock(u_rollback_id)) == []
        assert _fetch_jobs_by_lock(db, batch_file_queueing_lock(bf_rollback_id)) == []

    # (c) Duplicate queueing_lock raises AlreadyEnqueued and creates zero duplicate todo jobs
    with db_session_factory() as db, db.begin():
        with pytest.raises(procrastinate_exceptions.AlreadyEnqueued), db.begin_nested():
            enqueue_upload_ingestion(db, u_commit_id)
        with pytest.raises(procrastinate_exceptions.AlreadyEnqueued), db.begin_nested():
            enqueue_batch_file_ingestion(db, bf_commit_id)

    with db_session_factory() as db:
        assert len(_fetch_jobs_by_lock(db, upload_queueing_lock(u_commit_id))) == 1
        assert len(_fetch_jobs_by_lock(db, batch_file_queueing_lock(bf_commit_id))) == 1


# ---------------------------------------------------------------------------
# 2. Priority Queues (AC-90): user_uploads ahead of queued batch_files
# ---------------------------------------------------------------------------


def test_ac90_user_upload_priority_ahead_of_queued_batch_files_without_preemption(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="PriorityRider", email="priority@example.com")
        admin = _create_user(
            db,
            username="PriorityAdmin",
            email="priority.admin@example.com",
            user_type="system",
        )
        priority_upload = _create_upload(
            db,
            user_id=user.id,
            status=UploadStatus.PENDING.value,
            suffix="prio_user",
            accepted_at=datetime.now(UTC),
        )
        _, batch_files = _create_batch_and_files(db, admin_id=admin.id, count=3, prefix="prio")
        bf1_id, bf2_id, bf3_id = [bf.id for bf in batch_files]
        upload_id = priority_upload.id

        # Enqueue all 3 batch files FIRST while worker is paused
        for bf_id in (bf1_id, bf2_id, bf3_id):
            enqueue_batch_file_ingestion(db, bf_id)

    execution_log: list[tuple[str, str | int]] = []
    bf1_started_and_completed_uninterrupted = [False]

    def _handle_batch_file(sf: Any, batch_file_id: int) -> None:
        execution_log.append(("batch_file_start", batch_file_id))
        if batch_file_id == bf1_id:
            # Enqueue the high-priority user upload WHILE bf1 is actively running in-flight
            with sf() as s, s.begin():
                enqueue_upload_ingestion(s, upload_id)
            bf1_started_and_completed_uninterrupted[0] = True
        execution_log.append(("batch_file_done", batch_file_id))

    def _handle_upload(_sf: Any, uid: UUID) -> None:
        execution_log.append(("upload_start", str(uid)))
        execution_log.append(("upload_done", str(uid)))

    core_settings = Settings(app_env="test", database_url=postgres_db_url)
    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=core_settings,
        session_factory=db_session_factory,
        handlers=WorkerTaskHandlers(
            on_ingest_upload=_handle_upload,
            on_ingest_batch_file=_handle_batch_file,
        ),
    )

    assert bf1_started_and_completed_uninterrupted[0] is True
    # bf1 completes without preemption; user upload jumps strictly ahead of queued bf2 & bf3
    assert execution_log == [
        ("batch_file_start", bf1_id),
        ("batch_file_done", bf1_id),
        ("upload_start", str(upload_id)),
        ("upload_done", str(upload_id)),
        ("batch_file_start", bf2_id),
        ("batch_file_done", bf2_id),
        ("batch_file_start", bf3_id),
        ("batch_file_done", bf3_id),
    ]


# ---------------------------------------------------------------------------
# 3. Worker Crash Mid-PROCESSING Recovery Without Duplicate Writes (AC-63/79)
# ---------------------------------------------------------------------------


def test_ac63_ac79_abandoned_processing_reclaimed_and_recovered_without_duplicates(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime.now(UTC) - timedelta(minutes=2)
    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="CrashRider", email="crash@example.com")
        admin = _create_user(
            db,
            username="CrashAdmin",
            email="crash.admin@example.com",
            user_type="system",
        )
        upload = _create_upload(
            db,
            user_id=user.id,
            status=UploadStatus.PENDING.value,
            suffix="crash",
            accepted_at=t0,
        )
        _, batch_files = _create_batch_and_files(
            db, admin_id=admin.id, count=1, started_at=t0, prefix="crash"
        )
        upload_id = upload.id
        bf_id = batch_files[0].id
        u_job_1 = enqueue_upload_ingestion(db, upload_id)
        bf_job_1 = enqueue_batch_file_ingestion(db, bf_id)

    # Worker 1 claims both rows with short 5s lease, simulates Procrastinate 'doing' jobs
    with db_session_factory() as db, db.begin():
        u_claim_1 = claim_upload_attempt(db, upload_id, lease_duration_s=5.0, now=t0)
        bf_claim_1 = claim_batch_file_attempt(db, bf_id, lease_duration_s=5.0, now=t0)
        assert u_claim_1.claimed and u_claim_1.attempt_count == 1
        assert bf_claim_1.claimed and bf_claim_1.attempt_count == 1
        db.execute(
            text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id IN (:j1, :j2)"),
            {"j1": u_job_1, "j2": bf_job_1},
        )

    # Simulate Worker 1 partial graph write that rolls back when worker crashes mid-PROCESSING
    with (
        pytest.raises(RuntimeError, match="Worker SIGKILL mid-transaction"),
        db_session_factory() as db,
        db.begin(),
    ):
        _insert_dummy_track_and_bump_revision(db, "partial_crashed_track")
        raise RuntimeError("Worker SIGKILL mid-transaction")

    with db_session_factory() as db:
        assert _count_tracks(db) == 0
        assert _get_graph_revision(db) == 0

    # Lease expires -> reconciler reclaims both abandoned PROCESSING rows to RETRY & re-enqueues
    after_expiry = t0 + timedelta(seconds=10)
    rec = reconcile_stalled_jobs(db_session_factory, now=after_expiry)
    assert rec.reclaimed_upload_ids == (upload_id,)
    assert rec.reclaimed_batch_file_ids == (bf_id,)
    assert rec.exhausted_upload_ids == ()
    assert rec.exhausted_batch_file_ids == ()
    assert len(rec.reenqueued_job_ids) == 2

    with db_session_factory() as db:
        u_row = db.get(Upload, upload_id)
        bf_row = db.get(BatchFile, bf_id)
        assert u_row is not None and u_row.status == UploadStatus.RETRY.value
        assert u_row.active_attempt_id is None and u_row.lease_expires_at is None
        assert bf_row is not None and bf_row.status == BatchFileStatus.RETRY.value
        assert bf_row.active_attempt_id is None and bf_row.lease_expires_at is None

    # Healthy Worker 2 consumes re-enqueued jobs and completes both cleanly via fenced transitions
    def _recover_upload(sf: Any, uid: UUID) -> None:
        with sf() as s, s.begin():
            claim = claim_upload_attempt(s, uid, lease_duration_s=60.0)
            assert claim.claimed and claim.attempt_id is not None
            attempt_id = claim.attempt_id
        with sf() as s, s.begin():
            track_id = f"recovered_upload_{uid.hex}"
            mark_upload_active(
                s,
                uid,
                attempt_id,
                track_id=track_id,
                pre_commit_work=lambda sess: _insert_dummy_track_and_bump_revision(sess, track_id),
            )

    def _recover_batch_file(sf: Any, batch_file_id: int) -> None:
        with sf() as s, s.begin():
            claim = claim_batch_file_attempt(s, batch_file_id, lease_duration_s=60.0)
            assert claim.claimed and claim.attempt_id is not None
            attempt_id = claim.attempt_id
        with sf() as s, s.begin():
            track_id = f"recovered_bf_{batch_file_id}"
            mark_batch_file_completed(
                s,
                batch_file_id,
                attempt_id,
                track_id=track_id,
                pre_commit_work=lambda sess: _insert_dummy_track_and_bump_revision(sess, track_id),
            )

    run_worker(
        queues=ALL_WORKER_QUEUES,
        concurrency=1,
        wait=False,
        install_signal_handlers=False,
        core_settings=Settings(app_env="test", database_url=postgres_db_url),
        session_factory=db_session_factory,
        handlers=WorkerTaskHandlers(
            on_ingest_upload=_recover_upload,
            on_ingest_batch_file=_recover_batch_file,
        ),
    )

    with db_session_factory() as db:
        u_final = db.get(Upload, upload_id)
        bf_final = db.get(BatchFile, bf_id)
        assert u_final is not None
        assert u_final.status == UploadStatus.ACTIVE.value
        assert u_final.attempt_count == 2
        assert u_final.active_attempt_id is None
        assert bf_final is not None
        assert bf_final.status == BatchFileStatus.COMPLETED.value
        assert bf_final.attempt_count == 2
        assert bf_final.active_attempt_id is None
        assert _count_tracks(db) == 2
        assert _get_graph_revision(db) == 2


# ---------------------------------------------------------------------------
# 4. Healthy Long-Running Job + LeaseHeartbeatThread Not Reclaimed (AC-79)
# ---------------------------------------------------------------------------


def test_ac79_healthy_long_running_job_heartbeat_prevents_reclamation(
    db_session_factory: sessionmaker[Session],
) -> None:
    old_start = datetime.now(UTC) - timedelta(minutes=15)
    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="LongRunner", email="long@example.com")
        admin = _create_user(
            db,
            username="LongAdmin",
            email="long.admin@example.com",
            user_type="system",
        )
        upload = _create_upload(db, user_id=user.id, status=UploadStatus.PENDING.value, suffix="hb")
        _, batch_files = _create_batch_and_files(db, admin_id=admin.id, count=1, prefix="hb")
        upload_id = upload.id
        bf_id = batch_files[0].id

        u_claim = claim_upload_attempt(db, upload_id, lease_duration_s=3.0)
        bf_claim = claim_batch_file_attempt(db, bf_id, lease_duration_s=3.0)
        assert u_claim.claimed and u_claim.attempt_id is not None
        assert bf_claim.claimed and bf_claim.attempt_id is not None
        u_attempt = u_claim.attempt_id
        bf_attempt = bf_claim.attempt_id

        # Backdate processing_started_at to 15 minutes ago (far older than 3s lease!)
        db.execute(
            text("UPDATE uploads SET processing_started_at = :old WHERE id = :id"),
            {"old": old_start, "id": upload_id},
        )
        db.execute(
            text("UPDATE batch_files SET processing_started_at = :old WHERE id = :id"),
            {"old": old_start, "id": bf_id},
        )

    # Real LeaseHeartbeatThread renews both leases periodically in PostgreSQL
    with (
        LeaseHeartbeatThread(
            db_session_factory,
            entity_type="upload",
            entity_id=upload_id,
            attempt_id=u_attempt,
            lease_duration_s=3.0,
            heartbeat_interval_s=0.15,
        ) as u_hb,
        LeaseHeartbeatThread(
            db_session_factory,
            entity_type="batch_file",
            entity_id=bf_id,
            attempt_id=bf_attempt,
            lease_duration_s=3.0,
            heartbeat_interval_s=0.15,
        ) as bf_hb,
    ):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (
            u_hb.renewals_succeeded < 2 or bf_hb.renewals_succeeded < 2
        ):
            time.sleep(0.05)

        assert u_hb.renewals_succeeded >= 2
        assert bf_hb.renewals_succeeded >= 2
        assert u_hb.lease_lost is False
        assert bf_hb.lease_lost is False

        # Reconciler runs with live DB now() -> MUST NOT reclaim either healthy long-running job
        rec = reconcile_stalled_jobs(db_session_factory)
        assert rec.reclaimed_upload_ids == ()
        assert rec.reclaimed_batch_file_ids == ()
        assert rec.skipped_healthy_uploads == 1
        assert rec.skipped_healthy_batch_files == 1

    with db_session_factory() as db, db.begin():
        u_row = db.get(Upload, upload_id)
        bf_row = db.get(BatchFile, bf_id)
        assert u_row is not None
        assert u_row.status == UploadStatus.PROCESSING.value
        assert u_row.active_attempt_id == u_attempt
        assert u_row.processing_started_at == old_start
        assert bf_row is not None
        assert bf_row.status == BatchFileStatus.PROCESSING.value
        assert bf_row.active_attempt_id == bf_attempt
        assert bf_row.processing_started_at == old_start

        # Both healthy attempts complete cleanly
        mark_upload_active(db, upload_id, u_attempt)
        mark_batch_file_completed(db, bf_id, bf_attempt)

    # Verify heartbeat detects lease loss immediately if another attempt takes over
    with db_session_factory() as db, db.begin():
        u2 = _create_upload(db, user_id=user.id, status=UploadStatus.PENDING.value, suffix="lost")
        u2_id = u2.id
        c2 = claim_upload_attempt(db, u2_id, lease_duration_s=10.0)
        assert c2.claimed and c2.attempt_id is not None
        old_attempt = c2.attempt_id
        # Simulate another worker owning a newer attempt_id
        db.execute(
            text("UPDATE uploads SET active_attempt_id = :new_att WHERE id = :id"),
            {"new_att": uuid4(), "id": u2_id},
        )

    with LeaseHeartbeatThread(
        db_session_factory,
        entity_type="upload",
        entity_id=u2_id,
        attempt_id=old_attempt,
        lease_duration_s=10.0,
        heartbeat_interval_s=0.1,
    ) as lost_hb:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not lost_hb.lease_lost:
            time.sleep(0.05)
        assert lost_hb.lease_lost is True


# ---------------------------------------------------------------------------
# 5. Orphaned PENDING/RETRY Re-Enqueue, Exhaustion & Post-Commit Alerts
# ---------------------------------------------------------------------------


class _PostCommitAlertSpy:
    """OperationalAlertHook verifying DB exhaustion committed BEFORE emit() executes."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory
        self.alerts: list[TechnicalFailureAlert] = []

    def emit(self, alert: TechnicalFailureAlert) -> None:
        with self._sf() as check_db:
            if alert.entity_type == "upload":
                row = check_db.get(Upload, UUID(alert.entity_id))
                assert row is not None
                assert row.status == UploadStatus.TECHNICAL_FAILED.value
            else:
                bf = check_db.get(BatchFile, int(alert.entity_id))
                assert bf is not None
                assert bf.status == BatchFileStatus.FAILED.value
        self.alerts.append(alert)


def test_ac63_orphan_reenqueue_and_exhaustion_alerts_post_commit(
    db_session_factory: sessionmaker[Session],
) -> None:
    now = datetime.now(UTC)
    aged = now - timedelta(minutes=10)
    fresh = now - timedelta(seconds=5)

    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="SecretRiderName", email="secret.pii@example.com")
        admin = _create_user(
            db,
            username="AlertAdmin",
            email="alert.admin@example.com",
            user_type="system",
        )

        # 1. Aged orphaned PENDING upload (no Procrastinate job) -> should be re-enqueued
        orphan_upload = _create_upload(
            db,
            user_id=user.id,
            status=UploadStatus.PENDING.value,
            suffix="aged_orphan",
            accepted_at=aged,
        )
        # 2. Fresh PENDING upload (within 30s grace) -> must NOT be re-enqueued
        fresh_upload = _create_upload(
            db,
            user_id=user.id,
            status=UploadStatus.PENDING.value,
            suffix="fresh_pending",
            accepted_at=fresh,
        )
        # 3. Exhausted abandoned PROCESSING upload (attempt_count == 5) -> TECHNICAL_FAILED + alert
        exhausted_upload = _create_upload(
            db,
            user_id=user.id,
            status=UploadStatus.PROCESSING.value,
            suffix="exhausted",
            accepted_at=aged,
            attempt_count=5,
            active_attempt_id=uuid4(),
            processing_started_at=aged,
            last_heartbeat_at=aged,
            lease_expires_at=now - timedelta(seconds=30),
        )

        # 4. Aged orphaned RETRY batch_file + 5. Exhausted abandoned PROCESSING batch_file
        _, bfs = _create_batch_and_files(
            db, admin_id=admin.id, count=2, status=BatchFileStatus.RETRY.value, started_at=aged
        )
        orphan_bf = bfs[0]
        exhausted_bf = bfs[1]
        exhausted_bf.status = BatchFileStatus.PROCESSING.value
        exhausted_bf.attempt_count = 5
        exhausted_bf.active_attempt_id = uuid4()
        exhausted_bf.processing_started_at = aged
        exhausted_bf.last_heartbeat_at = aged
        exhausted_bf.lease_expires_at = now - timedelta(seconds=30)
        db.flush()

        orphan_u_id = orphan_upload.id
        fresh_u_id = fresh_upload.id
        exhausted_u_id = exhausted_upload.id
        orphan_bf_id = orphan_bf.id
        exhausted_bf_id = exhausted_bf.id

    spy = _PostCommitAlertSpy(db_session_factory)
    rec1 = reconcile_stalled_jobs(
        db_session_factory,
        max_attempts=5,
        pending_grace_s=30.0,
        now=now,
        alert_hook=spy,
    )

    assert rec1.reenqueued_upload_ids == (orphan_u_id,)
    assert rec1.reenqueued_batch_file_ids == (orphan_bf_id,)
    assert rec1.exhausted_upload_ids == (exhausted_u_id,)
    assert rec1.exhausted_batch_file_ids == (exhausted_bf_id,)
    assert rec1.reclaimed_upload_ids == ()
    assert rec1.reclaimed_batch_file_ids == ()
    assert rec1.alerts_dispatched == 2
    assert rec1.alerts_failed == 0
    assert len(spy.alerts) == 2

    # Verify zero PII, filenames, or stack traces in operational alert payloads
    by_type = {a.entity_type: a for a in spy.alerts}
    assert by_type["upload"].credit_preserved is True
    assert by_type["upload"].attempt_count == 5
    assert by_type["batch_file"].credit_preserved is False
    assert by_type["batch_file"].attempt_count == 5
    for alert in spy.alerts:
        serialized = repr(alert)
        for forbidden in ("SecretRiderName", "secret.pii@example.com", ".gpx", "Traceback"):
            assert forbidden not in serialized

    with db_session_factory() as db:
        # Fresh upload was untouched; orphans now have indexed queueing_lock todo jobs
        assert _fetch_jobs_by_lock(db, upload_queueing_lock(fresh_u_id)) == []
        assert len(_fetch_jobs_by_lock(db, upload_queueing_lock(orphan_u_id))) == 1
        assert len(_fetch_jobs_by_lock(db, batch_file_queueing_lock(orphan_bf_id))) == 1

        # Exhausted upload retains provisional credit status (TECHNICAL_FAILED)
        ex_u = db.get(Upload, exhausted_u_id)
        ex_bf = db.get(BatchFile, exhausted_bf_id)
        assert ex_u is not None and ex_u.status == UploadStatus.TECHNICAL_FAILED.value
        assert ex_u.active_attempt_id is None and ex_u.processed_at is not None
        assert ex_bf is not None and ex_bf.status == BatchFileStatus.FAILED.value
        assert ex_bf.active_attempt_id is None and ex_bf.finished_at is not None

    # Second immediate reconciliation pass is completely idempotent (zero duplicate enqueues/alerts)
    rec2 = reconcile_stalled_jobs(
        db_session_factory,
        max_attempts=5,
        pending_grace_s=30.0,
        now=now,
        alert_hook=spy,
    )
    assert rec2.reenqueued_upload_ids == ()
    assert rec2.reenqueued_batch_file_ids == ()
    assert rec2.exhausted_upload_ids == ()
    assert rec2.exhausted_batch_file_ids == ()
    assert rec2.alerts_dispatched == 0
    assert len(spy.alerts) == 2


# ---------------------------------------------------------------------------
# 6. Universal Stale-Worker Fencing Across EVERY Transition (AC-80)
# ---------------------------------------------------------------------------


def test_ac80_universal_stale_worker_fencing_uploads_and_batch_files(
    db_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime.now(UTC) - timedelta(minutes=1)
    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="FenceRider", email="fence@example.com")
        admin = _create_user(
            db,
            username="FenceAdmin",
            email="fence.admin@example.com",
            user_type="system",
        )
        upload = _create_upload(db, user_id=user.id, status=UploadStatus.PENDING.value, suffix="f")
        _, bfs = _create_batch_and_files(db, admin_id=admin.id, count=1, prefix="f")
        upload_id = upload.id
        bf_id = bfs[0].id

        # Worker A claims both with short 5s lease
        u_claim_a = claim_upload_attempt(db, upload_id, lease_duration_s=5.0, now=t0)
        bf_claim_a = claim_batch_file_attempt(db, bf_id, lease_duration_s=5.0, now=t0)
        assert u_claim_a.claimed and u_claim_a.attempt_id is not None
        assert bf_claim_a.claimed and bf_claim_a.attempt_id is not None
        u_attempt_a = u_claim_a.attempt_id
        bf_attempt_a = bf_claim_a.attempt_id

    # Lease expires -> reconciler reclaims -> Worker B claims both with fresh attempt_b
    reconcile_stalled_jobs(db_session_factory, now=t0 + timedelta(seconds=10))

    with db_session_factory() as db, db.begin():
        u_claim_b = claim_upload_attempt(db, upload_id, lease_duration_s=120.0)
        bf_claim_b = claim_batch_file_attempt(db, bf_id, lease_duration_s=120.0)
        assert u_claim_b.claimed and u_claim_b.attempt_id is not None
        assert bf_claim_b.claimed and bf_claim_b.attempt_id is not None
        u_attempt_b = u_claim_b.attempt_id
        bf_attempt_b = bf_claim_b.attempt_id
        assert u_attempt_b != u_attempt_a
        assert bf_attempt_b != bf_attempt_a

    # Part A: Stale Worker A attempts ALL 4 upload transitions + lease renewal -> all fenced!
    with db_session_factory() as db, db.begin():
        assert renew_upload_lease(db, upload_id, u_attempt_a) is False

        upload_targets: tuple[UploadTerminalOrRetryStatus, ...] = (
            "ACTIVE",
            "REJECTED",
            "RETRY",
            "TECHNICAL_FAILED",
        )
        for idx, target_status in enumerate(upload_targets):
            stale_track_id = f"stale_upload_track_{idx}"
            with pytest.raises(StaleAttemptError) as exc_u:
                transition_upload_fenced(
                    db,
                    upload_id,
                    u_attempt_a,
                    target_status,
                    track_id=stale_track_id if target_status == "ACTIVE" else None,
                    rejection_code=(
                        RejectionCode.QUALITY_RULE_FAILED
                        if target_status == "REJECTED"
                        else None
                    ),
                    pre_commit_work=lambda sess, tid=stale_track_id: (  # type: ignore[misc]
                        _insert_dummy_track_and_bump_revision(sess, tid)
                    ),
                )
            assert exc_u.value.entity_type == "upload"
            assert exc_u.value.attempt_id == u_attempt_a
            assert exc_u.value.target_status == target_status

        # Zero stale writes survived savepoint rollback; Worker B still owns PROCESSING row
        assert _count_tracks(db) == 0
        assert _get_graph_revision(db) == 0
        u_row = db.get(Upload, upload_id)
        assert u_row is not None
        assert u_row.status == UploadStatus.PROCESSING.value
        assert u_row.active_attempt_id == u_attempt_b

    # Part B: Stale Worker A attempts ALL 4 batch_file transitions + lease renewal -> all fenced!
    with db_session_factory() as db, db.begin():
        assert renew_batch_file_lease(db, bf_id, bf_attempt_a) is False

        bf_targets: tuple[BatchFileTerminalOrRetryStatus, ...] = (
            "COMPLETED",
            "SKIPPED",
            "RETRY",
            "FAILED",
        )
        for idx, bf_target in enumerate(bf_targets):
            stale_bf_track_id = f"stale_bf_track_{idx}"
            with pytest.raises(StaleAttemptError) as exc_bf:
                transition_batch_file_fenced(
                    db,
                    bf_id,
                    bf_attempt_a,
                    bf_target,
                    track_id=stale_bf_track_id if bf_target == "COMPLETED" else None,
                    pre_commit_work=lambda sess, tid=stale_bf_track_id: (  # type: ignore[misc]
                        _insert_dummy_track_and_bump_revision(sess, tid)
                    ),
                )
            assert exc_bf.value.entity_type == "batch_file"
            assert exc_bf.value.attempt_id == bf_attempt_a
            assert exc_bf.value.target_status == bf_target

        assert _count_tracks(db) == 0
        assert _get_graph_revision(db) == 0
        bf_row = db.get(BatchFile, bf_id)
        assert bf_row is not None
        assert bf_row.status == BatchFileStatus.PROCESSING.value
        assert bf_row.active_attempt_id == bf_attempt_b

    # Worker B (current lease owner) completes BOTH rows cleanly
    with db_session_factory() as db, db.begin():
        mark_upload_active(
            db,
            upload_id,
            u_attempt_b,
            track_id="winner_upload_track",
            pre_commit_work=lambda sess: _insert_dummy_track_and_bump_revision(
                sess, "winner_upload_track"
            ),
        )
        mark_batch_file_completed(
            db,
            bf_id,
            bf_attempt_b,
            track_id="winner_bf_track",
            pre_commit_work=lambda sess: _insert_dummy_track_and_bump_revision(
                sess, "winner_bf_track"
            ),
        )

    with db_session_factory() as db:
        u_final = db.get(Upload, upload_id)
        bf_final = db.get(BatchFile, bf_id)
        assert u_final is not None and u_final.status == UploadStatus.ACTIVE.value
        assert u_final.track_id == "winner_upload_track"
        assert bf_final is not None and bf_final.status == BatchFileStatus.COMPLETED.value
        assert bf_final.track_id == "winner_bf_track"
        assert sorted(db.scalars(select(Track.id)).all()) == [
            "winner_bf_track",
            "winner_upload_track",
        ]
        assert _get_graph_revision(db) == 2
