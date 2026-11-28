"""Real-PostgreSQL, filesystem & FakeS3Client integration tests for T-011.

Independently verifies every T-011 acceptance criterion against a live PostGIS/pgRouting
PostgreSQL database migrated via Alembic ``upgrade head``:

- AC-91: Durable local publication (temp file -> fsync -> atomic os.replace -> dir fsync),
  strict key/symlink traversal rejection, ``.tmp-*`` isolation, and fault injection on local
  storage and S3 (non-200 status / missing ETag / client failure) leaving zero partial files
  and zero DB references.
- AC-92: True 2-connection PostgreSQL concurrency test (``SELECT ... FOR UPDATE`` confirm vs
  ``SELECT ... FOR UPDATE SKIP LOCKED`` draft cleanup), post-commit file unlinking, shared-ref
  and non-draft/batch_files protection, aged orphan cleanup (local + paginated S3) respecting
  ``ORPHAN_FILE_GRACE_MINUTES`` and DB error fail-closed safety, expired session cleanup
  retaining unexpired revoked rows, route_usage cleanup preserving ``CONSUMED`` rows (AC-71),
  and expired idempotency record cleanup.
- AC-88: ``RateLimitMiddleware`` covering all 8 auth/core API endpoints, ``429 RATE_LIMITED``
  envelope + ``Retry-After`` header, untrusted ``X-Forwarded-For`` spoof resistance,
  ``rate_limit`` & concurrent ``concurrency_limit`` FastAPI dependencies, real-PostgreSQL
  ``enforce_active_draft_limit`` (including concurrent serialization), and real-PostgreSQL
  ``set_local_statement_timeout`` cancelling runaway queries (SQLSTATE ``57014``).
"""

from __future__ import annotations

import errno
import hashlib
import os
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.contracts.common import ErrorCode, ReservationState, UploadStatus
from app.contracts.protocols import StoredFileInfo, StoredFileRef
from app.core.errors import AppError, register_error_handlers
from app.core.models import (
    BatchFile,
    BatchImport,
    IdempotencyRecord,
    RouteUsage,
    Upload,
    User,
    UserSession,
)
from app.core.rate_limit import (
    MAX_STATEMENT_TIMEOUT_MS,
    ConcurrencyLimiter,
    RateLimitMiddleware,
    RateLimitSettings,
    SlidingWindowRateLimiter,
    concurrency_limit,
    enforce_active_draft_limit,
    get_rate_limit_settings,
    rate_limit,
    register_rate_limit_exception_handler,
    set_local_statement_timeout,
)
from app.integrations.storage import (
    TMP_FILE_PREFIX,
    FakeS3Client,
    InvalidStorageKeyError,
    LocalFileStorageAdapter,
    S3FileStorageAdapter,
    StorageWriteError,
    get_storage_settings,
)
from app.workers.cleanup_jobs import (
    cleanup_expired_drafts,
    cleanup_expired_idempotency_records,
    cleanup_expired_sessions,
    cleanup_orphan_files,
    cleanup_route_usage,
)
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _clear_t011_settings_caches() -> Generator[None, None, None]:
    """Ensure cached T-011 settings never leak across tests."""
    get_storage_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    yield
    get_storage_settings.cache_clear()
    get_rate_limit_settings.cache_clear()


@pytest.fixture(scope="module")
def storage_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Upgrade the Testcontainers PostGIS/pgRouting database to Alembic head."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(storage_db_engine: Engine) -> sessionmaker[Session]:
    """Reset mutable tables before each test for deterministic isolation."""
    with storage_db_engine.begin() as conn:
        conn.execute(
            text(
                """
                TRUNCATE TABLE
                    idempotency_records,
                    route_usage,
                    batch_files,
                    batch_imports,
                    uploads,
                    sessions,
                    users
                RESTART IDENTITY CASCADE
                """
            )
        )
    return sessionmaker(
        bind=storage_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _create_user(
    db: Session,
    *,
    username: str = "StorageRider",
    email: str = "storage.rider@example.com",
    user_type: str = "regular",
) -> User:
    user = User(
        username=username,
        email=email,
        first_name="Dana",
        last_name="Rider",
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
    original_ref: str,
    status: str,
    draft_expires_at: datetime | None = None,
    suffix: str = "u",
) -> Upload:
    upload = Upload(
        id=uuid4(),
        user_id=user_id,
        filename=f"{suffix}.gpx",
        original_ref=original_ref,
        file_sha256=f"sha_{suffix}_{uuid4().hex}",
        normalized_fingerprint=f"fp_{suffix}_{uuid4().hex}",
        status=status,
        overall_difficulty=2 if status != UploadStatus.DRAFT.value else None,
        rejection_code=(
            "QUALITY_RULE_FAILED" if status == UploadStatus.REJECTED.value else None
        ),
        draft_expires_at=draft_expires_at,
    )
    db.add(upload)
    db.flush()
    return upload


# ---------------------------------------------------------------------------
# AC-91: Durable local publication, fsync sequence & traversal/symlink guards
# ---------------------------------------------------------------------------


def test_ac91_local_durable_publish_fsync_order_and_traversal_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage_root = tmp_path / "storage_root"
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir(parents=True)
    outside_file = outside_dir / "secret.txt"
    outside_file.write_bytes(b"top-secret")

    adapter = LocalFileStorageAdapter(storage_root)

    # Record real syscall ordering while executing genuine os.fsync & os.replace
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def _spied_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def _spied_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        src_path = Path(os.fspath(src))
        dst_path = Path(os.fspath(dst))
        assert src_path.parent == dst_path.parent
        assert src_path.name.startswith(TMP_FILE_PREFIX)
        assert src_path.exists()
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", _spied_fsync)
    monkeypatch.setattr(os, "replace", _spied_replace)

    payload = b"<gpx version='1.1'><trk><name>Carmel</name></trk></gpx>"
    key = "uploads/2026/carmel.gpx"
    ref = adapter.put_durable(key, payload)

    # Verify AC-91 exact order: file fsync -> atomic os.replace -> directory fsync
    assert events == ["fsync", "replace", "fsync"]
    assert ref == StoredFileRef(
        key=key,
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    assert adapter.read_bytes(key) == payload

    # Zero leftover .tmp-* files in destination dir
    dest_dir = storage_root / "uploads" / "2026"
    leftover_tmps = [p for p in dest_dir.iterdir() if p.name.startswith(TMP_FILE_PREFIX)]
    assert leftover_tmps == []

    # Stray .tmp-* files are strictly ignored by list_keys
    stray_tmp = dest_dir / f"{TMP_FILE_PREFIX}in_flight_temp"
    stray_tmp.write_bytes(b"partial")
    listed = adapter.list_keys(prefix="uploads/")
    assert [item.key for item in listed] == [key]

    # Traversal, absolute path, NUL, backslash, and reserved prefix rejections
    bad_keys = (
        "",
        "   ",
        "../escape.gpx",
        "uploads/../../escape.gpx",
        "/etc/passwd",
        "uploads/bad\x00name.gpx",
        "uploads\\backslash.gpx",
        f"uploads/{TMP_FILE_PREFIX}reserved.gpx",
        "uploads//empty.gpx",
    )
    for bad_key in bad_keys:
        with pytest.raises(InvalidStorageKeyError):
            adapter.put_durable(bad_key, b"x")
        with pytest.raises(InvalidStorageKeyError):
            adapter.read_bytes(bad_key)
        with pytest.raises(InvalidStorageKeyError):
            adapter.delete_if_exists(bad_key)

    # Escaping directory symlink and escaping file symlink both rejected
    escape_dir_link = storage_root / "escape_dir"
    escape_dir_link.symlink_to(outside_dir)
    escape_file_link = storage_root / "uploads" / "escape_file.gpx"
    escape_file_link.symlink_to(outside_file)

    with pytest.raises(InvalidStorageKeyError):
        adapter.put_durable("escape_dir/pwned.gpx", b"bad")
    with pytest.raises(InvalidStorageKeyError):
        adapter.read_bytes("escape_dir/secret.txt")
    with pytest.raises(InvalidStorageKeyError):
        adapter.read_bytes("uploads/escape_file.gpx")
    with pytest.raises(InvalidStorageKeyError):
        adapter.put_durable("uploads/escape_file.gpx", b"overwrite")

    assert outside_file.read_bytes() == b"top-secret"


# ---------------------------------------------------------------------------
# AC-91: Fault injection on local storage & S3 leaves zero partial file / DB row
# ---------------------------------------------------------------------------


def test_ac91_fault_injection_local_and_s3_leaves_zero_partial_files_and_zero_db_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="FaultUser", email="fault@example.com")
        user_id = user.id

    def _publish_then_insert(
        adapter: LocalFileStorageAdapter | S3FileStorageAdapter,
        key: str,
        data: bytes,
    ) -> StoredFileRef:
        """Simulate AC-91 validate flow: durable storage publish BEFORE DB insert."""
        ref = adapter.put_durable(key, data)
        with db_session_factory() as db, db.begin():
            _create_upload(
                db,
                user_id=user_id,
                original_ref=ref.key,
                status=UploadStatus.DRAFT.value,
                draft_expires_at=datetime.now(UTC) + timedelta(hours=1),
                suffix="ok",
            )
        return ref

    # 1. Local fault injection during os.fsync
    local_root = tmp_path / "local_faults"
    local_adapter = LocalFileStorageAdapter(local_root)
    real_fsync = os.fsync

    def _failing_fsync(_fd: int) -> None:
        raise OSError(errno.EIO, "Simulated disk I/O error on fsync")

    monkeypatch.setattr(os, "fsync", _failing_fsync)
    with pytest.raises(StorageWriteError) as exc_fsync:
        _publish_then_insert(local_adapter, "uploads/fsync_fail.gpx", b"gpx-data")
    assert exc_fsync.value.status_code == 503
    assert exc_fsync.value.code == ErrorCode.STORAGE_FAILURE.value
    monkeypatch.setattr(os, "fsync", real_fsync)

    assert not (local_root / "uploads" / "fsync_fail.gpx").exists()
    assert list((local_root / "uploads").glob(f"{TMP_FILE_PREFIX}*")) == []

    # 2. Local fault injection during os.replace
    real_replace = os.replace

    def _failing_replace(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise OSError(errno.EXDEV, "Simulated rename failure")

    monkeypatch.setattr(os, "replace", _failing_replace)
    with pytest.raises(StorageWriteError):
        _publish_then_insert(local_adapter, "uploads/replace_fail.gpx", b"gpx-data")
    monkeypatch.setattr(os, "replace", real_replace)

    assert not (local_root / "uploads" / "replace_fail.gpx").exists()
    assert list((local_root / "uploads").glob(f"{TMP_FILE_PREFIX}*")) == []

    # 3. S3 fault injection: non-200 status, missing ETag, and client exception
    fake_s3 = FakeS3Client()
    s3_adapter = S3FileStorageAdapter(fake_s3, bucket="ontrack-test", prefix="env")

    fake_s3.put_status_code = 500
    with pytest.raises(StorageWriteError):
        _publish_then_insert(s3_adapter, "uploads/s3_500.gpx", b"gpx-s3")
    fake_s3.put_status_code = 200

    fake_s3.omit_etag = True
    with pytest.raises(StorageWriteError):
        _publish_then_insert(s3_adapter, "uploads/s3_no_etag.gpx", b"gpx-s3")
    fake_s3.omit_etag = False

    fake_s3.fail_put_with = RuntimeError("Simulated S3 timeout")
    with pytest.raises(StorageWriteError):
        _publish_then_insert(s3_adapter, "uploads/s3_exc.gpx", b"gpx-s3")
    fake_s3.fail_put_with = None

    assert fake_s3.object_count() == 0

    # Zero DB rows were created across all 5 storage failures
    with db_session_factory() as db:
        assert db.scalars(select(Upload)).all() == []

    # Retry after fault clears succeeds cleanly and persists both file and DB reference
    ok_ref = _publish_then_insert(s3_adapter, "uploads/s3_retry_ok.gpx", b"valid-gpx-payload")
    assert s3_adapter.read_bytes(ok_ref.key) == b"valid-gpx-payload"
    with db_session_factory() as db:
        rows = db.scalars(select(Upload)).all()
        assert len(rows) == 1
        assert rows[0].original_ref == "uploads/s3_retry_ok.gpx"


# ---------------------------------------------------------------------------
# AC-92: True concurrent confirm (FOR UPDATE) vs cleanup (FOR UPDATE SKIP LOCKED)
# ---------------------------------------------------------------------------


def test_ac92_concurrent_draft_cleanup_skips_confirming_row_with_real_postgres_locks(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    storage = LocalFileStorageAdapter(tmp_path / "concurrent_storage")
    now = datetime.now(UTC)

    confirming_key = "uploads/confirming_draft.gpx"
    expired_key = "uploads/genuinely_expired.gpx"
    storage.put_durable(confirming_key, b"confirming-gpx-content")
    storage.put_durable(expired_key, b"expired-gpx-content")

    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="RaceRider", email="race.rider@example.com")
        confirming_upload = _create_upload(
            db,
            user_id=user.id,
            original_ref=confirming_key,
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now - timedelta(minutes=5),
            suffix="confirming",
        )
        expired_upload = _create_upload(
            db,
            user_id=user.id,
            original_ref=expired_key,
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now - timedelta(minutes=10),
            suffix="expired",
        )
        confirming_id = confirming_upload.id
        expired_id = expired_upload.id

    lock_acquired = Event()
    cleanup_finished = Event()

    def _confirm_worker() -> None:
        """Simulate POST /uploads/{id}/confirm holding SELECT ... FOR UPDATE on DRAFT."""
        with db_session_factory() as db, db.begin():
            row = db.execute(
                select(Upload).where(Upload.id == confirming_id).with_for_update()
            ).scalar_one()
            lock_acquired.set()
            assert cleanup_finished.wait(timeout=10), "Cleanup blocked instead of SKIP LOCKED!"
            row.status = UploadStatus.PENDING.value
            row.overall_difficulty = 2
            row.accepted_at = now

    def _cleanup_worker() -> Any:
        assert lock_acquired.wait(timeout=10)
        try:
            return cleanup_expired_drafts(db_session_factory, storage, now=now)
        finally:
            cleanup_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_confirm = pool.submit(_confirm_worker)
        f_cleanup = pool.submit(_cleanup_worker)
        f_confirm.result(timeout=15)
        cleanup_result = f_cleanup.result(timeout=15)

    # Cleanup deleted ONLY the genuinely expired draft and skipped the confirming row
    assert cleanup_result.deleted_draft_ids == (expired_id,)
    assert cleanup_result.deleted_file_keys == (expired_key,)
    assert cleanup_result.failed_file_keys == ()

    # Confirming row transitioned to PENDING and its file is untouched and readable
    assert storage.read_bytes(confirming_key) == b"confirming-gpx-content"
    assert not (tmp_path / "concurrent_storage" / expired_key).exists()
    with db_session_factory() as db:
        reloaded_confirming = db.get(Upload, confirming_id)
        assert reloaded_confirming is not None
        assert reloaded_confirming.status == UploadStatus.PENDING.value
        assert db.get(Upload, expired_id) is None


# ---------------------------------------------------------------------------
# AC-92: Post-commit unlink order, shared refs & non-draft / batch_files safety
# ---------------------------------------------------------------------------


class _PostCommitObservingStorage:
    """Wrapper verifying DB deletion is committed before storage.delete_if_exists executes."""

    def __init__(
        self,
        inner: LocalFileStorageAdapter,
        on_delete: Callable[[str], None],
    ) -> None:
        self._inner = inner
        self._on_delete = on_delete

    def put_durable(self, key: str, data: bytes) -> StoredFileRef:
        return self._inner.put_durable(key, data)

    def read_bytes(self, key: str) -> bytes:
        return self._inner.read_bytes(key)

    def delete_if_exists(self, key: str) -> bool:
        self._on_delete(key)
        return self._inner.delete_if_exists(key)

    def list_keys(self, *, prefix: str = "") -> tuple[StoredFileInfo, ...]:
        return tuple(self._inner.list_keys(prefix=prefix))


def test_ac92_draft_cleanup_post_commit_order_shared_refs_and_non_draft_protection(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    inner_storage = LocalFileStorageAdapter(tmp_path / "post_commit_storage")
    now = datetime.now(UTC)

    unique_expired_key = "uploads/unique_expired.gpx"
    shared_with_active_key = "uploads/shared_active.gpx"
    shared_with_batch_key = "uploads/shared_batch.gpx"
    unexpired_draft_key = "uploads/unexpired_draft.gpx"

    for k in (
        unique_expired_key,
        shared_with_active_key,
        shared_with_batch_key,
        unexpired_draft_key,
    ):
        inner_storage.put_durable(k, f"payload:{k}".encode())

    non_draft_keys: dict[str, str] = {}
    non_draft_ids: list[UUID] = []

    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="DraftSafety", email="draft.safety@example.com")
        admin = _create_user(
            db,
            username="BatchOwner",
            email="batch.owner@example.com",
            user_type="system",
        )

        batch = BatchImport(
            id=uuid4(),
            initiated_by=admin.id,
            source="server",
            status="RUNNING",
            total_files=1,
        )
        db.add(batch)
        db.flush()
        db.add(
            BatchFile(
                batch_id=batch.id,
                source_ref=shared_with_batch_key,
                status="PROCESSING",
            )
        )

        # 3 expired drafts: 1 unique, 1 sharing ref with ACTIVE upload, 1 sharing ref with BatchFile
        exp_unique = _create_upload(
            db,
            user_id=user.id,
            original_ref=unique_expired_key,
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now - timedelta(minutes=30),
            suffix="exp_unique",
        )
        exp_shared_active = _create_upload(
            db,
            user_id=user.id,
            original_ref=shared_with_active_key,
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now - timedelta(minutes=20),
            suffix="exp_shared_act",
        )
        exp_shared_batch = _create_upload(
            db,
            user_id=user.id,
            original_ref=shared_with_batch_key,
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now - timedelta(minutes=10),
            suffix="exp_shared_batch",
        )
        # Active upload sharing shared_with_active_key
        active_holder = _create_upload(
            db,
            user_id=user.id,
            original_ref=shared_with_active_key,
            status=UploadStatus.ACTIVE.value,
            draft_expires_at=now - timedelta(hours=1),
            suffix="active_holder",
        )
        non_draft_ids.append(active_holder.id)

        # Unexpired draft
        unexpired_draft = _create_upload(
            db,
            user_id=user.id,
            original_ref=unexpired_draft_key,
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now + timedelta(hours=2),
            suffix="unexpired",
        )

        # Uploads in every non-DRAFT status (all with past draft_expires_at to prove status guard)
        for st in (
            UploadStatus.PENDING.value,
            UploadStatus.PROCESSING.value,
            UploadStatus.RETRY.value,
            UploadStatus.TECHNICAL_FAILED.value,
            UploadStatus.ACTIVE.value,
            UploadStatus.REJECTED.value,
        ):
            k = f"uploads/non_draft_{st.lower()}.gpx"
            inner_storage.put_durable(k, f"keep:{st}".encode())
            non_draft_keys[st] = k
            row = _create_upload(
                db,
                user_id=user.id,
                original_ref=k,
                status=st,
                draft_expires_at=now - timedelta(hours=3),
                suffix=f"nd_{st.lower()}",
            )
            non_draft_ids.append(row.id)

        expired_ids = {exp_unique.id, exp_shared_active.id, exp_shared_batch.id}
        unexpired_id = unexpired_draft.id

    observed_deletes: list[str] = []

    def _assert_db_already_committed(key: str) -> None:
        observed_deletes.append(key)
        # Fresh DB session sees committed deletion BEFORE storage unlink executes
        with db_session_factory() as check_db:
            remaining = check_db.scalars(
                select(Upload.id).where(Upload.id.in_(expired_ids))
            ).all()
            assert remaining == [], "DB rows must be committed deleted BEFORE file unlink!"

    wrapped_storage = _PostCommitObservingStorage(inner_storage, _assert_db_already_committed)
    result = cleanup_expired_drafts(db_session_factory, wrapped_storage, now=now)

    assert set(result.deleted_draft_ids) == expired_ids
    assert result.deleted_file_keys == (unique_expired_key,)
    assert observed_deletes == [unique_expired_key]
    assert set(result.retained_file_keys) == {shared_with_active_key, shared_with_batch_key}
    assert result.failed_file_keys == ()

    # Shared files, unexpired draft, and ALL non-draft / batch_files assets remain intact
    assert not (tmp_path / "post_commit_storage" / unique_expired_key).exists()
    for preserved_key in (
        shared_with_active_key,
        shared_with_batch_key,
        unexpired_draft_key,
        *non_draft_keys.values(),
    ):
        assert inner_storage.read_bytes(preserved_key)

    with db_session_factory() as db:
        assert db.get(Upload, unexpired_id) is not None
        for nd_id in non_draft_ids:
            assert db.get(Upload, nd_id) is not None
        assert len(db.scalars(select(BatchFile)).all()) == 1


# ---------------------------------------------------------------------------
# AC-92: Aged orphan cleanup (local + paginated S3) & fail-closed DB error guard
# ---------------------------------------------------------------------------


def test_ac92_orphan_cleanup_respects_grace_references_and_db_error_guard(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    now = datetime.now(UTC)
    aged_ts = now - timedelta(minutes=45)
    fresh_ts = now - timedelta(minutes=10)

    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="OrphanUser", email="orphan@example.com")
        admin = _create_user(
            db,
            username="OrphanAdmin",
            email="orphan.admin@example.com",
            user_type="system",
        )
        batch = BatchImport(
            id=uuid4(),
            initiated_by=admin.id,
            source="cloud",
            status="RUNNING",
            total_files=1,
        )
        db.add(batch)
        db.flush()

        _create_upload(
            db,
            user_id=user.id,
            original_ref="uploads/referenced_upload.gpx",
            status=UploadStatus.PENDING.value,
            suffix="ref_u",
        )
        db.add(
            BatchFile(
                batch_id=batch.id,
                source_ref="uploads/referenced_batch.gpx",
                status="PENDING",
            )
        )

    # Part 1: Real local filesystem orphan sweep
    local_root = tmp_path / "orphan_local"
    local_storage = LocalFileStorageAdapter(local_root)

    aged_orphan = "uploads/aged_orphan.gpx"
    fresh_orphan = "uploads/fresh_inflight.gpx"
    ref_upload_key = "uploads/referenced_upload.gpx"
    ref_batch_key = "uploads/referenced_batch.gpx"

    for k in (aged_orphan, fresh_orphan, ref_upload_key, ref_batch_key):
        local_storage.put_durable(k, f"data:{k}".encode())

    for k in (aged_orphan, ref_upload_key, ref_batch_key):
        p = local_root / k
        os.utime(p, (aged_ts.timestamp(), aged_ts.timestamp()))
    os.utime(local_root / fresh_orphan, (fresh_ts.timestamp(), fresh_ts.timestamp()))

    # Fail-closed guard: if DB session factory fails, zero files may be deleted
    def _broken_session_factory() -> Session:
        raise RuntimeError("Simulated DB outage during orphan sweep")

    with pytest.raises(RuntimeError, match="Simulated DB outage"):
        cleanup_orphan_files(_broken_session_factory, local_storage, now=now, grace_minutes=30)
    assert local_storage.read_bytes(aged_orphan) == f"data:{aged_orphan}".encode()

    local_result = cleanup_orphan_files(
        db_session_factory,
        local_storage,
        now=now,
        grace_minutes=30,
        prefix="uploads/",
    )
    assert local_result.scanned_count == 4
    assert local_result.skipped_within_grace_count == 1
    assert local_result.skipped_referenced_count == 2
    assert local_result.deleted_file_keys == (aged_orphan,)
    assert local_result.failed_file_keys == ()

    assert not (local_root / aged_orphan).exists()
    assert local_storage.read_bytes(fresh_orphan) == f"data:{fresh_orphan}".encode()
    assert local_storage.read_bytes(ref_upload_key) == f"data:{ref_upload_key}".encode()
    assert local_storage.read_bytes(ref_batch_key) == f"data:{ref_batch_key}".encode()

    # Part 2: Paginated S3 orphan sweep (page_size=2 across 5 keys)
    fake_s3 = FakeS3Client(page_size=2)
    s3_storage = S3FileStorageAdapter(fake_s3, bucket="ontrack-orphans", prefix="prod")

    s3_aged_1 = "uploads/s3_aged_1.gpx"
    s3_aged_2 = "uploads/s3_aged_2.gpx"
    s3_fresh = "uploads/s3_fresh.gpx"
    for k in (s3_aged_1, s3_aged_2, s3_fresh, ref_upload_key, ref_batch_key):
        s3_storage.put_durable(k, f"s3:{k}".encode())
    for k in (s3_aged_1, s3_aged_2, ref_upload_key, ref_batch_key):
        fake_s3.set_modified_at("ontrack-orphans", f"prod/{k}", aged_ts)
    fake_s3.set_modified_at("ontrack-orphans", f"prod/{s3_fresh}", fresh_ts)

    s3_result = cleanup_orphan_files(
        db_session_factory,
        s3_storage,
        now=now,
        grace_minutes=30,
        prefix="uploads/",
    )
    assert s3_result.scanned_count == 5
    assert s3_result.skipped_within_grace_count == 1
    assert s3_result.skipped_referenced_count == 2
    assert set(s3_result.deleted_file_keys) == {s3_aged_1, s3_aged_2}
    assert sorted(info.key for info in s3_storage.list_keys(prefix="uploads/")) == sorted(
        [s3_fresh, ref_upload_key, ref_batch_key]
    )


# ---------------------------------------------------------------------------
# AC-92 / AC-71 / AC-11: Sessions, RouteUsage & Idempotency cleanup invariants
# ---------------------------------------------------------------------------


def test_ac92_sessions_route_usage_and_idempotency_cleanup_invariants(
    db_session_factory: sessionmaker[Session],
) -> None:
    now = datetime.now(UTC)

    with db_session_factory() as db, db.begin():
        user = _create_user(db, username="CleanupUser", email="cleanup@example.com")

        # Sessions: 2 expired (active + revoked), 2 unexpired (active + revoked)
        db.add_all(
            [
                UserSession(
                    token_hash="sess_exp_active",
                    session_id=uuid4(),
                    user_id=user.id,
                    created_at=now - timedelta(days=8),
                    expires_at=now - timedelta(minutes=1),
                    revoked_at=None,
                ),
                UserSession(
                    token_hash="sess_exp_revoked",
                    session_id=uuid4(),
                    user_id=user.id,
                    created_at=now - timedelta(days=8),
                    expires_at=now - timedelta(seconds=1),
                    revoked_at=now - timedelta(days=1),
                ),
                UserSession(
                    token_hash="sess_live_active",
                    session_id=uuid4(),
                    user_id=user.id,
                    created_at=now - timedelta(hours=1),
                    expires_at=now + timedelta(days=6),
                    revoked_at=None,
                ),
                UserSession(
                    token_hash="sess_unexpired_revoked",
                    session_id=uuid4(),
                    user_id=user.id,
                    created_at=now - timedelta(hours=1),
                    expires_at=now + timedelta(days=6),
                    revoked_at=now - timedelta(minutes=5),
                ),
            ]
        )

        # RouteUsage: overdue RESERVED, live RESERVED, CONSUMED w/ expired replay,
        # CONSUMED w/ live replay, CONSUMED w/ null replay
        ru_overdue = RouteUsage(
            user_id=user.id,
            request_id=uuid4(),
            coord_fingerprint="fp_overdue",
            attempt_id=uuid4(),
            state=ReservationState.RESERVED.value,
            expires_at=now - timedelta(minutes=2),
        )
        ru_live_res = RouteUsage(
            user_id=user.id,
            request_id=uuid4(),
            coord_fingerprint="fp_live_res",
            attempt_id=uuid4(),
            state=ReservationState.RESERVED.value,
            expires_at=now + timedelta(minutes=5),
        )
        ru_consumed_exp_replay = RouteUsage(
            user_id=user.id,
            request_id=uuid4(),
            coord_fingerprint="fp_cons_exp",
            attempt_id=uuid4(),
            state=ReservationState.CONSUMED.value,
            response_json={"segments": [{"source": "external"}]},
            replay_expires_at=now - timedelta(minutes=1),
            settled_at=now - timedelta(hours=2),
        )
        ru_consumed_live_replay = RouteUsage(
            user_id=user.id,
            request_id=uuid4(),
            coord_fingerprint="fp_cons_live",
            attempt_id=uuid4(),
            state=ReservationState.CONSUMED.value,
            response_json={"segments": [{"source": "network"}]},
            replay_expires_at=now + timedelta(hours=1),
            settled_at=now - timedelta(minutes=10),
        )
        ru_consumed_no_replay = RouteUsage(
            user_id=user.id,
            request_id=uuid4(),
            coord_fingerprint="fp_cons_none",
            attempt_id=uuid4(),
            state=ReservationState.CONSUMED.value,
            response_json=None,
            replay_expires_at=None,
            settled_at=now - timedelta(days=10),
        )
        db.add_all(
            [
                ru_overdue,
                ru_live_res,
                ru_consumed_exp_replay,
                ru_consumed_live_replay,
                ru_consumed_no_replay,
            ]
        )
        db.flush()
        overdue_id = ru_overdue.id
        live_res_id = ru_live_res.id
        cons_exp_id = ru_consumed_exp_replay.id
        cons_live_id = ru_consumed_live_replay.id
        cons_none_id = ru_consumed_no_replay.id

        # IdempotencyRecord: 1 expired, 1 live
        db.add_all(
            [
                IdempotencyRecord(
                    user_id=user.id,
                    operation="upload_confirm",
                    key="idem_expired",
                    payload_fingerprint="pf1",
                    status_code=202,
                    response_json={"ok": True},
                    expires_at=now - timedelta(seconds=5),
                ),
                IdempotencyRecord(
                    user_id=user.id,
                    operation="upload_confirm",
                    key="idem_live",
                    payload_fingerprint="pf2",
                    status_code=202,
                    response_json={"ok": True},
                    expires_at=now + timedelta(hours=12),
                ),
            ]
        )

    # Execute all 3 DB cleanup jobs
    deleted_sessions = cleanup_expired_sessions(db_session_factory, now=now)
    route_result = cleanup_route_usage(db_session_factory, now=now)
    deleted_idem = cleanup_expired_idempotency_records(db_session_factory, now=now)

    assert deleted_sessions == 2
    assert route_result.expired_reservations_count == 1
    assert route_result.cleared_replays_count == 1
    assert deleted_idem == 1

    with db_session_factory() as db:
        # Sessions: unexpired active AND unexpired revoked rows retained
        remaining_hashes = set(db.scalars(select(UserSession.token_hash)).all())
        assert remaining_hashes == {"sess_live_active", "sess_unexpired_revoked"}

        # RouteUsage: overdue RESERVED -> EXPIRED; all 3 CONSUMED rows preserved forever (AC-71)
        all_ru = {row.id: row for row in db.scalars(select(RouteUsage)).all()}
        assert len(all_ru) == 5
        assert all_ru[overdue_id].state == ReservationState.EXPIRED.value
        assert all_ru[overdue_id].settled_at == now
        assert all_ru[live_res_id].state == ReservationState.RESERVED.value

        assert all_ru[cons_exp_id].state == ReservationState.CONSUMED.value
        assert all_ru[cons_exp_id].response_json is None
        assert all_ru[cons_exp_id].replay_expires_at is None

        assert all_ru[cons_live_id].state == ReservationState.CONSUMED.value
        assert all_ru[cons_live_id].response_json == {"segments": [{"source": "network"}]}
        assert all_ru[cons_live_id].replay_expires_at is not None

        assert all_ru[cons_none_id].state == ReservationState.CONSUMED.value

        # IdempotencyRecord: only live record remains
        remaining_idem = list(db.scalars(select(IdempotencyRecord.key)).all())
        assert remaining_idem == ["idem_live"]


# ---------------------------------------------------------------------------
# AC-88: RateLimitMiddleware (all 8 endpoints), spoofed XFF & Depends factories
# ---------------------------------------------------------------------------


def test_ac88_rate_limit_middleware_all_endpoints_and_depends_factories() -> None:
    current_time = [100.0]

    def _clock() -> float:
        return current_time[0]

    rl_settings = RateLimitSettings(
        rate_limit_enabled=True,
        rate_limit_trusted_proxies="",
        rate_limit_auth_login_max_requests=2,
        rate_limit_auth_login_window_seconds=60,
        rate_limit_auth_register_max_requests=2,
        rate_limit_auth_register_window_seconds=60,
        rate_limit_routes_max_requests=2,
        rate_limit_routes_window_seconds=60,
        rate_limit_network_edges_max_requests=2,
        rate_limit_network_edges_window_seconds=60,
        rate_limit_uploads_validate_max_requests=2,
        rate_limit_uploads_validate_window_seconds=60,
        rate_limit_uploads_confirm_max_requests=2,
        rate_limit_uploads_confirm_window_seconds=60,
        rate_limit_edge_rating_max_requests=2,
        rate_limit_edge_rating_window_seconds=60,
        rate_limit_map_search_max_requests=2,
        rate_limit_map_search_window_seconds=60,
    )
    shared_limiter = SlidingWindowRateLimiter(clock=_clock)

    app = FastAPI()
    register_error_handlers(app)
    register_rate_limit_exception_handler(app)

    @app.post("/api/auth/login")
    def _login() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/auth/register")
    def _register() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/routes")
    def _routes() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/network/edges")
    def _network_edges() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/uploads/validate")
    def _uploads_validate() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/uploads/{upload_id}/confirm")
    def _uploads_confirm(upload_id: str) -> dict[str, str]:
        return {"upload_id": upload_id}

    @app.put("/api/network/edges/{edge_id}/rating")
    def _edge_rating(edge_id: int) -> dict[str, int]:
        return {"edge_id": edge_id}

    @app.get("/api/map/search")
    def _map_search() -> dict[str, bool]:
        return {"ok": True}

    # Explicit Depends factories for rate_limit and concurrency_limit
    dep_limiter = SlidingWindowRateLimiter(clock=_clock)
    dep_conc_limiter = ConcurrencyLimiter()
    in_handler = Event()
    release_handler = Event()

    @app.get(
        "/api/test/dep-rate",
        dependencies=[
            Depends(
                rate_limit(
                    "dep_probe",
                    max_requests=1,
                    window_seconds=30.0,
                    limiter=dep_limiter,
                )
            )
        ],
    )
    def _dep_rate_probe() -> dict[str, bool]:
        return {"ok": True}

    @app.get(
        "/api/test/dep-conc",
        dependencies=[
            Depends(
                concurrency_limit(
                    "dep_conc",
                    max_concurrent=1,
                    limiter=dep_conc_limiter,
                )
            )
        ],
    )
    def _dep_conc_probe() -> dict[str, bool]:
        in_handler.set()
        release_handler.wait(timeout=5)
        return {"ok": True}

    app.add_middleware(
        RateLimitMiddleware,
        settings=rl_settings,
        rate_limiter=shared_limiter,
    )

    endpoints: list[tuple[str, str]] = [
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/register"),
        ("POST", "/api/routes"),
        ("GET", "/api/network/edges"),
        ("POST", "/api/uploads/validate"),
        ("POST", f"/api/uploads/{uuid4()}/confirm"),
        ("PUT", "/api/network/edges/42/rating"),
        ("GET", "/api/map/search"),
    ]

    with TestClient(app) as client:
        for method, path in endpoints:
            r1 = client.request(method, path)
            r2 = client.request(method, path)
            assert r1.status_code == 200, f"{method} {path} #1 failed"
            assert r2.status_code == 200, f"{method} {path} #2 failed"

            # 3rd request exceeds limit -> 429 RATE_LIMITED + Retry-After
            r3 = client.request(method, path)
            assert r3.status_code == 429, f"{method} {path} #3 expected 429"
            body = r3.json()
            assert body["code"] == ErrorCode.RATE_LIMITED.value
            assert isinstance(body["message"], str) and body["message"]
            retry_after = body["details"]["retry_after_seconds"]
            assert isinstance(retry_after, int) and retry_after >= 1
            assert r3.headers.get("retry-after") == str(retry_after)

            # Spoofed X-Forwarded-For from untrusted peer MUST NOT bypass limit
            r_spoof = client.request(
                method,
                path,
                headers={"X-Forwarded-For": "203.0.113.99, 198.51.100.77"},
            )
            assert r_spoof.status_code == 429, f"{method} {path} spoofed XFF bypassed limit!"
            assert r_spoof.json()["code"] == ErrorCode.RATE_LIMITED.value

        # Advance clock past 60s window -> requests succeed again
        current_time[0] += 61.0
        assert client.post("/api/auth/login").status_code == 200

        # Test rate_limit Depends factory
        assert client.get("/api/test/dep-rate").status_code == 200
        r_dep_limited = client.get("/api/test/dep-rate")
        assert r_dep_limited.status_code == 429
        assert r_dep_limited.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert r_dep_limited.headers.get("retry-after") == "30"

        # Test concurrency_limit Depends factory under real concurrent in-flight execution
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_first = pool.submit(client.get, "/api/test/dep-conc")
            assert in_handler.wait(timeout=5)
            r_second = client.get("/api/test/dep-conc")
            release_handler.set()
            r_first = f_first.result(timeout=5)

        assert r_first.status_code == 200
        assert r_second.status_code == 429
        assert r_second.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert r_second.headers.get("retry-after") == "1"

        # Slot was released cleanly after first request completed
        release_handler.set()
        assert client.get("/api/test/dep-conc").status_code == 200


# ---------------------------------------------------------------------------
# AC-88: Real-PostgreSQL enforce_active_draft_limit + concurrent serialization
# ---------------------------------------------------------------------------


def test_ac88_enforce_active_draft_limit_real_postgres(
    db_session_factory: sessionmaker[Session],
) -> None:
    now = datetime.now(UTC)

    with db_session_factory() as db, db.begin():
        user_a = _create_user(db, username="DraftQuotaA", email="quota.a@example.com")
        user_b = _create_user(db, username="DraftQuotaB", email="quota.b@example.com")
        user_a_id = user_a.id

        # Expired draft + non-drafts for User A must NOT count toward active draft quota
        _create_upload(
            db,
            user_id=user_a.id,
            original_ref="uploads/a_expired.gpx",
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now - timedelta(minutes=1),
            suffix="a_exp",
        )
        for st in (
            UploadStatus.PENDING.value,
            UploadStatus.ACTIVE.value,
            UploadStatus.REJECTED.value,
        ):
            _create_upload(
                db,
                user_id=user_a.id,
                original_ref=f"uploads/a_{st.lower()}.gpx",
                status=st,
                suffix=f"a_{st.lower()}",
            )

        # User B's active drafts must NOT affect User A's quota
        for idx in range(3):
            _create_upload(
                db,
                user_id=user_b.id,
                original_ref=f"uploads/b_draft_{idx}.gpx",
                status=UploadStatus.DRAFT.value,
                draft_expires_at=now + timedelta(hours=1),
                suffix=f"b_{idx}",
            )

        # 1 active draft for User A -> below limit of 2
        _create_upload(
            db,
            user_id=user_a.id,
            original_ref="uploads/a_active_1.gpx",
            status=UploadStatus.DRAFT.value,
            draft_expires_at=now + timedelta(hours=1),
            suffix="a_act1",
        )

    with db_session_factory() as db, db.begin():
        count = enforce_active_draft_limit(db, user_a_id, max_active_drafts=2, now=now)
        assert count == 1

    # Two concurrent transactions trying to create the 2nd (last) draft slot for User A:
    # FOR UPDATE on User row serializes them -> exactly one succeeds and one gets 429!
    barrier = Barrier(2)

    def _create_draft_under_quota(idx: int) -> str:
        barrier.wait(timeout=10)
        try:
            with db_session_factory() as db, db.begin():
                enforce_active_draft_limit(db, user_a_id, max_active_drafts=2, now=now)
                _create_upload(
                    db,
                    user_id=user_a_id,
                    original_ref=f"uploads/a_race_{idx}.gpx",
                    status=UploadStatus.DRAFT.value,
                    draft_expires_at=None,  # NULL draft_expires_at counts as active
                    suffix=f"a_race_{idx}",
                )
            return "created"
        except AppError as exc:
            assert exc.status_code == 429
            assert exc.code == ErrorCode.DRAFT_LIMIT_EXCEEDED.value
            assert exc.details == {"active_drafts": 2, "max_active_drafts": 2}
            return "quota_exceeded"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_create_draft_under_quota, 1)
        f2 = pool.submit(_create_draft_under_quota, 2)
        outcomes = sorted([f1.result(timeout=15), f2.result(timeout=15)])

    assert outcomes == ["created", "quota_exceeded"]


# ---------------------------------------------------------------------------
# AC-88: Real-PostgreSQL set_local_statement_timeout enforcement & validation
# ---------------------------------------------------------------------------


def test_ac88_set_local_statement_timeout_real_postgres(
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as db:
        # Invalid inputs rejected strictly before touching PostgreSQL
        for bad_value in (True, False, 0, -5, MAX_STATEMENT_TIMEOUT_MS + 1):
            with pytest.raises(ValueError):
                set_local_statement_timeout(db, bad_value)

        # Tight transaction-local timeout cancels pg_sleep with PostgreSQL SQLSTATE 57014
        with db.begin():
            applied = set_local_statement_timeout(db, 50)
            assert applied == 50
            with pytest.raises(OperationalError) as exc_info:
                db.execute(text("SELECT pg_sleep(0.5)"))
            orig_sqlstate = getattr(exc_info.value.orig, "sqlstate", None)
            assert orig_sqlstate == "57014"

        # Transaction-local scope: new transaction restores default timeout and executes cleanly
        with db.begin():
            assert db.execute(text("SELECT 1")).scalar_one() == 1
