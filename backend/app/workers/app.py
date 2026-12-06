"""Production Procrastinate 3 worker app, priority queues, and transactional enqueue (T-012).

Implements ARCHITECTURE.md §4.5, SPEC AC-63/AC-79/AC-80/AC-90, and QA_REPORT.md §4 hardening:
- Distinct queues AND explicit numeric priorities (Procrastinate 3 fetches via
  ``ORDER BY priority DESC, id ASC``):
  ``user_uploads`` (100) > ``batch_files`` (10) > ``emails`` (5) > ``maintenance`` (0).
- Native ``procrastinate.SyncPsycopgConnector`` using SQLAlchemy's active ``psycopg`` v3
  ``driver_connection`` for same-transaction atomic deferral.
- Production CLI reads ``DATABASE_URL`` strictly from ``app.core.config.Settings`` (no
  ``--database-url`` or ``--ready-file`` flags) and disposes its SQLAlchemy engine cleanly.
"""

from __future__ import annotations

import argparse
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import procrastinate
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_factory

logger = logging.getLogger(__name__)

# Distinct queues + explicit numeric priorities (AC-90, Procrastinate 3 priority order).
QUEUE_USER_UPLOADS: str = "user_uploads"
QUEUE_BATCH_FILES: str = "batch_files"
QUEUE_EMAILS: str = "emails"
QUEUE_MAINTENANCE: str = "maintenance"

PRIORITY_USER_UPLOAD: int = 100
PRIORITY_BATCH_FILE: int = 10
PRIORITY_EMAIL: int = 5
PRIORITY_MAINTENANCE: int = 0

ALL_WORKER_QUEUES: tuple[str, ...] = (
    QUEUE_USER_UPLOADS,
    QUEUE_BATCH_FILES,
    QUEUE_EMAILS,
    QUEUE_MAINTENANCE,
)
_KNOWN_QUEUES: frozenset[str] = frozenset(ALL_WORKER_QUEUES)

TASK_INGEST_UPLOAD: str = "app.workers.tasks.ingest_upload"
TASK_INGEST_BATCH_FILE: str = "app.workers.tasks.ingest_batch_file"
TASK_SEND_BATCH_EMAIL: str = "app.workers.tasks.send_batch_email"
TASK_RECONCILE_STALLED: str = "app.workers.tasks.reconcile_stalled_jobs"


class WorkerSettings(BaseSettings):
    """Worker-specific operational settings supplementing ``app.core.config.Settings``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    worker_concurrency: int = Field(default=1, ge=1, le=32)
    worker_retry_backoff_base_s: float = Field(default=5.0, ge=0.0, le=3600.0)
    worker_reconcile_pending_grace_s: float = Field(default=30.0, ge=0.0, le=86_400.0)
    worker_reconcile_batch_limit: int = Field(default=100, ge=1, le=1_000)
    worker_shutdown_timeout_s: float = Field(default=30.0, ge=1.0, le=300.0)

    @field_validator(
        "worker_concurrency",
        "worker_retry_backoff_base_s",
        "worker_reconcile_pending_grace_s",
        "worker_reconcile_batch_limit",
        "worker_shutdown_timeout_s",
        mode="before",
    )
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric worker settings.")
        return value

    @field_validator(
        "worker_retry_backoff_base_s",
        "worker_reconcile_pending_grace_s",
        "worker_shutdown_timeout_s",
        mode="after",
    )
    @classmethod
    def _check_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Worker duration settings must be finite.")
        return value


@lru_cache(maxsize=1)
def get_worker_settings() -> WorkerSettings:
    """Return cached worker module settings."""
    return WorkerSettings()


def upload_queueing_lock(upload_id: UUID) -> str:
    """Return the canonical indexed Procrastinate ``queueing_lock`` for an upload."""
    return f"upload:{upload_id}"


def batch_file_queueing_lock(batch_file_id: int) -> str:
    """Return the canonical indexed Procrastinate ``queueing_lock`` for a batch file."""
    if isinstance(batch_file_id, bool) or not isinstance(batch_file_id, int) or batch_file_id <= 0:
        raise ValueError("batch_file_id must be a positive integer.")
    return f"batch_file:{batch_file_id}"


def batch_email_queueing_lock(batch_id: UUID) -> str:
    """Return the canonical indexed Procrastinate ``queueing_lock`` for a batch summary email."""
    return f"batch_email:{batch_id}"


def to_psycopg_dsn(database_url: str) -> str:
    """Convert a SQLAlchemy PostgreSQL URL (e.g. ``postgresql+psycopg://``) to a libpq DSN."""
    if not isinstance(database_url, str) or not database_url.strip():
        raise ValueError("database_url must be a non-empty PostgreSQL URL.")
    parts = urlsplit(database_url.strip())
    scheme = parts.scheme
    if "+" in scheme:
        base_scheme = scheme.split("+", 1)[0]
        if base_scheme in ("postgresql", "postgres"):
            scheme = "postgresql"
    elif scheme == "postgres":
        scheme = "postgresql"
    return urlunsplit((scheme, parts.netloc, parts.path, parts.query, parts.fragment))


def extract_driver_connection(session: Session) -> Any:
    """Extract the underlying ``psycopg`` v3 connection from an active SQLAlchemy 2 Session."""
    sa_conn = session.connection()
    raw_conn = sa_conn.connection
    driver_conn = getattr(raw_conn, "driver_connection", None)
    if driver_conn is None:
        driver_conn = getattr(raw_conn, "dbapi_connection", raw_conn)
    return driver_conn


def _validate_schedule_at(schedule_at: datetime | None) -> datetime | None:
    if schedule_at is None:
        return None
    if schedule_at.tzinfo is None:
        raise ValueError("schedule_at must be a timezone-aware datetime.")
    return schedule_at.astimezone(UTC)


def enqueue_job_in_session(
    session: Session,
    *,
    task_name: str,
    queue_name: str,
    priority: int,
    kwargs: Mapping[str, Any],
    queueing_lock: str | None = None,
    lock: str | None = None,
    schedule_at: datetime | None = None,
) -> int:
    """Defer a Procrastinate job inside the caller's active SQLAlchemy transaction.

    Uses native ``procrastinate.SyncPsycopgConnector`` bound to SQLAlchemy's active
    ``psycopg`` v3 ``driver_connection`` so enqueueing and domain writes share the exact
    same PostgreSQL transaction (commit and rollback atomically).
    """
    if not isinstance(task_name, str) or not task_name.strip():
        raise ValueError("task_name must be a non-empty string.")
    if not isinstance(queue_name, str) or not queue_name.strip():
        raise ValueError("queue_name must be a non-empty string.")
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise ValueError("priority must be an integer.")
    normalized_schedule = _validate_schedule_at(schedule_at)

    driver_conn = extract_driver_connection(session)
    app = procrastinate.App(connector=procrastinate.SyncPsycopgConnector())
    configure_kwargs: dict[str, Any] = {
        "queue": queue_name,
        "priority": priority,
        "connection": driver_conn,
    }
    if queueing_lock is not None:
        configure_kwargs["queueing_lock"] = queueing_lock
    if lock is not None:
        configure_kwargs["lock"] = lock
    if normalized_schedule is not None:
        configure_kwargs["schedule_at"] = normalized_schedule

    job_id = app.configure_task(name=task_name, **configure_kwargs).defer(**dict(kwargs))
    return int(job_id)


def enqueue_upload_ingestion(
    session: Session,
    upload_id: UUID,
    *,
    schedule_at: datetime | None = None,
    queueing_lock: str | None = None,
    lock: str | None = None,
) -> int:
    """Transactionally enqueue a user upload ingestion job at high priority (100)."""
    effective_lock = queueing_lock if queueing_lock is not None else upload_queueing_lock(upload_id)
    return enqueue_job_in_session(
        session,
        task_name=TASK_INGEST_UPLOAD,
        queue_name=QUEUE_USER_UPLOADS,
        priority=PRIORITY_USER_UPLOAD,
        kwargs={"upload_id": str(upload_id)},
        queueing_lock=effective_lock,
        lock=lock,
        schedule_at=schedule_at,
    )


def enqueue_batch_file_ingestion(
    session: Session,
    batch_file_id: int,
    *,
    schedule_at: datetime | None = None,
    queueing_lock: str | None = None,
    lock: str | None = None,
) -> int:
    """Transactionally enqueue a batch file ingestion job at lower priority (10)."""
    effective_lock = (
        queueing_lock if queueing_lock is not None else batch_file_queueing_lock(batch_file_id)
    )
    return enqueue_job_in_session(
        session,
        task_name=TASK_INGEST_BATCH_FILE,
        queue_name=QUEUE_BATCH_FILES,
        priority=PRIORITY_BATCH_FILE,
        kwargs={"batch_file_id": batch_file_id},
        queueing_lock=effective_lock,
        lock=lock,
        schedule_at=schedule_at,
    )


def enqueue_batch_email(
    session: Session,
    batch_id: UUID,
    *,
    schedule_at: datetime | None = None,
    queueing_lock: str | None = None,
    lock: str | None = None,
) -> int:
    """Transactionally enqueue a decoupled batch completion/failure email job (priority 5)."""
    effective_lock = (
        queueing_lock if queueing_lock is not None else batch_email_queueing_lock(batch_id)
    )
    return enqueue_job_in_session(
        session,
        task_name=TASK_SEND_BATCH_EMAIL,
        queue_name=QUEUE_EMAILS,
        priority=PRIORITY_EMAIL,
        kwargs={"batch_id": str(batch_id)},
        queueing_lock=effective_lock,
        lock=lock,
        schedule_at=schedule_at,
    )


def enqueue_maintenance_job(
    session: Session,
    task_name: str = TASK_RECONCILE_STALLED,
    *,
    kwargs: Mapping[str, Any] | None = None,
    queueing_lock: str | None = None,
    schedule_at: datetime | None = None,
) -> int:
    """Transactionally enqueue a maintenance job on the maintenance queue (priority 0)."""
    return enqueue_job_in_session(
        session,
        task_name=task_name,
        queue_name=QUEUE_MAINTENANCE,
        priority=PRIORITY_MAINTENANCE,
        kwargs=kwargs or {},
        queueing_lock=queueing_lock,
        schedule_at=schedule_at,
    )


UploadTaskHandler = Callable[[Callable[[], Session], UUID], Any]
BatchFileTaskHandler = Callable[[Callable[[], Session], int], Any]
BatchEmailTaskHandler = Callable[[Callable[[], Session], UUID], Any]
ReconcileTaskHandler = Callable[[Callable[[], Session]], Any]


@dataclass(frozen=True, slots=True)
class WorkerTaskHandlers:
    """Injectable domain handlers executed by registered Procrastinate tasks."""

    on_ingest_upload: UploadTaskHandler | None = None
    on_ingest_batch_file: BatchFileTaskHandler | None = None
    on_send_batch_email: BatchEmailTaskHandler | None = None
    on_reconcile: ReconcileTaskHandler | None = None


class WorkerRuntime:
    """Managed Procrastinate worker runtime with explicit SQLAlchemy engine disposal."""

    def __init__(
        self,
        *,
        app: procrastinate.App,
        session_factory: Callable[[], Session],
        engine: Engine | None = None,
        owns_engine: bool = False,
    ) -> None:
        self.app = app
        self.session_factory = session_factory
        self._engine = engine
        self._owns_engine = owns_engine
        self._closed = False

    @property
    def closed(self) -> bool:
        """Return ``True`` once ``close()`` has released managed resources."""
        return self._closed

    def close(self) -> None:
        """Dispose the owned SQLAlchemy engine cleanly (idempotent)."""
        if self._closed:
            return
        self._closed = True
        if self._owns_engine and self._engine is not None:
            self._engine.dispose()

    def __enter__(self) -> WorkerRuntime:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _ = (exc_type, exc, tb)
        self.close()


def _default_reconcile_handler(session_factory: Callable[[], Session]) -> Any:
    from app.workers.reconciler import reconcile_stalled_jobs

    return reconcile_stalled_jobs(session_factory)


def resolve_default_worker_handlers() -> WorkerTaskHandlers:
    """Lazily resolve production ingestion, batch, email, and reconcile worker handlers."""
    from app.workers.ingestion_jobs import build_ingestion_worker_handlers

    return build_ingestion_worker_handlers()


def create_worker_app(
    *,
    core_settings: Settings | None = None,
    worker_settings: WorkerSettings | None = None,
    session_factory: Callable[[], Session] | None = None,
    sync_only: bool = False,
    handlers: WorkerTaskHandlers | None = None,
) -> WorkerRuntime:
    """Build the production Procrastinate app and register prioritized task queues."""
    effective_core = core_settings or get_settings()
    _ = worker_settings or get_worker_settings()
    dsn = to_psycopg_dsn(effective_core.database_url)

    connector: Any = (
        procrastinate.SyncPsycopgConnector(conninfo=dsn)
        if sync_only
        else procrastinate.PsycopgConnector(conninfo=dsn)
    )
    app = procrastinate.App(connector=connector)

    engine: Engine | None = None
    owns_engine = False
    effective_factory: Callable[[], Session]
    if session_factory is None:
        engine = create_db_engine(effective_core)
        effective_factory = create_session_factory(engine)
        owns_engine = True
    else:
        effective_factory = session_factory

    active_handlers = handlers or WorkerTaskHandlers()

    @app.task(
        name=TASK_INGEST_UPLOAD,
        queue=QUEUE_USER_UPLOADS,
        priority=PRIORITY_USER_UPLOAD,
    )
    def ingest_upload_task(upload_id: str) -> Any:
        parsed_id = UUID(upload_id)
        if active_handlers.on_ingest_upload is None:
            raise RuntimeError("No upload ingestion handler configured for worker runtime.")
        return active_handlers.on_ingest_upload(effective_factory, parsed_id)

    @app.task(
        name=TASK_INGEST_BATCH_FILE,
        queue=QUEUE_BATCH_FILES,
        priority=PRIORITY_BATCH_FILE,
    )
    def ingest_batch_file_task(batch_file_id: int) -> Any:
        if active_handlers.on_ingest_batch_file is None:
            raise RuntimeError("No batch file ingestion handler configured for worker runtime.")
        return active_handlers.on_ingest_batch_file(effective_factory, int(batch_file_id))

    @app.task(
        name=TASK_SEND_BATCH_EMAIL,
        queue=QUEUE_EMAILS,
        priority=PRIORITY_EMAIL,
    )
    def send_batch_email_task(batch_id: str) -> Any:
        parsed_id = UUID(batch_id)
        if active_handlers.on_send_batch_email is None:
            raise RuntimeError("No batch email handler configured for worker runtime.")
        return active_handlers.on_send_batch_email(effective_factory, parsed_id)

    @app.task(
        name=TASK_RECONCILE_STALLED,
        queue=QUEUE_MAINTENANCE,
        priority=PRIORITY_MAINTENANCE,
    )
    def reconcile_stalled_jobs_task() -> Any:
        handler = active_handlers.on_reconcile or _default_reconcile_handler
        return handler(effective_factory)

    _ = (
        ingest_upload_task,
        ingest_batch_file_task,
        send_batch_email_task,
        reconcile_stalled_jobs_task,
    )

    return WorkerRuntime(
        app=app,
        session_factory=effective_factory,
        engine=engine,
        owns_engine=owns_engine,
    )


def parse_queue_names(raw_queues: str | Sequence[str] | None) -> tuple[str, ...]:
    """Validate and return ordered queue names for the worker runner."""
    if raw_queues is None:
        return ALL_WORKER_QUEUES
    if isinstance(raw_queues, str):
        candidates = [entry.strip() for entry in raw_queues.split(",") if entry.strip()]
    else:
        candidates = [entry.strip() for entry in raw_queues if entry.strip()]

    if not candidates:
        raise ValueError("At least one worker queue must be specified.")
    unknown = [queue for queue in candidates if queue not in _KNOWN_QUEUES]
    if unknown:
        raise ValueError(f"Unknown worker queue(s): {', '.join(unknown)}.")
    return tuple(dict.fromkeys(candidates))


def run_worker(
    *,
    queues: Sequence[str] | None = None,
    concurrency: int | None = None,
    wait: bool = True,
    install_signal_handlers: bool = True,
    core_settings: Settings | None = None,
    worker_settings: WorkerSettings | None = None,
    session_factory: Callable[[], Session] | None = None,
    handlers: WorkerTaskHandlers | None = None,
) -> None:
    """Run the Procrastinate worker process with clean signal shutdown and engine disposal."""
    effective_worker = worker_settings or get_worker_settings()
    effective_queues = parse_queue_names(queues)
    effective_concurrency = (
        effective_worker.worker_concurrency if concurrency is None else concurrency
    )
    if (
        isinstance(effective_concurrency, bool)
        or not isinstance(effective_concurrency, int)
        or effective_concurrency <= 0
    ):
        raise ValueError("concurrency must be a positive integer.")

    with (
        create_worker_app(
            core_settings=core_settings,
            worker_settings=effective_worker,
            session_factory=session_factory,
            sync_only=False,
            handlers=handlers,
        ) as runtime,
        runtime.app.open(),
    ):
        runtime.app.run_worker(
            queues=list(effective_queues),
            concurrency=effective_concurrency,
            wait=wait,
            install_signal_handlers=install_signal_handlers,
        )


def build_cli_parser() -> argparse.ArgumentParser:
    """Construct the hardened production worker CLI parser (no DSN or ready-file flags)."""
    parser = argparse.ArgumentParser(
        prog="python -m app.workers.app",
        description="Run the OnTrack Procrastinate background worker.",
    )
    parser.add_argument(
        "--queues",
        default=",".join(ALL_WORKER_QUEUES),
        help=(
            "Comma-separated queue names to consume "
            f"(default: {','.join(ALL_WORKER_QUEUES)})."
        ),
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Number of concurrent jobs per worker process (defaults to WORKER_CONCURRENCY).",
    )
    parser.add_argument(
        "--one-shot",
        action="store_true",
        help="Process currently queued jobs and exit cleanly instead of waiting.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Production worker CLI entrypoint reading DATABASE_URL strictly from Settings."""
    parser = build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    queues = parse_queue_names(args.queues)
    run_worker(
        queues=queues,
        concurrency=args.concurrency,
        wait=not bool(args.one_shot),
        install_signal_handlers=True,
        handlers=resolve_default_worker_handlers(),
    )
    return 0


__all__ = [
    "ALL_WORKER_QUEUES",
    "BatchEmailTaskHandler",
    "BatchFileTaskHandler",
    "PRIORITY_BATCH_FILE",
    "PRIORITY_EMAIL",
    "PRIORITY_MAINTENANCE",
    "PRIORITY_USER_UPLOAD",
    "QUEUE_BATCH_FILES",
    "QUEUE_EMAILS",
    "QUEUE_MAINTENANCE",
    "QUEUE_USER_UPLOADS",
    "ReconcileTaskHandler",
    "TASK_INGEST_BATCH_FILE",
    "TASK_INGEST_UPLOAD",
    "TASK_RECONCILE_STALLED",
    "TASK_SEND_BATCH_EMAIL",
    "UploadTaskHandler",
    "WorkerRuntime",
    "WorkerSettings",
    "WorkerTaskHandlers",
    "batch_email_queueing_lock",
    "batch_file_queueing_lock",
    "build_cli_parser",
    "create_worker_app",
    "enqueue_batch_email",
    "enqueue_batch_file_ingestion",
    "enqueue_job_in_session",
    "enqueue_maintenance_job",
    "enqueue_upload_ingestion",
    "extract_driver_connection",
    "get_worker_settings",
    "main",
    "parse_queue_names",
    "resolve_default_worker_handlers",
    "run_worker",
    "to_psycopg_dsn",
    "upload_queueing_lock",
]

if __name__ == "__main__":
    raise SystemExit(main())
