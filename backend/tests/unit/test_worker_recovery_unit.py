"""Unit tests for T-012 Procrastinate worker app, lease fencing, reconciler, and alerts."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import procrastinate
import pytest
from procrastinate import exceptions as procrastinate_exceptions
from pydantic import ValidationError

from app.contracts.common import RejectionCode
from app.core.config import Settings
from app.workers import app as worker_app_module
from app.workers import lease as lease_module
from app.workers import reconciler as reconciler_module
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
    TASK_INGEST_BATCH_FILE,
    TASK_INGEST_UPLOAD,
    TASK_RECONCILE_STALLED,
    TASK_SEND_BATCH_EMAIL,
    WorkerSettings,
    WorkerTaskHandlers,
    batch_email_queueing_lock,
    batch_file_queueing_lock,
    build_cli_parser,
    create_worker_app,
    enqueue_batch_email,
    enqueue_batch_file_ingestion,
    enqueue_maintenance_job,
    enqueue_upload_ingestion,
    parse_queue_names,
    resolve_default_worker_handlers,
    to_psycopg_dsn,
    upload_queueing_lock,
)
from app.workers.app import (
    main as worker_main,
)
from app.workers.lease import (
    MAX_BACKOFF_EXPONENT,
    MAX_RETRY_BACKOFF_SECONDS,
    LeaseHeartbeatThread,
    OperationalAlertHook,
    StaleAttemptError,
    StructuredLogAlertHook,
    TechnicalFailureAlert,
    claim_batch_file_attempt,
    claim_upload_attempt,
    compute_retry_backoff_seconds,
    dispatch_technical_failure_alert,
    mark_batch_file_completed,
    mark_batch_file_failed,
    mark_batch_file_retry,
    mark_batch_file_skipped,
    mark_upload_active,
    mark_upload_rejected,
    mark_upload_retry,
    mark_upload_technical_failed,
    record_batch_file_technical_failure,
    record_upload_technical_failure,
    renew_batch_file_lease,
    renew_upload_lease,
    should_exhaust_attempts,
)
from app.workers.reconciler import reconcile_stalled_jobs

# ---------------------------------------------------------------------------
# Lightweight Recording Doubles
# ---------------------------------------------------------------------------


class _FakeMappingsResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeExecuteResult:
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        scalar: Any = None,
        rowcount: int = 0,
    ) -> None:
        self._rows = rows or []
        self._scalar = scalar
        self.rowcount = rowcount

    def mappings(self) -> _FakeMappingsResult:
        return _FakeMappingsResult(self._rows)

    def scalar_one(self) -> Any:
        return self._scalar


class _FakeSavepoint:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.is_active = True

    def commit(self) -> None:
        self.is_active = False
        self._events.append("savepoint_commit")

    def rollback(self) -> None:
        self.is_active = False
        self._events.append("savepoint_rollback")

    def __enter__(self) -> _FakeSavepoint:
        self._events.append("savepoint_enter")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        if exc_type is not None:
            self.rollback()
        else:
            self.commit()
        return False


class _FakeTransaction:
    def __init__(self, events: list[str], *, fail_on_commit: Exception | None = None) -> None:
        self._events = events
        self._fail_on_commit = fail_on_commit

    def __enter__(self) -> _FakeTransaction:
        self._events.append("tx_begin")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        if exc_type is not None:
            self._events.append("tx_rollback")
            return False
        if self._fail_on_commit is not None:
            self._events.append("tx_commit_failed")
            raise self._fail_on_commit
        self._events.append("tx_commit")
        return False


class _FakeSession:
    def __init__(
        self,
        *,
        results: list[_FakeExecuteResult] | None = None,
        events: list[str] | None = None,
        fail_on_commit: Exception | None = None,
        driver_connection: Any = None,
    ) -> None:
        self._results = list(results or [])
        self.events = events if events is not None else []
        self._fail_on_commit = fail_on_commit
        self._driver_connection = driver_connection or object()
        self.executed: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        return False

    def begin(self) -> _FakeTransaction:
        return _FakeTransaction(self.events, fail_on_commit=self._fail_on_commit)

    def begin_nested(self) -> _FakeSavepoint:
        return _FakeSavepoint(self.events)

    def connection(self) -> Any:
        class _Raw:
            def __init__(self, drv: Any) -> None:
                self.driver_connection = drv

        class _Conn:
            def __init__(self, drv: Any) -> None:
                self.connection = _Raw(drv)

        return _Conn(self._driver_connection)

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeExecuteResult:
        sql = str(statement)
        self.executed.append((sql, dict(params or {})))
        self.events.append(f"sql:{sql.strip().split()[0].upper()}")
        if self._results:
            return self._results.pop(0)
        return _FakeExecuteResult()


# ---------------------------------------------------------------------------
# 1. Worker App, Priority Queues, Settings & Hardened CLI (app.py, AC-90)
# ---------------------------------------------------------------------------


def test_queue_names_priorities_and_locks() -> None:
    assert QUEUE_USER_UPLOADS == "user_uploads"
    assert QUEUE_BATCH_FILES == "batch_files"
    assert QUEUE_EMAILS == "emails"
    assert QUEUE_MAINTENANCE == "maintenance"
    assert ALL_WORKER_QUEUES == (
        "user_uploads",
        "batch_files",
        "emails",
        "maintenance",
    )

    assert PRIORITY_USER_UPLOAD == 100
    assert PRIORITY_BATCH_FILE == 10
    assert PRIORITY_EMAIL == 5
    assert PRIORITY_MAINTENANCE == 0
    assert (
        PRIORITY_USER_UPLOAD
        > PRIORITY_BATCH_FILE
        > PRIORITY_EMAIL
        > PRIORITY_MAINTENANCE
    )

    uid = uuid4()
    bid = uuid4()
    assert upload_queueing_lock(uid) == f"upload:{uid}"
    assert batch_file_queueing_lock(42) == "batch_file:42"
    assert batch_email_queueing_lock(bid) == f"batch_email:{bid}"

    for bad_id in (True, False, 0, -1):
        with pytest.raises(ValueError):
            batch_file_queueing_lock(bad_id)


def test_to_psycopg_dsn_and_worker_settings_validation() -> None:
    assert (
        to_psycopg_dsn("postgresql+psycopg://u:p@localhost:5432/ontrack")
        == "postgresql://u:p@localhost:5432/ontrack"
    )
    assert to_psycopg_dsn("postgres://u:p@db/app") == "postgresql://u:p@db/app"
    with pytest.raises(ValueError):
        to_psycopg_dsn("   ")

    defaults = WorkerSettings(_env_file=None)
    assert defaults.worker_concurrency == 1
    assert defaults.worker_reconcile_batch_limit == 100

    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None, worker_concurrency=True)
    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None, worker_retry_backoff_base_s=False)
    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None, worker_reconcile_pending_grace_s=float("nan"))


def test_cli_parser_drops_poc_dsn_and_ready_file_flags() -> None:
    parser = build_cli_parser()
    option_strings = {opt for action in parser._actions for opt in action.option_strings}
    assert "--database-url" not in option_strings
    assert "--ready-file" not in option_strings
    assert {"--queues", "--concurrency", "--one-shot"}.issubset(option_strings)

    parsed = parser.parse_args(["--queues", "user_uploads,batch_files", "--concurrency", "2"])
    assert parse_queue_names(parsed.queues) == ("user_uploads", "batch_files")
    assert parsed.concurrency == 2
    assert parsed.one_shot is False

    with pytest.raises(ValueError):
        parse_queue_names("unknown_queue")
    with pytest.raises(ValueError):
        parse_queue_names("")


def test_resolve_default_worker_handlers_and_main_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers = resolve_default_worker_handlers()
    assert isinstance(handlers, WorkerTaskHandlers)
    assert callable(handlers.on_ingest_upload)
    assert callable(handlers.on_ingest_batch_file)
    assert callable(handlers.on_send_batch_email)
    assert callable(handlers.on_reconcile)

    sentinel_handlers = WorkerTaskHandlers()
    captured: dict[str, Any] = {}

    def fake_resolve() -> WorkerTaskHandlers:
        return sentinel_handlers

    def fake_run_worker(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(worker_app_module, "resolve_default_worker_handlers", fake_resolve)
    monkeypatch.setattr(worker_app_module, "run_worker", fake_run_worker)

    exit_code = worker_main(["--queues", "user_uploads,emails", "--concurrency", "3", "--one-shot"])
    assert exit_code == 0
    assert captured["queues"] == ("user_uploads", "emails")
    assert captured["concurrency"] == 3
    assert captured["wait"] is False
    assert captured["install_signal_handlers"] is True
    assert captured["handlers"] is sentinel_handlers


def test_create_worker_app_registers_prioritized_tasks_and_disposes_owned_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disposed_flags: list[bool] = []

    class _FakeEngine:
        def dispose(self) -> None:
            disposed_flags.append(True)

    monkeypatch.setattr(worker_app_module, "create_db_engine", lambda _settings: _FakeEngine())
    monkeypatch.setattr(
        worker_app_module,
        "create_session_factory",
        lambda _engine: (lambda: _FakeSession()),
    )

    core_settings = Settings(_env_file=None)
    with create_worker_app(
        core_settings=core_settings,
        worker_settings=WorkerSettings(_env_file=None),
        sync_only=True,
    ) as runtime:
        tasks = runtime.app.tasks
        assert TASK_INGEST_UPLOAD in tasks
        assert TASK_INGEST_BATCH_FILE in tasks
        assert TASK_SEND_BATCH_EMAIL in tasks
        assert TASK_RECONCILE_STALLED in tasks

        assert tasks[TASK_INGEST_UPLOAD].queue == QUEUE_USER_UPLOADS
        assert tasks[TASK_INGEST_UPLOAD].priority == PRIORITY_USER_UPLOAD
        assert tasks[TASK_INGEST_BATCH_FILE].queue == QUEUE_BATCH_FILES
        assert tasks[TASK_INGEST_BATCH_FILE].priority == PRIORITY_BATCH_FILE
        assert tasks[TASK_SEND_BATCH_EMAIL].queue == QUEUE_EMAILS
        assert tasks[TASK_SEND_BATCH_EMAIL].priority == PRIORITY_EMAIL
        assert tasks[TASK_RECONCILE_STALLED].queue == QUEUE_MAINTENANCE
        assert tasks[TASK_RECONCILE_STALLED].priority == PRIORITY_MAINTENANCE

    assert runtime.closed is True
    assert disposed_flags == [True]

    # When session_factory is injected externally, close() must NOT create/dispose an engine.
    disposed_flags.clear()
    with create_worker_app(
        core_settings=core_settings,
        worker_settings=WorkerSettings(_env_file=None),
        session_factory=lambda: _FakeSession(),  # type: ignore[arg-type,return-value]
        sync_only=True,
        handlers=WorkerTaskHandlers(),
    ) as injected_runtime:
        assert injected_runtime.closed is False
    assert disposed_flags == []


def test_transactional_enqueue_helpers_set_priority_queue_lock_and_driver_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, Any]] = []
    next_id = 100

    class _FakeDeferrer:
        def __init__(self, cfg: dict[str, Any]) -> None:
            self._cfg = cfg

        def defer(self, **kwargs: Any) -> int:
            nonlocal next_id
            next_id += 1
            captured_calls.append({**self._cfg, "kwargs": kwargs})
            return next_id

    class _FakeProcrastinateApp:
        def __init__(self, *, connector: Any) -> None:
            self.connector = connector

        def configure_task(self, *, name: str, **kwargs: Any) -> _FakeDeferrer:
            return _FakeDeferrer({"name": name, **kwargs})

    monkeypatch.setattr(procrastinate, "App", _FakeProcrastinateApp)

    sentinel_conn = object()
    session = _FakeSession(driver_connection=sentinel_conn)
    uid = uuid4()
    bid = uuid4()
    sched = datetime(2026, 11, 28, 12, 5, tzinfo=UTC)

    j1 = enqueue_upload_ingestion(session, uid, schedule_at=sched)  # type: ignore[arg-type]
    j2 = enqueue_batch_file_ingestion(session, 77)  # type: ignore[arg-type]
    j3 = enqueue_batch_email(session, bid)  # type: ignore[arg-type]
    j4 = enqueue_maintenance_job(session)  # type: ignore[arg-type]

    assert (j1, j2, j3, j4) == (101, 102, 103, 104)
    assert captured_calls[0]["name"] == TASK_INGEST_UPLOAD
    assert captured_calls[0]["queue"] == QUEUE_USER_UPLOADS
    assert captured_calls[0]["priority"] == PRIORITY_USER_UPLOAD
    assert captured_calls[0]["queueing_lock"] == f"upload:{uid}"
    assert captured_calls[0]["connection"] is sentinel_conn
    assert captured_calls[0]["schedule_at"] == sched
    assert captured_calls[0]["kwargs"] == {"upload_id": str(uid)}

    assert captured_calls[1]["name"] == TASK_INGEST_BATCH_FILE
    assert captured_calls[1]["queue"] == QUEUE_BATCH_FILES
    assert captured_calls[1]["priority"] == PRIORITY_BATCH_FILE
    assert captured_calls[1]["queueing_lock"] == "batch_file:77"
    assert captured_calls[1]["connection"] is sentinel_conn
    assert captured_calls[1]["kwargs"] == {"batch_file_id": 77}

    assert captured_calls[2]["queue"] == QUEUE_EMAILS
    assert captured_calls[2]["priority"] == PRIORITY_EMAIL
    assert captured_calls[2]["queueing_lock"] == f"batch_email:{bid}"

    assert captured_calls[3]["queue"] == QUEUE_MAINTENANCE
    assert captured_calls[3]["priority"] == PRIORITY_MAINTENANCE


# ---------------------------------------------------------------------------
# 2. Lease Claiming, Backoff, Heartbeat Thread, Fencing & Alerts (lease.py)
# ---------------------------------------------------------------------------


def test_backoff_capping_and_bool_rejection() -> None:
    assert compute_retry_backoff_seconds(1, base_seconds=5.0) == 5.0
    assert compute_retry_backoff_seconds(2, base_seconds=5.0) == 10.0
    assert compute_retry_backoff_seconds(3, base_seconds=5.0) == 20.0
    # Extreme attempt counts must be capped cleanly without overflow.
    assert (
        compute_retry_backoff_seconds(10_000, base_seconds=5.0)
        == min(5.0 * (2**MAX_BACKOFF_EXPONENT), MAX_RETRY_BACKOFF_SECONDS)
    )

    assert should_exhaust_attempts(4, max_attempts=5) is False
    assert should_exhaust_attempts(5, max_attempts=5) is True

    for bad_attempt in (True, False, 0, -2):
        with pytest.raises(ValueError):
            compute_retry_backoff_seconds(bad_attempt)
        with pytest.raises(ValueError):
            should_exhaust_attempts(bad_attempt, max_attempts=5)

    with pytest.raises(ValueError):
        compute_retry_backoff_seconds(1, base_seconds=True)
    with pytest.raises(ValueError):
        compute_retry_backoff_seconds(1, base_seconds=float("inf"))


def test_claim_and_renew_for_uploads_and_batch_files() -> None:
    uid = uuid4()
    aid = uuid4()
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    upload_session = _FakeSession(
        results=[
            _FakeExecuteResult(
                rows=[
                    {
                        "id": uid,
                        "active_attempt_id": aid,
                        "attempt_count": 1,
                        "status": "PROCESSING",
                        "processing_started_at": now,
                        "last_heartbeat_at": now,
                        "lease_expires_at": now + timedelta(seconds=60),
                    }
                ]
            ),
            _FakeExecuteResult(rowcount=1),
            _FakeExecuteResult(rowcount=0),
        ]
    )
    claim = claim_upload_attempt(
        upload_session,  # type: ignore[arg-type]
        uid,
        lease_duration_s=60.0,
        attempt_id=aid,
        now=now,
    )
    assert claim.claimed is True
    assert claim.attempt_id == aid
    assert claim.attempt_count == 1
    assert claim.status == "PROCESSING"

    assert (
        renew_upload_lease(
            upload_session,  # type: ignore[arg-type]
            uid,
            aid,
            lease_duration_s=60.0,
            now=now,
        )
        is True
    )
    assert (
        renew_upload_lease(
            upload_session,  # type: ignore[arg-type]
            uid,
            uuid4(),
            lease_duration_s=60.0,
            now=now,
        )
        is False
    )
    assert "active_attempt_id = :attempt_id" in upload_session.executed[1][0]

    # Batch file claim + renew
    bf_aid = uuid4()
    bf_session = _FakeSession(
        results=[
            _FakeExecuteResult(
                rows=[
                    {
                        "id": 99,
                        "active_attempt_id": bf_aid,
                        "attempt_count": 2,
                        "status": "PROCESSING",
                        "processing_started_at": now,
                        "last_heartbeat_at": now,
                        "lease_expires_at": now + timedelta(seconds=90),
                    }
                ]
            ),
            _FakeExecuteResult(rowcount=1),
        ]
    )
    bf_claim = claim_batch_file_attempt(
        bf_session,  # type: ignore[arg-type]
        99,
        lease_duration_s=90.0,
        attempt_id=bf_aid,
        now=now,
    )
    assert bf_claim.claimed is True
    assert bf_claim.batch_file_id == 99
    assert bf_claim.attempt_count == 2
    assert (
        renew_batch_file_lease(bf_session, 99, bf_aid, lease_duration_s=90.0, now=now)  # type: ignore[arg-type]
        is True
    )
    assert "active_attempt_id = :attempt_id" in bf_session.executed[1][0]

    # Invalid arguments rejected
    with pytest.raises(ValueError):
        claim_upload_attempt(upload_session, uid, lease_duration_s=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        claim_batch_file_attempt(bf_session, 0, lease_duration_s=30.0)  # type: ignore[arg-type]


def test_lease_heartbeat_thread_renews_handles_errors_and_stops_on_lease_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = uuid4()
    aid = uuid4()
    outcomes: list[bool | Exception] = [True, RuntimeError("transient db blip"), True, False]

    def fake_renew(
        session: Any,
        upload_id: UUID,
        attempt_id: UUID,
        *,
        lease_duration_s: float | None = None,
        now: datetime | None = None,
    ) -> bool:
        _ = (session, upload_id, attempt_id, lease_duration_s, now)
        if not outcomes:
            return False
        nxt = outcomes.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(lease_module, "renew_upload_lease", fake_renew)

    with LeaseHeartbeatThread(
        lambda: _FakeSession(),  # type: ignore[arg-type,return-value]
        entity_type="upload",
        entity_id=uid,
        attempt_id=aid,
        lease_duration_s=1.0,
        heartbeat_interval_s=0.02,
    ) as hb:
        deadline = time.monotonic() + 2.0
        while not hb.lease_lost and time.monotonic() < deadline:
            time.sleep(0.01)

    assert hb.renewals_succeeded == 2
    assert hb.lease_lost is True
    assert isinstance(hb.last_error, RuntimeError)

    # Rejects invalid intervals / bools
    with pytest.raises(ValueError):
        LeaseHeartbeatThread(
            lambda: _FakeSession(),  # type: ignore[arg-type,return-value]
            entity_type="upload",
            entity_id=uid,
            attempt_id=aid,
            lease_duration_s=10.0,
            heartbeat_interval_s=10.0,
        )
    with pytest.raises(ValueError):
        LeaseHeartbeatThread(
            lambda: _FakeSession(),  # type: ignore[arg-type,return-value]
            entity_type="batch_file",
            entity_id=True,
            attempt_id=aid,
            lease_duration_s=10.0,
            heartbeat_interval_s=2.0,
        )


def test_universal_fencing_blocks_all_upload_and_batch_file_transitions_with_rollback() -> None:
    uid = uuid4()
    aid = uuid4()
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    # All 4 upload transitions must fence on active_attempt_id and rollback savepoint on 0 rows.
    upload_calls: list[tuple[str, Any]] = [
        ("ACTIVE", lambda s: mark_upload_active(s, uid, aid, track_id="trk-1", now=now)),
        (
            "REJECTED",
            lambda s: mark_upload_rejected(
                s,
                uid,
                aid,
                rejection_code=RejectionCode.DEGENERATE_GEOMETRY,
                now=now,
            ),
        ),
        ("RETRY", lambda s: mark_upload_retry(s, uid, aid, now=now)),
        ("TECHNICAL_FAILED", lambda s: mark_upload_technical_failed(s, uid, aid, now=now)),
    ]

    for expected_target, caller in upload_calls:
        # 1. Stale attempt (0 rows) -> savepoint rollback + StaleAttemptError
        stale_events: list[str] = []
        stale_session = _FakeSession(results=[_FakeExecuteResult(rows=[])], events=stale_events)
        with pytest.raises(StaleAttemptError) as exc_info:
            caller(stale_session)
        assert exc_info.value.entity_type == "upload"
        assert exc_info.value.target_status == expected_target
        assert "savepoint_rollback" in stale_events
        assert "savepoint_commit" not in stale_events
        assert "AND status = 'PROCESSING'" in stale_session.executed[0][0]
        assert "AND active_attempt_id = :attempt_id" in stale_session.executed[0][0]

        # 2. Valid attempt (1 row) -> savepoint commit + alert only on TECHNICAL_FAILED
        ok_events: list[str] = []
        ok_session = _FakeSession(
            results=[_FakeExecuteResult(rows=[{"attempt_count": 3, "processed_at": now}])],
            events=ok_events,
        )
        res = caller(ok_session)
        assert res.target_status == expected_target
        assert "savepoint_commit" in ok_events
        if expected_target == "TECHNICAL_FAILED":
            assert res.alert is not None
            assert res.alert.credit_preserved is True
            assert res.alert.entity_id == str(uid)
        else:
            assert res.alert is None

    # All 4 batch_file transitions must fence on active_attempt_id and rollback savepoint on 0 rows.
    batch_calls: list[tuple[str, Any]] = [
        ("COMPLETED", lambda s: mark_batch_file_completed(s, 55, aid, track_id="trk-2", now=now)),
        ("SKIPPED", lambda s: mark_batch_file_skipped(s, 55, aid, now=now)),
        ("RETRY", lambda s: mark_batch_file_retry(s, 55, aid, now=now)),
        ("FAILED", lambda s: mark_batch_file_failed(s, 55, aid, now=now)),
    ]

    for expected_target, caller in batch_calls:
        stale_events = []
        stale_session = _FakeSession(results=[_FakeExecuteResult(rows=[])], events=stale_events)
        with pytest.raises(StaleAttemptError) as exc_info:
            caller(stale_session)
        assert exc_info.value.entity_type == "batch_file"
        assert exc_info.value.target_status == expected_target
        assert "savepoint_rollback" in stale_events
        assert "AND active_attempt_id = :attempt_id" in stale_session.executed[0][0]

        ok_session = _FakeSession(
            results=[_FakeExecuteResult(rows=[{"attempt_count": 5, "finished_at": now}])],
        )
        res = caller(ok_session)
        assert res.target_status == expected_target
        if expected_target == "FAILED":
            assert res.alert is not None
            assert res.alert.credit_preserved is False
            assert res.alert.entity_id == "55"
        else:
            assert res.alert is None


def test_record_technical_failure_retry_vs_exhaustion_and_alert_hooks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    uid = uuid4()
    aid = uuid4()
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    # Attempt 2 of 5 -> RETRY (no alert)
    retry_session = _FakeSession(
        results=[_FakeExecuteResult(rows=[{"attempt_count": 2, "processed_at": None}])]
    )
    retry_res = record_upload_technical_failure(
        retry_session,  # type: ignore[arg-type]
        uid,
        aid,
        attempt_count=2,
        max_attempts=5,
        now=now,
    )
    assert retry_res.target_status == "RETRY"
    assert retry_res.alert is None

    # Attempt 5 of 5 -> TECHNICAL_FAILED with alert
    exhaust_session = _FakeSession(
        results=[_FakeExecuteResult(rows=[{"attempt_count": 5, "processed_at": now}])]
    )
    exhaust_res = record_upload_technical_failure(
        exhaust_session,  # type: ignore[arg-type]
        uid,
        aid,
        attempt_count=5,
        max_attempts=5,
        now=now,
    )
    assert exhaust_res.target_status == "TECHNICAL_FAILED"
    assert exhaust_res.alert is not None

    # Batch file exhaustion -> FAILED with alert
    bf_exhaust_session = _FakeSession(
        results=[_FakeExecuteResult(rows=[{"attempt_count": 5, "finished_at": now}])]
    )
    bf_res = record_batch_file_technical_failure(
        bf_exhaust_session,  # type: ignore[arg-type]
        12,
        aid,
        attempt_count=5,
        max_attempts=5,
        now=now,
    )
    assert bf_res.target_status == "FAILED"
    assert bf_res.alert is not None

    # StructuredLogAlertHook satisfies OperationalAlertHook protocol and logs safely.
    default_hook = StructuredLogAlertHook()
    assert isinstance(default_hook, OperationalAlertHook)
    with caplog.at_level(logging.ERROR):
        assert dispatch_technical_failure_alert(exhaust_res.alert, hook=default_hook) is True
    assert "operational_alert.technical_failure" in caplog.text
    assert str(uid) in caplog.text

    # Failing custom hook is isolated without crashing post-commit flow.
    class _BrokenHook:
        def emit(self, alert: TechnicalFailureAlert) -> None:
            _ = alert
            raise RuntimeError("webhook unreachable")

    assert dispatch_technical_failure_alert(exhaust_res.alert, hook=_BrokenHook()) is False


# ---------------------------------------------------------------------------
# 3. Stalled-Job & Orphan Reconciler (reconciler.py, AC-79, QA_REPORT §4)
# ---------------------------------------------------------------------------


def test_reconciler_reclaims_exhausts_reenqueues_and_emits_alerts_post_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    uid_reclaim = uuid4()
    uid_exhaust = uuid4()
    uid_orphan = uuid4()
    events: list[str] = []

    enqueued_uploads: list[UUID] = []
    enqueued_batches: list[int] = []

    def fake_enqueue_upload(session: Any, upload_id: UUID) -> int:
        _ = session
        enqueued_uploads.append(upload_id)
        if upload_id == uid_orphan:
            return 502
        return 501

    def fake_enqueue_batch(session: Any, batch_file_id: int) -> int:
        _ = session
        enqueued_batches.append(batch_file_id)
        if batch_file_id == 22:
            raise procrastinate_exceptions.AlreadyEnqueued
        return 601

    monkeypatch.setattr(reconciler_module, "enqueue_upload_ingestion", fake_enqueue_upload)
    monkeypatch.setattr(reconciler_module, "enqueue_batch_file_ingestion", fake_enqueue_batch)

    session = _FakeSession(
        events=events,
        results=[
            _FakeExecuteResult(scalar=2),  # healthy uploads
            _FakeExecuteResult(scalar=1),  # healthy batch_files
            # expired uploads: 1 reclaimable (attempt 2 < 5), 1 exhausted (attempt 5 >= 5)
            _FakeExecuteResult(
                rows=[
                    {"id": uid_reclaim, "attempt_count": 2},
                    {"id": uid_exhaust, "attempt_count": 5},
                ]
            ),
            _FakeExecuteResult(rowcount=1),  # UPDATE uid_reclaim -> RETRY
            _FakeExecuteResult(scalar=False),  # _has_todo_job_for_lock(uid_reclaim)
            _FakeExecuteResult(rowcount=1),  # UPDATE uid_exhaust -> TECHNICAL_FAILED
            # expired batch_files: 1 reclaimable (attempt 1), 1 exhausted (attempt 5)
            _FakeExecuteResult(
                rows=[
                    {"id": 11, "attempt_count": 1},
                    {"id": 12, "attempt_count": 5},
                ]
            ),
            _FakeExecuteResult(rowcount=1),  # UPDATE bf 11 -> RETRY
            _FakeExecuteResult(scalar=False),  # _has_todo_job_for_lock(11)
            _FakeExecuteResult(rowcount=1),  # UPDATE bf 12 -> FAILED
            # orphan uploads
            _FakeExecuteResult(rows=[{"id": uid_orphan}]),
            # orphan batch_files (id 22 raises AlreadyEnqueued and is skipped cleanly)
            _FakeExecuteResult(rows=[{"id": 22}]),
        ],
    )

    emitted_alerts: list[TechnicalFailureAlert] = []

    class _CapturingHook:
        def emit(self, alert: TechnicalFailureAlert) -> None:
            events.append(f"alert:{alert.entity_type}:{alert.entity_id}")
            emitted_alerts.append(alert)

    result = reconcile_stalled_jobs(
        lambda: session,  # type: ignore[arg-type,return-value]
        max_attempts=5,
        pending_grace_s=30.0,
        batch_limit=50,
        now=now,
        alert_hook=_CapturingHook(),
    )

    assert result.skipped_healthy_uploads == 2
    assert result.skipped_healthy_batch_files == 1
    assert result.reclaimed_upload_ids == (uid_reclaim,)
    assert result.exhausted_upload_ids == (uid_exhaust,)
    assert result.reenqueued_upload_ids == (uid_orphan,)
    assert result.reclaimed_batch_file_ids == (11,)
    assert result.exhausted_batch_file_ids == (12,)
    assert result.reenqueued_batch_file_ids == ()
    assert result.reenqueued_job_ids == (501, 601, 502)
    assert result.alerts_dispatched == 2
    assert result.alerts_failed == 0

    # Verify alerts fired STRICTLY AFTER tx_commit!
    commit_idx = events.index("tx_commit")
    assert events.index(f"alert:upload:{uid_exhaust}") > commit_idx
    assert events.index("alert:batch_file:12") > commit_idx
    assert emitted_alerts[0].credit_preserved is True
    assert emitted_alerts[1].credit_preserved is False

    # Verify QA_REPORT §4 hardening SQL invariants:
    all_sql = "\n".join(sql for sql, _ in session.executed)
    assert "args->>" not in all_sql
    assert "processing_started_at" not in all_sql
    assert "queueing_lock" in all_sql
    assert "LIMIT :batch_limit" in all_sql
    assert "FOR UPDATE SKIP LOCKED" in all_sql
    assert "FOR UPDATE OF bf SKIP LOCKED" in all_sql


def test_reconciler_emits_zero_alerts_on_db_commit_failure_and_validates_args() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    uid_exhaust = uuid4()
    emitted: list[TechnicalFailureAlert] = []

    class _CapturingHook:
        def emit(self, alert: TechnicalFailureAlert) -> None:
            emitted.append(alert)

    failing_session = _FakeSession(
        fail_on_commit=RuntimeError("commit failed"),
        results=[
            _FakeExecuteResult(scalar=0),
            _FakeExecuteResult(scalar=0),
            _FakeExecuteResult(rows=[{"id": uid_exhaust, "attempt_count": 5}]),
            _FakeExecuteResult(rowcount=1),
            _FakeExecuteResult(rows=[]),
            _FakeExecuteResult(rows=[]),
            _FakeExecuteResult(rows=[]),
        ],
    )

    with pytest.raises(RuntimeError, match="commit failed"):
        reconcile_stalled_jobs(
            lambda: failing_session,  # type: ignore[arg-type,return-value]
            max_attempts=5,
            pending_grace_s=30.0,
            batch_limit=10,
            now=now,
            alert_hook=_CapturingHook(),
        )
    assert emitted == []

    # Invalid arguments rejected cleanly
    empty_session = _FakeSession()
    with pytest.raises(ValueError):
        reconcile_stalled_jobs(lambda: empty_session, max_attempts=True)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        reconcile_stalled_jobs(lambda: empty_session, pending_grace_s=-1.0)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        reconcile_stalled_jobs(lambda: empty_session, batch_limit=0)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        reconcile_stalled_jobs(lambda: empty_session, now=datetime(2026, 1, 1))  # type: ignore[arg-type,return-value]
