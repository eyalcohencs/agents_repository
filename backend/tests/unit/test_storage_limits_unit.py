"""Unit tests for T-011 durable storage, safe cleanup jobs, and abuse protection."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.contracts.common import ErrorCode
from app.contracts.protocols import FileStorageAdapter, StoredFileInfo, StoredFileRef
from app.core.config import Settings
from app.core.errors import AppError, register_error_handlers
from app.core.rate_limit import (
    MAX_STATEMENT_TIMEOUT_MS,
    ConcurrencyLimiter,
    EndpointRatePolicy,
    RateLimitMiddleware,
    RateLimitSettings,
    SlidingWindowRateLimiter,
    concurrency_limit,
    enforce_active_draft_limit,
    extract_client_ip,
    rate_limit,
    register_rate_limit_exception_handler,
    set_local_statement_timeout,
)
from app.integrations.storage import (
    FakeS3Client,
    InvalidStorageKeyError,
    LocalFileStorageAdapter,
    S3ClientProtocol,
    S3FileStorageAdapter,
    StorageConfigurationError,
    StorageObjectNotFoundError,
    StorageSettings,
    StorageWriteError,
    create_storage_adapter,
)
from app.workers.cleanup_jobs import (
    cleanup_expired_drafts,
    cleanup_expired_idempotency_records,
    cleanup_expired_sessions,
    cleanup_orphan_files,
    cleanup_route_usage,
)

# ---------------------------------------------------------------------------
# Helpers & Test Doubles
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeExecuteResult:
    def __init__(
        self,
        *,
        rows: list[Any] | None = None,
        scalars: list[Any] | None = None,
        rowcount: int = 0,
        scalar_value: Any = None,
    ) -> None:
        self._rows = rows or []
        self._scalars = scalars or []
        self.rowcount = rowcount
        self._scalar_value = scalar_value

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._scalar_value


class _FakeScalarsResult:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def all(self) -> list[Any]:
        return list(self._values)


class _RecordingTransaction:
    def __init__(self, events: list[str], *, fail_on_commit: Exception | None = None) -> None:
        self._events = events
        self._fail_on_commit = fail_on_commit

    def __enter__(self) -> _RecordingTransaction:
        self._events.append("tx_begin")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        if exc_type is not None:
            self._events.append("tx_rollback")
            return False
        if self._fail_on_commit is not None:
            self._events.append("tx_commit_error")
            raise self._fail_on_commit
        self._events.append("tx_commit")
        return False


class _RecordingSession:
    """Lightweight SQLAlchemy Session double recording compiled PostgreSQL SQL & tx ordering."""

    def __init__(
        self,
        *,
        execute_results: list[_FakeExecuteResult] | None = None,
        scalars_results: list[list[Any]] | None = None,
        scalar_results: list[Any] | None = None,
        events: list[str] | None = None,
        fail_on_commit: Exception | None = None,
        fail_on_scalars: Exception | None = None,
    ) -> None:
        self._execute_queue = list(execute_results or [])
        self._scalars_queue = list(scalars_results or [])
        self._scalar_queue = list(scalar_results or [])
        self.events = events if events is not None else []
        self._fail_on_commit = fail_on_commit
        self._fail_on_scalars = fail_on_scalars
        self.executed_sql: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> _RecordingSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        return False

    def begin(self) -> _RecordingTransaction:
        return _RecordingTransaction(self.events, fail_on_commit=self._fail_on_commit)

    def _compile(
        self,
        statement: Any,
        params: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        pg_dialect = cast(Any, postgresql).dialect()
        compiled = statement.compile(dialect=pg_dialect)
        return str(compiled), dict(params or {})

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeExecuteResult:
        sql, bound = self._compile(statement, params)
        self.executed_sql.append((sql, bound))
        self.events.append(f"execute:{sql.split()[0].upper()}")
        if self._execute_queue:
            return self._execute_queue.pop(0)
        return _FakeExecuteResult()

    def scalars(self, statement: Any) -> _FakeScalarsResult:
        sql, bound = self._compile(statement)
        self.executed_sql.append((sql, bound))
        self.events.append("scalars")
        if self._fail_on_scalars is not None:
            raise self._fail_on_scalars
        values = self._scalars_queue.pop(0) if self._scalars_queue else []
        return _FakeScalarsResult(values)

    def scalar(self, statement: Any) -> Any:
        sql, bound = self._compile(statement)
        self.executed_sql.append((sql, bound))
        self.events.append("scalar")
        return self._scalar_queue.pop(0) if self._scalar_queue else 0


class _EventRecordingStorage:
    """Wraps a real FileStorageAdapter and records storage calls into an event timeline."""

    def __init__(self, inner: FileStorageAdapter, events: list[str]) -> None:
        self._inner = inner
        self._events = events
        self.fail_delete_keys: set[str] = set()

    def put_durable(self, key: str, data: bytes) -> StoredFileRef:
        return self._inner.put_durable(key, data)

    def read_bytes(self, key: str) -> bytes:
        return self._inner.read_bytes(key)

    def delete_if_exists(self, key: str) -> bool:
        self._events.append(f"storage_delete:{key}")
        if key in self.fail_delete_keys:
            raise OSError("Simulated storage unlink error")
        return self._inner.delete_if_exists(key)

    def list_keys(self, *, prefix: str = "") -> tuple[StoredFileInfo, ...]:
        return tuple(self._inner.list_keys(prefix=prefix))


# ---------------------------------------------------------------------------
# 1. Storage Settings, Factory & Protocols
# ---------------------------------------------------------------------------


def test_storage_adapters_satisfy_frozen_protocols(tmp_path: Path) -> None:
    local = LocalFileStorageAdapter(tmp_path)
    fake_s3 = FakeS3Client()
    s3 = S3FileStorageAdapter(fake_s3, bucket="ontrack-uploads")

    assert isinstance(local, FileStorageAdapter)
    assert isinstance(s3, FileStorageAdapter)
    assert isinstance(fake_s3, S3ClientProtocol)


def test_storage_settings_defaults_and_validation() -> None:
    defaults = StorageSettings(_env_file=None)
    assert defaults.storage_backend == "local"
    assert defaults.orphan_file_grace_minutes == 30
    assert defaults.max_active_drafts_per_user == 5

    with pytest.raises(ValidationError):
        StorageSettings(_env_file=None, storage_backend="s3")

    with pytest.raises(ValidationError):
        StorageSettings(_env_file=None, orphan_file_grace_minutes=True)

    with pytest.raises(ValidationError):
        StorageSettings(_env_file=None, max_active_drafts_per_user=False)

    with pytest.raises(ValidationError):
        StorageSettings(_env_file=None, s3_endpoint_url="ftp://invalid.local")

    with pytest.raises(ValidationError):
        StorageSettings(_env_file=None, s3_prefix="../escape")

    valid_s3 = StorageSettings(
        _env_file=None,
        storage_backend="s3",
        s3_bucket="my-bucket",
        s3_endpoint_url="http://localhost:9000",
        s3_prefix="/uploads/raw/",
    )
    assert valid_s3.s3_prefix == "uploads/raw"


def test_create_storage_adapter_local_s3_and_missing_boto3(tmp_path: Path) -> None:
    local_adapter = create_storage_adapter(
        storage_settings=StorageSettings(_env_file=None, storage_backend="local"),
        core_settings=Settings(_env_file=None, upload_storage_dir=str(tmp_path)),
    )
    assert isinstance(local_adapter, LocalFileStorageAdapter)
    assert local_adapter.root_dir == tmp_path.resolve()

    fake_s3 = FakeS3Client()
    s3_adapter = create_storage_adapter(
        storage_settings=StorageSettings(
            _env_file=None,
            storage_backend="s3",
            s3_bucket="tracks",
            s3_prefix="v2",
        ),
        s3_client=fake_s3,
    )
    assert isinstance(s3_adapter, S3FileStorageAdapter)

    with pytest.raises(StorageConfigurationError):
        create_storage_adapter(
            storage_settings=StorageSettings(
                _env_file=None,
                storage_backend="s3",
                s3_bucket="tracks",
            ),
        )


# ---------------------------------------------------------------------------
# 2. LocalFileStorageAdapter (AC-91 durability, fault injection & traversal)
# ---------------------------------------------------------------------------


def test_local_storage_put_read_delete_and_list(tmp_path: Path) -> None:
    adapter = LocalFileStorageAdapter(tmp_path)
    payload = b"<gpx><trk><trkseg/></trk></gpx>"

    ref = adapter.put_durable("uploads/2026/track-1.gpx", payload)
    assert ref == StoredFileRef(
        key="uploads/2026/track-1.gpx",
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    assert adapter.read_bytes("uploads/2026/track-1.gpx") == payload

    # Write a stray .tmp-* file manually to verify list_keys ignores it.
    (tmp_path / "uploads" / "2026" / ".tmp-aborted").write_bytes(b"partial")
    adapter.put_durable("batch/a.kml", b"kml-bytes")

    all_items = adapter.list_keys()
    assert [item.key for item in all_items] == ["batch/a.kml", "uploads/2026/track-1.gpx"]
    assert all(item.modified_at.tzinfo == UTC for item in all_items)

    upload_items = adapter.list_keys(prefix="uploads/")
    assert [item.key for item in upload_items] == ["uploads/2026/track-1.gpx"]
    assert upload_items[0].size_bytes == len(payload)

    assert adapter.delete_if_exists("uploads/2026/track-1.gpx") is True
    assert adapter.delete_if_exists("uploads/2026/track-1.gpx") is False
    with pytest.raises(StorageObjectNotFoundError):
        adapter.read_bytes("uploads/2026/track-1.gpx")


def test_local_storage_durable_write_sequence_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LocalFileStorageAdapter(tmp_path)
    events: list[str] = []

    real_fsync = os.fsync
    real_replace = os.replace

    def tracked_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def tracked_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        src_path = Path(src)
        assert src_path.name.startswith(".tmp-")
        assert src_path.parent == Path(dst).parent
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", tracked_fsync)
    monkeypatch.setattr(os, "replace", tracked_replace)

    adapter.put_durable("uploads/order.gpx", b"hello-durable")
    assert events == ["fsync", "replace", "fsync"]


def test_local_storage_dir_fsync_tolerates_unsupported_errnos_but_raises_eio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LocalFileStorageAdapter(tmp_path)
    real_fsync = os.fsync

    for tolerated_errno in (errno.EINVAL, errno.EBADF, errno.EPERM):
        call_count = 0

        def dir_unsupported_fsync(fd: int, err: int = tolerated_errno) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError(err, "dir fsync unsupported")
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", dir_unsupported_fsync)
        ref = adapter.put_durable(f"uploads/ok-{tolerated_errno}.gpx", b"data")
        assert ref.size_bytes == 4

    call_count = 0

    def dir_eio_fsync(fd: int) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise OSError(errno.EIO, "disk I/O error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", dir_eio_fsync)
    with pytest.raises(StorageWriteError):
        adapter.put_durable("uploads/eio.gpx", b"data")


def test_local_storage_fault_injection_unlinks_temp_and_leaves_no_partial_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LocalFileStorageAdapter(tmp_path)
    adapter.put_durable("uploads/existing.gpx", b"original-content")

    # Fault 1: file fsync fails -> target untouched, zero .tmp-* files left behind.
    def fail_fsync(fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(StorageWriteError):
        adapter.put_durable("uploads/new-file.gpx", b"new-content")
    assert not (tmp_path / "uploads" / "new-file.gpx").exists()
    assert list((tmp_path / "uploads").glob(".tmp-*")) == []

    # Fault 2: atomic replace fails -> existing file preserved, temp file cleaned up.
    monkeypatch.undo()

    def fail_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError(errno.EIO, "replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(StorageWriteError):
        adapter.put_durable("uploads/existing.gpx", b"corrupted-replacement")
    assert adapter.read_bytes("uploads/existing.gpx") == b"original-content"
    assert list((tmp_path / "uploads").glob(".tmp-*")) == []


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "   ",
        "/etc/passwd",
        "uploads/",
        "../outside.gpx",
        "uploads/../../outside.gpx",
        "uploads/./file.gpx",
        "uploads//file.gpx",
        "uploads\\file.gpx",
        "uploads/bad\x00name.gpx",
        "uploads/bad\nname.gpx",
        "uploads/bad\x7fname.gpx",
        ".tmp-reserved",
        "uploads/.tmp-reserved",
    ],
)
def test_local_storage_rejects_unsafe_keys(tmp_path: Path, bad_key: str) -> None:
    adapter = LocalFileStorageAdapter(tmp_path)
    with pytest.raises(InvalidStorageKeyError):
        adapter.put_durable(bad_key, b"abc")
    with pytest.raises(InvalidStorageKeyError):
        adapter.read_bytes(bad_key)
    with pytest.raises(InvalidStorageKeyError):
        adapter.delete_if_exists(bad_key)


def test_local_storage_rejects_symlinks_escaping_root(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    outside_dir = tmp_path / "outside"
    storage_root.mkdir()
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_bytes(b"top-secret")

    adapter = LocalFileStorageAdapter(storage_root)

    # Symlink file pointing outside root.
    (storage_root / "escape-file.gpx").symlink_to(outside_file)
    # Symlink directory pointing outside root.
    (storage_root / "escape-dir").symlink_to(outside_dir)
    # Broken symlink pointing outside root.
    (storage_root / "broken-escape.gpx").symlink_to(outside_dir / "nonexistent.gpx")

    bad_keys = (
        "escape-file.gpx",
        "escape-dir/secret.txt",
        "escape-dir/new.gpx",
        "broken-escape.gpx",
    )
    for bad_key in bad_keys:
        with pytest.raises(InvalidStorageKeyError):
            adapter.read_bytes(bad_key)
        with pytest.raises(InvalidStorageKeyError):
            adapter.put_durable(bad_key, b"overwrite")
        with pytest.raises(InvalidStorageKeyError):
            adapter.delete_if_exists(bad_key)

    # list_keys must not follow or expose symlinks.
    assert adapter.list_keys() == ()
    assert outside_file.read_bytes() == b"top-secret"


# ---------------------------------------------------------------------------
# 3. S3FileStorageAdapter & FakeS3Client (AC-91)
# ---------------------------------------------------------------------------


def test_s3_storage_put_read_delete_and_paginated_list() -> None:
    t0 = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)
    fake_client = FakeS3Client(clock=lambda: t0, page_size=2)
    adapter = S3FileStorageAdapter(fake_client, bucket="ontrack", prefix="env/uploads")

    keys = ["u1/a.gpx", "u1/b.gpx", "u1/c.gpx", "u2/d.gpx", "u2/e.gpx"]
    for idx, key in enumerate(keys):
        ref = adapter.put_durable(key, f"track-{idx}".encode())
        assert ref.key == key
        assert ref.size_bytes == len(f"track-{idx}")

    assert adapter.read_bytes("u1/b.gpx") == b"track-1"

    listed_all = adapter.list_keys()
    assert [item.key for item in listed_all] == sorted(keys)
    assert all(item.modified_at == t0 for item in listed_all)

    listed_u1 = adapter.list_keys(prefix="u1/")
    assert [item.key for item in listed_u1] == ["u1/a.gpx", "u1/b.gpx", "u1/c.gpx"]

    assert adapter.delete_if_exists("u1/b.gpx") is True
    assert adapter.delete_if_exists("u1/b.gpx") is False
    with pytest.raises(StorageObjectNotFoundError):
        adapter.read_bytes("u1/b.gpx")


def test_s3_storage_put_verifies_http_200_and_non_empty_etag() -> None:
    fake_client = FakeS3Client()
    adapter = S3FileStorageAdapter(fake_client, bucket="ontrack")

    fake_client.put_status_code = 500
    with pytest.raises(StorageWriteError):
        adapter.put_durable("uploads/fail-status.gpx", b"data")
    assert fake_client.object_count() == 0

    fake_client.put_status_code = 200
    fake_client.omit_etag = True
    with pytest.raises(StorageWriteError):
        adapter.put_durable("uploads/fail-etag.gpx", b"data")
    assert fake_client.object_count() == 0

    fake_client.omit_etag = False
    fake_client.fail_put_with = RuntimeError("network reset")
    with pytest.raises(StorageWriteError):
        adapter.put_durable("uploads/fail-exc.gpx", b"data")
    assert fake_client.object_count() == 0


# ---------------------------------------------------------------------------
# 4. Safe Cleanup Jobs (AC-92, AC-71)
# ---------------------------------------------------------------------------


def test_cleanup_expired_drafts_commits_before_unlinking_and_retains_referenced_keys(
    tmp_path: Path,
) -> None:
    raw_storage = LocalFileStorageAdapter(tmp_path)
    raw_storage.put_durable("uploads/expired-only.gpx", b"draft1")
    raw_storage.put_durable("uploads/shared-active.gpx", b"shared")

    events: list[str] = []
    storage = _EventRecordingStorage(raw_storage, events)

    draft_id_1 = uuid4()
    draft_id_2 = uuid4()
    session = _RecordingSession(
        execute_results=[
            _FakeExecuteResult(
                rows=[
                    (draft_id_1, "uploads/expired-only.gpx"),
                    (draft_id_2, "uploads/shared-active.gpx"),
                ]
            ),
            _FakeExecuteResult(rowcount=2),
        ],
        scalars_results=[
            ["uploads/shared-active.gpx"],  # remaining uploads.original_ref
            [],  # remaining batch_files.source_ref
        ],
        events=events,
    )

    result = cleanup_expired_drafts(
        lambda: session,  # type: ignore[arg-type,return-value]
        storage,
        now=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        batch_size=50,
    )

    assert result.deleted_draft_ids == (draft_id_1, draft_id_2)
    assert result.deleted_count == 2
    assert result.deleted_file_keys == ("uploads/expired-only.gpx",)
    assert result.retained_file_keys == ("uploads/shared-active.gpx",)
    assert result.failed_file_keys == ()

    # Verify SELECT ... FOR UPDATE SKIP LOCKED and DRAFT-only filter.
    select_sql = session.executed_sql[0][0]
    assert "FOR UPDATE SKIP LOCKED" in select_sql
    assert "uploads.status =" in select_sql

    # Verify DB commit happened STRICTLY BEFORE storage deletion.
    commit_idx = events.index("tx_commit")
    delete_idx = events.index("storage_delete:uploads/expired-only.gpx")
    assert commit_idx < delete_idx
    assert "storage_delete:uploads/shared-active.gpx" not in events
    assert raw_storage.read_bytes("uploads/shared-active.gpx") == b"shared"


def test_cleanup_expired_drafts_db_commit_failure_deletes_zero_files(tmp_path: Path) -> None:
    raw_storage = LocalFileStorageAdapter(tmp_path)
    raw_storage.put_durable("uploads/keep-me.gpx", b"important")
    events: list[str] = []
    storage = _EventRecordingStorage(raw_storage, events)

    session = _RecordingSession(
        execute_results=[
            _FakeExecuteResult(rows=[(uuid4(), "uploads/keep-me.gpx")]),
            _FakeExecuteResult(rowcount=1),
        ],
        scalars_results=[[], []],
        events=events,
        fail_on_commit=RuntimeError("db commit failed"),
    )

    with pytest.raises(RuntimeError, match="db commit failed"):
        cleanup_expired_drafts(
            lambda: session,  # type: ignore[arg-type,return-value]
            storage,
            now=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        )

    assert not any(ev.startswith("storage_delete:") for ev in events)
    assert raw_storage.read_bytes("uploads/keep-me.gpx") == b"important"


def test_cleanup_orphan_files_respects_grace_references_and_db_errors() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    fake_s3 = FakeS3Client(clock=lambda: now)
    storage = S3FileStorageAdapter(fake_s3, bucket="ontrack")

    storage.put_durable("uploads/fresh-orphan.gpx", b"fresh")
    storage.put_durable("uploads/aged-orphan.gpx", b"old-orphan")
    storage.put_durable("uploads/aged-active.gpx", b"old-active")
    storage.put_durable("batch/aged-batch.gpx", b"old-batch")

    fake_s3.set_modified_at("ontrack", "uploads/fresh-orphan.gpx", now - timedelta(minutes=10))
    fake_s3.set_modified_at("ontrack", "uploads/aged-orphan.gpx", now - timedelta(minutes=45))
    fake_s3.set_modified_at("ontrack", "uploads/aged-active.gpx", now - timedelta(minutes=60))
    fake_s3.set_modified_at("ontrack", "batch/aged-batch.gpx", now - timedelta(minutes=60))

    # First prove DB failure deletes ZERO files.
    failing_session = _RecordingSession(fail_on_scalars=RuntimeError("db unreachable"))
    with pytest.raises(RuntimeError, match="db unreachable"):
        cleanup_orphan_files(
            lambda: failing_session,  # type: ignore[arg-type,return-value]
            storage,
            now=now,
            grace_minutes=30,
        )
    assert fake_s3.object_count() == 4

    # Now run with real reference responses: only aged-orphan.gpx should be removed.
    session = _RecordingSession(
        scalars_results=[
            ["uploads/aged-active.gpx"],
            ["batch/aged-batch.gpx"],
        ]
    )
    result = cleanup_orphan_files(
        lambda: session,  # type: ignore[arg-type,return-value]
        storage,
        now=now,
        grace_minutes=30,
    )

    assert result.scanned_count == 4
    assert result.skipped_within_grace_count == 1
    assert result.skipped_referenced_count == 2
    assert result.deleted_file_keys == ("uploads/aged-orphan.gpx",)
    assert result.deleted_count == 1
    assert [item.key for item in storage.list_keys()] == [
        "batch/aged-batch.gpx",
        "uploads/aged-active.gpx",
        "uploads/fresh-orphan.gpx",
    ]


def test_cleanup_expired_sessions_route_usage_and_idempotency_sql_invariants() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    # 1. Expired sessions: deletes ONLY where expires_at <= now (never revoked_at alone).
    sess_session = _RecordingSession(
        scalars_results=[["hash-1", "hash-2"]],
        execute_results=[_FakeExecuteResult(rowcount=2)],
    )
    deleted_sessions = cleanup_expired_sessions(
        lambda: sess_session,  # type: ignore[arg-type,return-value]
        now=now,
        batch_size=100,
    )
    assert deleted_sessions == 2
    assert "FOR UPDATE SKIP LOCKED" in sess_session.executed_sql[0][0]
    assert "revoked_at" not in sess_session.executed_sql[0][0]
    assert "sessions.expires_at <=" in sess_session.executed_sql[1][0]

    # 2. Route usage: updates overdue RESERVED -> EXPIRED & clears expired replays; ZERO DELETEs!
    ru_session = _RecordingSession(
        scalars_results=[[10, 11], [20]],
        execute_results=[_FakeExecuteResult(rowcount=2), _FakeExecuteResult(rowcount=1)],
    )
    ru_result = cleanup_route_usage(
        lambda: ru_session,  # type: ignore[arg-type,return-value]
        now=now,
        batch_size=100,
    )
    assert ru_result.expired_reservations_count == 2
    assert ru_result.cleared_replays_count == 1
    assert all(not sql.strip().upper().startswith("DELETE") for sql, _ in ru_session.executed_sql)
    assert "UPDATE route_usage" in ru_session.executed_sql[1][0]
    assert "UPDATE route_usage" in ru_session.executed_sql[3][0]

    # 3. Idempotency records: deletes expired rows batched with FOR UPDATE SKIP LOCKED.
    idem_session = _RecordingSession(
        execute_results=[
            _FakeExecuteResult(rows=[(1, "upload_confirm", "key-1")]),
            _FakeExecuteResult(rowcount=1),
        ]
    )
    deleted_idem = cleanup_expired_idempotency_records(
        lambda: idem_session,  # type: ignore[arg-type,return-value]
        now=now,
        batch_size=100,
    )
    assert deleted_idem == 1
    assert "FOR UPDATE SKIP LOCKED" in idem_session.executed_sql[0][0]
    assert "DELETE FROM idempotency_records" in idem_session.executed_sql[1][0]


def test_cleanup_jobs_reject_invalid_arguments(tmp_path: Path) -> None:
    storage = LocalFileStorageAdapter(tmp_path)
    session = _RecordingSession()
    naive_now = datetime(2026, 11, 28, 12, 0)

    with pytest.raises(ValueError):
        cleanup_expired_drafts(lambda: session, storage, now=naive_now)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        cleanup_expired_drafts(lambda: session, storage, batch_size=True)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        cleanup_orphan_files(lambda: session, storage, grace_minutes=-1)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        cleanup_orphan_files(lambda: session, storage, grace_minutes=False)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        cleanup_expired_sessions(lambda: session, batch_size=0)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        cleanup_route_usage(lambda: session, batch_size=-5)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        cleanup_expired_idempotency_records(lambda: session, batch_size=True)  # type: ignore[arg-type,return-value]


# ---------------------------------------------------------------------------
# 5. Rate Limiting, Concurrency Limits, Draft Quota & Statement Timeout (AC-88)
# ---------------------------------------------------------------------------


def test_sliding_window_rate_limiter_deterministic_window_and_pruning() -> None:
    clock = _FakeClock(100.0)
    limiter = SlidingWindowRateLimiter(
        clock=clock,
        max_buckets=3,
        prune_interval_seconds=10.0,
    )

    d1 = limiter.check_and_record("k1", max_requests=2, window_seconds=10.0)
    assert d1.allowed is True and d1.remaining == 1

    clock.advance(3.0)
    d2 = limiter.check_and_record("k1", max_requests=2, window_seconds=10.0)
    assert d2.allowed is True and d2.remaining == 0

    clock.advance(2.0)  # t = 105.0, oldest was 100.0 -> wait 5.0s
    d3 = limiter.check_and_record("k1", max_requests=2, window_seconds=10.0)
    assert d3.allowed is False
    assert d3.remaining == 0
    assert d3.retry_after_seconds == 5

    # Slide past oldest timestamp (t = 110.1 > 100.0 + 10.0)
    clock.advance(5.1)
    d4 = limiter.check_and_record("k1", max_requests=2, window_seconds=10.0)
    assert d4.allowed is True

    # Stale buckets are pruned and hard cap is respected.
    limiter.check_and_record("k2", max_requests=2, window_seconds=5.0)
    limiter.check_and_record("k3", max_requests=2, window_seconds=5.0)
    limiter.check_and_record("k4", max_requests=2, window_seconds=5.0)
    assert limiter.bucket_count <= 3

    clock.advance(20.0)
    limiter.check_and_record("fresh", max_requests=2, window_seconds=5.0)
    assert limiter.bucket_count == 1


def test_sliding_window_and_concurrency_limiter_thread_safety() -> None:
    limiter = SlidingWindowRateLimiter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: limiter.check_and_record(
                    "shared",
                    max_requests=5,
                    window_seconds=60.0,
                ).allowed,
                range(20),
            )
        )
    assert sum(results) == 5

    conc = ConcurrencyLimiter()
    barrier = threading.Barrier(4)
    acquired_flags: list[bool] = []
    flag_lock = threading.Lock()

    def worker() -> None:
        with conc.limit("heavy", max_concurrent=2) as ok:
            with flag_lock:
                acquired_flags.append(ok)
            barrier.wait(timeout=2.0)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert sum(acquired_flags) == 2
    assert conc.active_count("heavy") == 0


def test_extract_client_ip_prevents_xff_spoofing() -> None:
    # Default: no trusted proxies -> ignore spoofed X-Forwarded-For completely.
    assert extract_client_ip("198.51.100.10", "203.0.113.99") == "198.51.100.10"
    assert (
        extract_client_ip("198.51.100.10", "203.0.113.99", trusted_proxies=("127.0.0.1",))
        == "198.51.100.10"
    )

    # Trusted proxy -> take rightmost untrusted hop.
    assert (
        extract_client_ip(
            "127.0.0.1",
            "1.2.3.4, 203.0.113.50, 10.0.0.5",
            trusted_proxies=("127.0.0.1", "10.0.0.0/8"),
        )
        == "203.0.113.50"
    )
    assert extract_client_ip(None, None) == "unknown"


def test_rate_limit_middleware_covers_all_required_endpoints_and_429_contract() -> None:
    settings = RateLimitSettings(
        _env_file=None,
        rate_limit_auth_login_max_requests=2,
        rate_limit_auth_register_max_requests=2,
        rate_limit_routes_max_requests=2,
        rate_limit_network_edges_max_requests=2,
        rate_limit_uploads_validate_max_requests=2,
        rate_limit_uploads_confirm_max_requests=2,
        rate_limit_edge_rating_max_requests=2,
        rate_limit_map_search_max_requests=2,
    )
    clock = _FakeClock(500.0)
    rate_limiter = SlidingWindowRateLimiter(clock=clock)

    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(
        RateLimitMiddleware,
        settings=settings,
        rate_limiter=rate_limiter,
    )

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/auth/login")
    def login() -> dict[str, str]:
        return {"ok": "login"}

    @app.post("/api/auth/register")
    def register() -> dict[str, str]:
        return {"ok": "register"}

    @app.post("/api/routes")
    def routes() -> dict[str, str]:
        return {"ok": "routes"}

    @app.get("/api/network/edges")
    def network_edges() -> dict[str, str]:
        return {"ok": "edges"}

    @app.post("/api/uploads/validate")
    def uploads_validate() -> dict[str, str]:
        return {"ok": "validate"}

    @app.post("/api/uploads/{upload_id}/confirm")
    def uploads_confirm(upload_id: str) -> dict[str, str]:
        return {"ok": upload_id}

    @app.put("/api/network/edges/{edge_id}/rating")
    def edge_rating(edge_id: str) -> dict[str, str]:
        return {"ok": edge_id}

    @app.get("/api/map/search")
    def map_search() -> dict[str, str]:
        return {"ok": "search"}

    client = TestClient(app)

    # Unrelated health endpoint is never throttled.
    for _ in range(5):
        assert client.get("/api/health").status_code == 200

    # All 8 AC-88 endpoints enforce rate limits and return standard 429 + Retry-After.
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
    for method, path in endpoints:
        assert client.request(method, path).status_code == 200
        # Spoofed X-Forwarded-For must NOT bypass the limit when no trusted proxy is configured.
        second = client.request(method, path, headers={"X-Forwarded-For": "198.51.100.77"})
        assert second.status_code == 200
        blocked = client.request(method, path, headers={"X-Forwarded-For": "198.51.100.88"})
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1
        body = blocked.json()
        assert body["code"] == ErrorCode.RATE_LIMITED.value
        assert isinstance(body["message"], str) and body["message"]
        assert body["details"]["retry_after_seconds"] == int(blocked.headers["Retry-After"])


def test_rate_limit_and_concurrency_depends_factories() -> None:
    clock = _FakeClock(200.0)
    shared_rl = SlidingWindowRateLimiter(clock=clock)
    shared_cl = ConcurrencyLimiter()

    app = FastAPI()
    register_error_handlers(app)
    register_rate_limit_exception_handler(app)

    @app.get(
        "/limited",
        dependencies=[
            Depends(
                rate_limit(
                    "custom_limited",
                    max_requests=2,
                    window_seconds=30.0,
                    limiter=shared_rl,
                    key_func=lambda req: req.headers.get("x-test-user", "anon"),
                )
            )
        ],
    )
    def limited_route(request: Request) -> dict[str, str]:
        return {"user": request.headers.get("x-test-user", "anon")}

    entered = threading.Event()
    release = threading.Event()

    @app.get(
        "/heavy",
        dependencies=[
            Depends(
                concurrency_limit(
                    "custom_heavy",
                    max_concurrent=1,
                    limiter=shared_cl,
                    key_func=lambda _req: "u:1",
                )
            )
        ],
    )
    def heavy_route() -> dict[str, str]:
        entered.set()
        release.wait(timeout=2.0)
        return {"ok": "done"}

    client = TestClient(app)

    # Distinct users get independent buckets.
    assert client.get("/limited", headers={"x-test-user": "u1"}).status_code == 200
    assert client.get("/limited", headers={"x-test-user": "u1"}).status_code == 200
    resp_429 = client.get("/limited", headers={"x-test-user": "u1"})
    assert resp_429.status_code == 429
    assert resp_429.headers["Retry-After"] == "30"
    assert resp_429.json()["code"] == ErrorCode.RATE_LIMITED.value
    assert client.get("/limited", headers={"x-test-user": "u2"}).status_code == 200

    # Concurrency limit rejects overlapping request and releases slot afterward.
    def hold_slot() -> int:
        return int(client.get("/heavy").status_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(hold_slot)
        assert entered.wait(timeout=2.0)
        second_resp = client.get("/heavy")
        release.set()
        assert first_future.result(timeout=2.0) == 200

    assert second_resp.status_code == 429
    assert second_resp.headers["Retry-After"] == "1"
    assert second_resp.json()["code"] == ErrorCode.RATE_LIMITED.value
    assert shared_cl.active_count("custom_heavy:u:1") == 0


def test_enforce_active_draft_limit_and_statement_timeout() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    # Under limit -> succeeds and locks user row FOR UPDATE.
    ok_session = _RecordingSession(
        execute_results=[_FakeExecuteResult(scalar_value=7)],
        scalar_results=[2],
    )
    current_count = enforce_active_draft_limit(
        ok_session,  # type: ignore[arg-type]
        user_id=7,
        max_active_drafts=5,
        now=now,
    )
    assert current_count == 2
    assert "FOR UPDATE" in ok_session.executed_sql[0][0]
    assert "uploads.status =" in ok_session.executed_sql[1][0]

    # At limit -> raises 429 AppError(ErrorCode.DRAFT_LIMIT_EXCEEDED).
    full_session = _RecordingSession(
        execute_results=[_FakeExecuteResult(scalar_value=7)],
        scalar_results=[5],
    )
    with pytest.raises(AppError) as exc_info:
        enforce_active_draft_limit(
            full_session,  # type: ignore[arg-type]
            user_id=7,
            max_active_drafts=5,
            now=now,
        )
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == ErrorCode.DRAFT_LIMIT_EXCEEDED.value
    assert exc_info.value.details == {"active_drafts": 5, "max_active_drafts": 5}

    # Invalid arguments rejected.
    with pytest.raises(ValueError):
        enforce_active_draft_limit(ok_session, user_id=True, max_active_drafts=5, now=now)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        enforce_active_draft_limit(ok_session, user_id=1, max_active_drafts=0, now=now)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        naive_dt = datetime(2026, 1, 1)
        enforce_active_draft_limit(ok_session, user_id=1, max_active_drafts=5, now=naive_dt)  # type: ignore[arg-type]

    # set_local_statement_timeout validates strict positive int and issues parameterized set_config.
    timeout_session = _RecordingSession()
    applied = set_local_statement_timeout(timeout_session, timeout_ms=2500)  # type: ignore[arg-type]
    assert applied == 2500
    sql, bound = timeout_session.executed_sql[0]
    assert "set_config('statement_timeout'" in sql
    assert bound == {"timeout_ms": "2500ms"}

    for invalid_timeout in (True, False, 0, -100, MAX_STATEMENT_TIMEOUT_MS + 1, "500"):
        with pytest.raises(ValueError):
            set_local_statement_timeout(timeout_session, timeout_ms=invalid_timeout)  # type: ignore[arg-type]


def test_rate_limit_settings_rejects_bool_and_invalid_proxy_cidr() -> None:
    with pytest.raises(ValidationError):
        RateLimitSettings(_env_file=None, rate_limit_auth_login_max_requests=True)

    with pytest.raises(ValidationError):
        RateLimitSettings(_env_file=None, rate_limit_trusted_proxies="not-an-ip")

    policy = EndpointRatePolicy(
        name="p",
        method="POST",
        path_pattern=re.compile(r"^/api/auth/login$"),
        max_requests=5,
        window_seconds=60.0,
    )
    assert policy.matches("POST", "/api/auth/login") is True
    assert policy.matches("POST", "/api/auth/login/") is True
    assert policy.matches("GET", "/api/auth/login") is False
