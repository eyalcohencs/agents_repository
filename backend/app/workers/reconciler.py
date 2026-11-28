"""Stalled-lease reclamation and orphaned-job reconciler for uploads & batch files (T-012).

Implements ARCHITECTURE.md §4.5, SPEC AC-79, and QA_REPORT.md §4 hardening:
- Reclaims ``PROCESSING`` rows on both ``uploads`` and ``batch_files`` **exclusively** on
  ``lease_expires_at < now()`` (never ``processing_started_at``), preserving healthy
  long-running jobs whose heartbeats keep ``lease_expires_at`` fresh.
- Enforces bounded batch ``LIMIT`` and ``FOR UPDATE SKIP LOCKED``.
- Exhausts attempts that have reached ``max_attempts`` into ``TECHNICAL_FAILED`` (uploads,
  retaining provisional credit) or ``FAILED`` (batch_files) and emits operational alerts
  **post-commit**.
- Re-enqueues aged orphaned ``PENDING``/``RETRY`` rows lacking an active Procrastinate job
  by querying indexed ``procrastinate_jobs.queueing_lock`` (never JSONB ``args->>``).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from procrastinate import exceptions as procrastinate_exceptions
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.workers.app import (
    batch_file_queueing_lock,
    enqueue_batch_file_ingestion,
    enqueue_upload_ingestion,
    get_worker_settings,
    upload_queueing_lock,
)
from app.workers.lease import (
    DEFAULT_BATCH_FILE_FAILED_MESSAGE,
    DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
    OperationalAlertHook,
    TechnicalFailureAlert,
    dispatch_technical_failure_alert,
)

logger = logging.getLogger(__name__)

_UPLOAD_LEASE_EXPIRED_RETRY_MESSAGE = "Worker lease expired; automatic retry scheduled."
_BATCH_FILE_LEASE_EXPIRED_RETRY_MESSAGE = "Worker lease expired; automatic retry scheduled."


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Summary of one bounded stalled-lease and orphaned-job reconciliation pass."""

    reclaimed_upload_ids: tuple[UUID, ...] = ()
    exhausted_upload_ids: tuple[UUID, ...] = ()
    reenqueued_upload_ids: tuple[UUID, ...] = ()
    reclaimed_batch_file_ids: tuple[int, ...] = ()
    exhausted_batch_file_ids: tuple[int, ...] = ()
    reenqueued_batch_file_ids: tuple[int, ...] = ()
    reenqueued_job_ids: tuple[int, ...] = ()
    skipped_healthy_uploads: int = 0
    skipped_healthy_batch_files: int = 0
    alerts_dispatched: int = 0
    alerts_failed: int = 0


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _validate_non_negative_float(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number.")
    as_float = float(value)
    if not math.isfinite(as_float) or as_float < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number.")
    return as_float


def _normalize_optional_now(now: datetime | None) -> datetime | None:
    if now is None:
        return None
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime.")
    return now.astimezone(UTC)


def _has_todo_job_for_lock(session: Session, queueing_lock: str) -> bool:
    """Check indexed ``procrastinate_jobs.queueing_lock`` for an existing ``todo`` job."""
    return bool(
        session.execute(
            text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM procrastinate_jobs
                    WHERE queueing_lock = :queueing_lock
                      AND status = 'todo'
                )
                """
            ),
            {"queueing_lock": queueing_lock},
        ).scalar_one()
    )


def _try_enqueue_upload_in_savepoint(session: Session, upload_id: UUID) -> int | None:
    try:
        with session.begin_nested():
            return enqueue_upload_ingestion(session, upload_id)
    except procrastinate_exceptions.AlreadyEnqueued:
        return None


def _try_enqueue_batch_file_in_savepoint(session: Session, batch_file_id: int) -> int | None:
    try:
        with session.begin_nested():
            return enqueue_batch_file_ingestion(session, batch_file_id)
    except procrastinate_exceptions.AlreadyEnqueued:
        return None


def reconcile_in_session(
    session: Session,
    *,
    max_attempts: int | None = None,
    pending_grace_s: float | None = None,
    batch_limit: int | None = None,
    now: datetime | None = None,
) -> tuple[ReconciliationResult, tuple[TechnicalFailureAlert, ...]]:
    """Run one bounded reconciliation pass inside the caller's active SQLAlchemy transaction.

    Returns ``(result, pending_alerts)``. Callers MUST dispatch ``pending_alerts`` only
    **after** the enclosing database transaction commits.
    """
    core_settings = get_settings()
    worker_settings = get_worker_settings()

    effective_max_attempts = _validate_positive_int(
        "max_attempts",
        core_settings.worker_max_attempts if max_attempts is None else max_attempts,
    )
    effective_grace = _validate_non_negative_float(
        "pending_grace_s",
        worker_settings.worker_reconcile_pending_grace_s
        if pending_grace_s is None
        else pending_grace_s,
    )
    effective_limit = _validate_positive_int(
        "batch_limit",
        worker_settings.worker_reconcile_batch_limit if batch_limit is None else batch_limit,
    )
    effective_now = _normalize_optional_now(now)
    alert_timestamp = effective_now or datetime.now(UTC)

    now_sql = ":now" if effective_now is not None else "now()"
    grace_cutoff_sql = (
        ":grace_cutoff"
        if effective_now is not None
        else "now() - make_interval(secs => CAST(:pending_grace_s AS double precision))"
    )
    base_time_params: dict[str, Any] = {}
    if effective_now is not None:
        base_time_params["now"] = effective_now
        base_time_params["grace_cutoff"] = effective_now - timedelta(seconds=effective_grace)
    else:
        base_time_params["pending_grace_s"] = effective_grace

    # 1. Count healthy PROCESSING rows (whose leases are still valid) for observability.
    skipped_healthy_uploads = int(
        session.execute(
            text(
                f"""
                SELECT COUNT(*)
                FROM uploads
                WHERE status = 'PROCESSING'
                  AND (lease_expires_at IS NULL OR lease_expires_at >= {now_sql})
                """
            ),
            base_time_params,
        ).scalar_one()
    )
    skipped_healthy_batch_files = int(
        session.execute(
            text(
                f"""
                SELECT COUNT(*)
                FROM batch_files
                WHERE status = 'PROCESSING'
                  AND (lease_expires_at IS NULL OR lease_expires_at >= {now_sql})
                """
            ),
            base_time_params,
        ).scalar_one()
    )

    reclaimed_uploads: list[UUID] = []
    exhausted_uploads: list[UUID] = []
    reenqueued_uploads: list[UUID] = []
    reclaimed_batch_files: list[int] = []
    exhausted_batch_files: list[int] = []
    reenqueued_batch_files: list[int] = []
    reenqueued_job_ids: list[int] = []
    pending_alerts: list[TechnicalFailureAlert] = []

    handled_upload_ids: set[UUID] = set()
    handled_batch_file_ids: set[int] = set()

    # 2. Reclaim genuinely abandoned PROCESSING uploads strictly on lease_expires_at < now().
    expired_upload_rows = session.execute(
        text(
            f"""
            SELECT id, attempt_count
            FROM uploads
            WHERE status = 'PROCESSING'
              AND lease_expires_at IS NOT NULL
              AND lease_expires_at < {now_sql}
            ORDER BY lease_expires_at ASC, id ASC
            LIMIT :batch_limit
            FOR UPDATE SKIP LOCKED
            """
        ),
        {**base_time_params, "batch_limit": effective_limit},
    ).mappings().all()

    for row in expired_upload_rows:
        uid = UUID(str(row["id"]))
        attempts = int(row["attempt_count"])
        handled_upload_ids.add(uid)

        if attempts >= effective_max_attempts:
            session.execute(
                text(
                    f"""
                    UPDATE uploads
                    SET status = 'TECHNICAL_FAILED',
                        active_attempt_id = NULL,
                        lease_expires_at = NULL,
                        error_category = 'LEASE_EXPIRED_EXHAUSTED',
                        safe_error_message = :msg,
                        processed_at = {now_sql}
                    WHERE id = :upload_id
                      AND status = 'PROCESSING'
                      AND lease_expires_at < {now_sql}
                    """
                ),
                {
                    **base_time_params,
                    "upload_id": uid,
                    "msg": DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
                },
            )
            exhausted_uploads.append(uid)
            pending_alerts.append(
                TechnicalFailureAlert(
                    entity_type="upload",
                    entity_id=str(uid),
                    attempt_count=attempts,
                    error_category="LEASE_EXPIRED_EXHAUSTED",
                    safe_message=DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
                    occurred_at=alert_timestamp,
                    credit_preserved=True,
                )
            )
        else:
            session.execute(
                text(
                    f"""
                    UPDATE uploads
                    SET status = 'RETRY',
                        active_attempt_id = NULL,
                        lease_expires_at = NULL,
                        error_category = 'WORKER_LEASE_EXPIRED',
                        safe_error_message = :msg
                    WHERE id = :upload_id
                      AND status = 'PROCESSING'
                      AND lease_expires_at < {now_sql}
                    """
                ),
                {
                    **base_time_params,
                    "upload_id": uid,
                    "msg": _UPLOAD_LEASE_EXPIRED_RETRY_MESSAGE,
                },
            )
            reclaimed_uploads.append(uid)
            if not _has_todo_job_for_lock(session, upload_queueing_lock(uid)):
                job_id = _try_enqueue_upload_in_savepoint(session, uid)
                if job_id is not None:
                    reenqueued_job_ids.append(job_id)

    # 3. Reclaim genuinely abandoned PROCESSING batch_files strictly on lease_expires_at < now().
    expired_batch_rows = session.execute(
        text(
            f"""
            SELECT id, attempt_count
            FROM batch_files
            WHERE status = 'PROCESSING'
              AND lease_expires_at IS NOT NULL
              AND lease_expires_at < {now_sql}
            ORDER BY lease_expires_at ASC, id ASC
            LIMIT :batch_limit
            FOR UPDATE SKIP LOCKED
            """
        ),
        {**base_time_params, "batch_limit": effective_limit},
    ).mappings().all()

    for row in expired_batch_rows:
        bf_id = int(row["id"])
        attempts = int(row["attempt_count"])
        handled_batch_file_ids.add(bf_id)

        if attempts >= effective_max_attempts:
            session.execute(
                text(
                    f"""
                    UPDATE batch_files
                    SET status = 'FAILED',
                        active_attempt_id = NULL,
                        lease_expires_at = NULL,
                        error_category = 'LEASE_EXPIRED_EXHAUSTED',
                        safe_reason = :msg,
                        finished_at = {now_sql}
                    WHERE id = :batch_file_id
                      AND status = 'PROCESSING'
                      AND lease_expires_at < {now_sql}
                    """
                ),
                {
                    **base_time_params,
                    "batch_file_id": bf_id,
                    "msg": DEFAULT_BATCH_FILE_FAILED_MESSAGE,
                },
            )
            exhausted_batch_files.append(bf_id)
            pending_alerts.append(
                TechnicalFailureAlert(
                    entity_type="batch_file",
                    entity_id=str(bf_id),
                    attempt_count=attempts,
                    error_category="LEASE_EXPIRED_EXHAUSTED",
                    safe_message=DEFAULT_BATCH_FILE_FAILED_MESSAGE,
                    occurred_at=alert_timestamp,
                    credit_preserved=False,
                )
            )
        else:
            session.execute(
                text(
                    f"""
                    UPDATE batch_files
                    SET status = 'RETRY',
                        active_attempt_id = NULL,
                        lease_expires_at = NULL,
                        error_category = 'WORKER_LEASE_EXPIRED',
                        safe_reason = :msg
                    WHERE id = :batch_file_id
                      AND status = 'PROCESSING'
                      AND lease_expires_at < {now_sql}
                    """
                ),
                {
                    **base_time_params,
                    "batch_file_id": bf_id,
                    "msg": _BATCH_FILE_LEASE_EXPIRED_RETRY_MESSAGE,
                },
            )
            reclaimed_batch_files.append(bf_id)
            if not _has_todo_job_for_lock(session, batch_file_queueing_lock(bf_id)):
                job_id = _try_enqueue_batch_file_in_savepoint(session, bf_id)
                if job_id is not None:
                    reenqueued_job_ids.append(job_id)

    # 4. Re-enqueue aged orphaned PENDING/RETRY uploads using indexed queueing_lock lookup.
    orphan_upload_rows = session.execute(
        text(
            f"""
            SELECT u.id
            FROM uploads AS u
            WHERE u.status IN ('PENDING', 'RETRY')
              AND COALESCE(u.last_heartbeat_at, u.accepted_at, u.created_at) <= {grace_cutoff_sql}
              AND NOT EXISTS (
                  SELECT 1
                  FROM procrastinate_jobs AS j
                  WHERE j.queueing_lock = ('upload:' || u.id::text)
                    AND (
                        j.status = 'todo'
                        OR (u.status = 'PENDING' AND j.status = 'doing')
                    )
              )
            ORDER BY u.created_at ASC, u.id ASC
            LIMIT :batch_limit
            FOR UPDATE SKIP LOCKED
            """
        ),
        {**base_time_params, "batch_limit": effective_limit},
    ).mappings().all()

    for row in orphan_upload_rows:
        uid = UUID(str(row["id"]))
        if uid in handled_upload_ids:
            continue
        job_id = _try_enqueue_upload_in_savepoint(session, uid)
        if job_id is not None:
            reenqueued_uploads.append(uid)
            reenqueued_job_ids.append(job_id)

    # 5. Re-enqueue aged orphaned PENDING/RETRY batch_files using indexed queueing_lock lookup.
    orphan_batch_rows = session.execute(
        text(
            f"""
            SELECT bf.id
            FROM batch_files AS bf
            JOIN batch_imports AS bi ON bi.id = bf.batch_id
            WHERE bf.status IN ('PENDING', 'RETRY')
              AND COALESCE(bf.last_heartbeat_at, bf.started_at, bi.started_at) <= {grace_cutoff_sql}
              AND NOT EXISTS (
                  SELECT 1
                  FROM procrastinate_jobs AS j
                  WHERE j.queueing_lock = ('batch_file:' || bf.id::text)
                    AND (
                        j.status = 'todo'
                        OR (bf.status = 'PENDING' AND j.status = 'doing')
                    )
              )
            ORDER BY bf.id ASC
            LIMIT :batch_limit
            FOR UPDATE OF bf SKIP LOCKED
            """
        ),
        {**base_time_params, "batch_limit": effective_limit},
    ).mappings().all()

    for row in orphan_batch_rows:
        bf_id = int(row["id"])
        if bf_id in handled_batch_file_ids:
            continue
        job_id = _try_enqueue_batch_file_in_savepoint(session, bf_id)
        if job_id is not None:
            reenqueued_batch_files.append(bf_id)
            reenqueued_job_ids.append(job_id)

    result = ReconciliationResult(
        reclaimed_upload_ids=tuple(reclaimed_uploads),
        exhausted_upload_ids=tuple(exhausted_uploads),
        reenqueued_upload_ids=tuple(reenqueued_uploads),
        reclaimed_batch_file_ids=tuple(reclaimed_batch_files),
        exhausted_batch_file_ids=tuple(exhausted_batch_files),
        reenqueued_batch_file_ids=tuple(reenqueued_batch_files),
        reenqueued_job_ids=tuple(reenqueued_job_ids),
        skipped_healthy_uploads=skipped_healthy_uploads,
        skipped_healthy_batch_files=skipped_healthy_batch_files,
    )
    return result, tuple(pending_alerts)


def reconcile_stalled_jobs(
    session_factory: Callable[[], Session],
    *,
    max_attempts: int | None = None,
    pending_grace_s: float | None = None,
    batch_limit: int | None = None,
    now: datetime | None = None,
    alert_hook: OperationalAlertHook | None = None,
) -> ReconciliationResult:
    """Reclaim abandoned leases, re-enqueue orphaned jobs, and emit alerts post-commit."""
    with session_factory() as session, session.begin():
        result, pending_alerts = reconcile_in_session(
            session,
            max_attempts=max_attempts,
            pending_grace_s=pending_grace_s,
            batch_limit=batch_limit,
            now=now,
        )

    # DB transaction is committed; dispatch operational alerts post-commit.
    dispatched = 0
    failed = 0
    for alert in pending_alerts:
        if dispatch_technical_failure_alert(alert, hook=alert_hook):
            dispatched += 1
        else:
            failed += 1

    return ReconciliationResult(
        reclaimed_upload_ids=result.reclaimed_upload_ids,
        exhausted_upload_ids=result.exhausted_upload_ids,
        reenqueued_upload_ids=result.reenqueued_upload_ids,
        reclaimed_batch_file_ids=result.reclaimed_batch_file_ids,
        exhausted_batch_file_ids=result.exhausted_batch_file_ids,
        reenqueued_batch_file_ids=result.reenqueued_batch_file_ids,
        reenqueued_job_ids=result.reenqueued_job_ids,
        skipped_healthy_uploads=result.skipped_healthy_uploads,
        skipped_healthy_batch_files=result.skipped_healthy_batch_files,
        alerts_dispatched=dispatched,
        alerts_failed=failed,
    )


__all__ = [
    "ReconciliationResult",
    "reconcile_in_session",
    "reconcile_stalled_jobs",
]
