"""Procrastinate worker task handlers for uploads, batch files, and batch emails (T-014).

Wires ``WorkerTaskHandlers`` for ``create_worker_app`` / ``run_worker`` obeying:
- Claiming via ``claim_upload_attempt`` / ``claim_batch_file_attempt``
- Heartbeat renewal via ``LeaseHeartbeatThread`` (AC-79)
- Universal stale-worker fencing via ``StaleAttemptError`` (AC-80)
- Retry config snapshot immutability via ``ensure_*_config_snapshot`` (AC-77)
- Exponential retry scheduling via ``compute_retry_backoff_seconds`` suppressing
  ``AlreadyEnqueued`` inside a savepoint (AC-63)
- Post-commit operational alerts via ``dispatch_technical_failure_alert`` (AC-63)
- Terminal batch finalization via ``try_finalize_batch_import`` and decoupled
  at-least-once localized batch email delivery (AC-44, AC-45, AC-89, AC-111)
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID

from procrastinate import exceptions as procrastinate_exceptions
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.contracts.common import BatchFileStatus, BatchImportSource, UploadStatus
from app.contracts.protocols import FileStorageAdapter, TrackSource
from app.core.config import Settings, get_settings
from app.domain.geo.models import (
    ERROR_CODE_UNSUPPORTED_FORMAT,
    GeoParseError,
    IngestionResult,
)
from app.domain.geo.parser import (
    SUPPORTED_EXTENSIONS,
    compute_file_sha256,
    parse_track_file,
)
from app.ingestion.config import IngestionSettings, get_ingestion_settings
from app.ingestion.service import (
    BatchEmailDeliveryResult,
    BatchImportFinalizationResult,
    IngestionPipelineService,
    OnUploadRejectedHook,
    UploadBusinessRejectedError,
    deliver_batch_import_email,
    ensure_batch_file_config_snapshot,
    ensure_upload_config_snapshot,
    finalize_ready_batch_imports,
    mark_batch_import_running,
    try_finalize_batch_import,
)
from app.ingestion.sources import (
    TrackSourceError,
    TrackSourceUnsupportedEntryError,
    create_track_source,
)
from app.integrations.mail.sender import MailDeliveryError, MailSender, create_mail_sender
from app.integrations.storage.errors import StorageError
from app.integrations.storage.factory import create_storage_adapter
from app.workers.app import (
    WorkerSettings,
    WorkerTaskHandlers,
    batch_email_queueing_lock,
    enqueue_batch_email,
    enqueue_batch_file_ingestion,
    enqueue_upload_ingestion,
    get_worker_settings,
)
from app.workers.lease import (
    LeaseHeartbeatThread,
    OperationalAlertHook,
    StaleAttemptError,
    TechnicalFailureAlert,
    claim_batch_file_attempt,
    claim_upload_attempt,
    compute_retry_backoff_seconds,
    dispatch_technical_failure_alert,
    mark_batch_file_failed,
    mark_batch_file_skipped,
    record_batch_file_technical_failure,
    record_upload_technical_failure,
)
from app.workers.reconciler import ReconciliationResult, reconcile_stalled_jobs

logger = logging.getLogger(__name__)

TrackSourceResolver = Callable[[BatchImportSource], TrackSource]


@dataclass(frozen=True, slots=True)
class UploadJobOutcome:
    """Structured result returned by ``handle_ingest_upload``."""

    upload_id: UUID
    claimed: bool
    status: str | None
    attempt_id: UUID | None = None
    attempt_count: int = 0
    stale: bool = False
    retry_scheduled: bool = False
    error_category: str | None = None
    ingestion_result: IngestionResult | None = None


@dataclass(frozen=True, slots=True)
class BatchFileJobOutcome:
    """Structured result returned by ``handle_ingest_batch_file``."""

    batch_file_id: int
    claimed: bool
    status: str | None
    batch_id: UUID | None = None
    attempt_id: UUID | None = None
    attempt_count: int = 0
    stale: bool = False
    retry_scheduled: bool = False
    error_category: str | None = None
    ingestion_result: IngestionResult | None = None
    finalization: BatchImportFinalizationResult | None = None


@dataclass(frozen=True, slots=True)
class BatchEmailJobOutcome:
    """Structured result returned by ``handle_send_batch_email``."""

    batch_id: UUID
    sent: bool
    skipped_already_sent: bool = False
    not_found: bool = False
    retry_scheduled: bool = False
    exhausted: bool = False
    attempt_count: int = 0
    error_category: str | None = None
    delivery: BatchEmailDeliveryResult | None = None


def _classify_technical_error(exc: Exception) -> str:
    if isinstance(exc, StorageError):
        return "STORAGE_ERROR"
    if isinstance(exc, TrackSourceError):
        return "TRACK_SOURCE_ERROR"
    if isinstance(exc, MailDeliveryError):
        return "MAIL_DELIVERY_ERROR"
    return "TRANSIENT_ERROR"


def _schedule_upload_retry_in_savepoint(
    session: Session,
    upload_id: UUID,
    *,
    schedule_at: datetime,
) -> int | None:
    try:
        with session.begin_nested():
            return enqueue_upload_ingestion(session, upload_id, schedule_at=schedule_at)
    except procrastinate_exceptions.AlreadyEnqueued:
        return None


def _schedule_batch_file_retry_in_savepoint(
    session: Session,
    batch_file_id: int,
    *,
    schedule_at: datetime,
) -> int | None:
    try:
        with session.begin_nested():
            return enqueue_batch_file_ingestion(session, batch_file_id, schedule_at=schedule_at)
    except procrastinate_exceptions.AlreadyEnqueued:
        return None


def _schedule_batch_email_retry_in_savepoint(
    session: Session,
    batch_id: UUID,
    *,
    schedule_at: datetime,
) -> int | None:
    try:
        with session.begin_nested():
            return enqueue_batch_email(session, batch_id, schedule_at=schedule_at)
    except procrastinate_exceptions.AlreadyEnqueued:
        return None


def _set_batch_file_sha256_fenced(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    file_sha256: str | None,
) -> None:
    if not file_sha256:
        return
    session.execute(
        text(
            """
            UPDATE batch_files
            SET file_sha256 = COALESCE(file_sha256, :file_sha256)
            WHERE id = :batch_file_id
              AND status = 'PROCESSING'
              AND active_attempt_id = :attempt_id
            """
        ),
        {
            "batch_file_id": batch_file_id,
            "attempt_id": attempt_id,
            "file_sha256": file_sha256,
        },
    )


def handle_ingest_upload(
    session_factory: Callable[[], Session],
    upload_id: UUID,
    *,
    storage: FileStorageAdapter | None = None,
    ingestion_service: IngestionPipelineService | None = None,
    on_upload_rejected: OnUploadRejectedHook | None = None,
    alert_hook: OperationalAlertHook | None = None,
    core_settings: Settings | None = None,
    worker_settings: WorkerSettings | None = None,
    ingestion_settings: IngestionSettings | None = None,
    lease_duration_s: float | None = None,
    heartbeat_interval_s: float | None = None,
    max_attempts: int | None = None,
) -> UploadJobOutcome:
    """Execute one Procrastinate upload ingestion job with lease heartbeat and fencing."""
    effective_core = core_settings or get_settings()
    effective_worker = worker_settings or get_worker_settings()
    effective_ingestion = ingestion_settings or get_ingestion_settings()
    effective_max_attempts = (
        effective_core.worker_max_attempts if max_attempts is None else max_attempts
    )

    with session_factory() as session, session.begin():
        claim = claim_upload_attempt(session, upload_id, lease_duration_s=lease_duration_s)
        if not claim.claimed or claim.attempt_id is None:
            return UploadJobOutcome(
                upload_id=upload_id,
                claimed=False,
                status=claim.status,
                attempt_count=claim.attempt_count,
            )
        attempt_id = claim.attempt_id
        attempt_count = claim.attempt_count
        config_snapshot = ensure_upload_config_snapshot(
            session,
            upload_id,
            attempt_id,
            core_settings=effective_core,
        )

    technical_exc: Exception | None = None
    with LeaseHeartbeatThread(
        session_factory,
        entity_type="upload",
        entity_id=upload_id,
        attempt_id=attempt_id,
        lease_duration_s=lease_duration_s,
        heartbeat_interval_s=heartbeat_interval_s,
    ):
        try:
            service = ingestion_service
            if service is None:
                effective_storage = (
                    storage
                    if storage is not None
                    else create_storage_adapter(core_settings=effective_core)
                )
                service = IngestionPipelineService(
                    session_factory=session_factory,
                    storage=effective_storage,
                    core_settings=effective_core,
                    ingestion_settings=effective_ingestion,
                    on_upload_rejected=on_upload_rejected,
                )
            result = service.ingest_upload(
                upload_id,
                attempt_id,
                config_snapshot=config_snapshot,
            )
            return UploadJobOutcome(
                upload_id=upload_id,
                claimed=True,
                status=UploadStatus.ACTIVE.value,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                ingestion_result=result,
            )
        except UploadBusinessRejectedError as exc:
            return UploadJobOutcome(
                upload_id=upload_id,
                claimed=True,
                status=UploadStatus.REJECTED.value,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                error_category=exc.rejection_code.value,
            )
        except StaleAttemptError:
            logger.info("Upload %s attempt %s fenced out as stale", upload_id, attempt_id)
            return UploadJobOutcome(
                upload_id=upload_id,
                claimed=True,
                status="STALE",
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                stale=True,
            )
        except Exception as exc:
            technical_exc = exc

    assert technical_exc is not None
    error_category = _classify_technical_error(technical_exc)
    logger.warning(
        "Upload %s attempt %d failed with technical error (%s): %s",
        upload_id,
        attempt_count,
        error_category,
        type(technical_exc).__name__,
    )

    pending_alert: TechnicalFailureAlert | None = None
    retry_scheduled = False
    target_status: str

    try:
        with session_factory() as session, session.begin():
            transition = record_upload_technical_failure(
                session,
                upload_id,
                attempt_id,
                attempt_count=attempt_count,
                max_attempts=effective_max_attempts,
                error_category=error_category,
            )
            target_status = transition.target_status
            pending_alert = transition.alert
            if target_status == UploadStatus.RETRY.value:
                delay_s = compute_retry_backoff_seconds(
                    transition.attempt_count,
                    base_seconds=effective_worker.worker_retry_backoff_base_s,
                )
                schedule_at = datetime.now(UTC) + timedelta(seconds=delay_s)
                job_id = _schedule_upload_retry_in_savepoint(
                    session,
                    upload_id,
                    schedule_at=schedule_at,
                )
                retry_scheduled = job_id is not None
    except StaleAttemptError:
        logger.info(
            "Upload %s attempt %s fenced out during failure transition",
            upload_id,
            attempt_id,
        )
        return UploadJobOutcome(
            upload_id=upload_id,
            claimed=True,
            status="STALE",
            attempt_id=attempt_id,
            attempt_count=attempt_count,
            stale=True,
        )

    if pending_alert is not None:
        dispatch_technical_failure_alert(pending_alert, hook=alert_hook)

    return UploadJobOutcome(
        upload_id=upload_id,
        claimed=True,
        status=target_status,
        attempt_id=attempt_id,
        attempt_count=attempt_count,
        retry_scheduled=retry_scheduled,
        error_category=error_category,
    )


def handle_ingest_batch_file(
    session_factory: Callable[[], Session],
    batch_file_id: int,
    *,
    track_source_factory: TrackSourceResolver | None = None,
    storage: FileStorageAdapter | None = None,
    ingestion_service: IngestionPipelineService | None = None,
    alert_hook: OperationalAlertHook | None = None,
    core_settings: Settings | None = None,
    worker_settings: WorkerSettings | None = None,
    ingestion_settings: IngestionSettings | None = None,
    lease_duration_s: float | None = None,
    heartbeat_interval_s: float | None = None,
    max_attempts: int | None = None,
) -> BatchFileJobOutcome:
    """Execute one Procrastinate batch-file ingestion job with fencing and batch finalization."""
    effective_core = core_settings or get_settings()
    effective_worker = worker_settings or get_worker_settings()
    effective_ingestion = ingestion_settings or get_ingestion_settings()
    effective_max_attempts = (
        effective_core.worker_max_attempts if max_attempts is None else max_attempts
    )

    with session_factory() as session, session.begin():
        claim = claim_batch_file_attempt(
            session,
            batch_file_id,
            lease_duration_s=lease_duration_s,
        )
        if not claim.claimed or claim.attempt_id is None:
            row = session.execute(
                text("SELECT batch_id, status FROM batch_files WHERE id = :id"),
                {"id": batch_file_id},
            ).mappings().first()
            finalization: BatchImportFinalizationResult | None = None
            unclaimed_batch_id: UUID | None = None
            if row is not None:
                unclaimed_batch_id = UUID(str(row["batch_id"]))
                if str(row["status"]) in (
                    BatchFileStatus.COMPLETED.value,
                    BatchFileStatus.SKIPPED.value,
                    BatchFileStatus.FAILED.value,
                ):
                    finalization = try_finalize_batch_import(session, unclaimed_batch_id)
            return BatchFileJobOutcome(
                batch_file_id=batch_file_id,
                claimed=False,
                status=claim.status,
                batch_id=unclaimed_batch_id,
                attempt_count=claim.attempt_count,
                finalization=finalization,
            )

        attempt_id = claim.attempt_id
        attempt_count = claim.attempt_count
        meta = session.execute(
            text(
                """
                SELECT bf.batch_id, bf.source_ref, bi.source
                FROM batch_files AS bf
                JOIN batch_imports AS bi ON bi.id = bf.batch_id
                WHERE bf.id = :id
                """
            ),
            {"id": batch_file_id},
        ).mappings().one()
        batch_id = UUID(str(meta["batch_id"]))
        source_ref = str(meta["source_ref"])
        batch_source = cast(BatchImportSource, str(meta["source"]))

        mark_batch_import_running(session, batch_id)
        config_snapshot = ensure_batch_file_config_snapshot(
            session,
            batch_file_id,
            attempt_id,
            core_settings=effective_core,
        )

    resolver: TrackSourceResolver = (
        track_source_factory
        if track_source_factory is not None
        else (lambda src: create_track_source(src, ingestion_settings=effective_ingestion))
    )

    def _finalize_skip(reason: str, *, file_sha256: str | None = None) -> BatchFileJobOutcome:
        try:
            with session_factory() as session, session.begin():
                _set_batch_file_sha256_fenced(session, batch_file_id, attempt_id, file_sha256)
                mark_batch_file_skipped(
                    session,
                    batch_file_id,
                    attempt_id,
                    error_category=ERROR_CODE_UNSUPPORTED_FORMAT,
                    safe_reason=reason,
                )
                fin = try_finalize_batch_import(session, batch_id)
            return BatchFileJobOutcome(
                batch_file_id=batch_file_id,
                claimed=True,
                status=BatchFileStatus.SKIPPED.value,
                batch_id=batch_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                error_category=ERROR_CODE_UNSUPPORTED_FORMAT,
                finalization=fin,
            )
        except StaleAttemptError:
            return BatchFileJobOutcome(
                batch_file_id=batch_file_id,
                claimed=True,
                status="STALE",
                batch_id=batch_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                stale=True,
            )

    def _finalize_deterministic_failure(
        error_code: str,
        reason: str,
        *,
        file_sha256: str | None = None,
    ) -> BatchFileJobOutcome:
        try:
            with session_factory() as session, session.begin():
                _set_batch_file_sha256_fenced(session, batch_file_id, attempt_id, file_sha256)
                mark_batch_file_failed(
                    session,
                    batch_file_id,
                    attempt_id,
                    error_category=error_code,
                    safe_reason=reason,
                )
                fin = try_finalize_batch_import(session, batch_id)
            return BatchFileJobOutcome(
                batch_file_id=batch_file_id,
                claimed=True,
                status=BatchFileStatus.FAILED.value,
                batch_id=batch_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                error_category=error_code,
                finalization=fin,
            )
        except StaleAttemptError:
            return BatchFileJobOutcome(
                batch_file_id=batch_file_id,
                claimed=True,
                status="STALE",
                batch_id=batch_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                stale=True,
            )

    technical_exc: Exception | None = None
    with LeaseHeartbeatThread(
        session_factory,
        entity_type="batch_file",
        entity_id=batch_file_id,
        attempt_id=attempt_id,
        lease_duration_s=lease_duration_s,
        heartbeat_interval_s=heartbeat_interval_s,
    ):
        filename = source_ref.rsplit("/", 1)[-1]
        ext = Path(filename).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            return _finalize_skip(
                f"Unsupported batch track file format '{ext or 'none'}'. "
                "Supported formats: GPX, KML."
            )

        raw_sha256: str | None = None
        try:
            track_source = resolver(batch_source)
            raw_bytes = track_source.open_track_bytes(source_ref)
            raw_sha256 = compute_file_sha256(raw_bytes)
            parsed_track = parse_track_file(
                filename,
                raw_bytes,
                max_upload_mb=config_snapshot.max_upload_mb,
                max_upload_points=config_snapshot.max_upload_points,
                allowed_formats=frozenset({"gpx", "kml"}),
            )
            service = ingestion_service
            if service is None:
                service = IngestionPipelineService(
                    session_factory=session_factory,
                    storage=storage,
                    core_settings=effective_core,
                    ingestion_settings=effective_ingestion,
                )
            result = service.ingest_batch_file(
                batch_file_id,
                attempt_id,
                parsed_track,
                config_snapshot=config_snapshot,
            )
        except TrackSourceUnsupportedEntryError as exc:
            return _finalize_skip(str(exc), file_sha256=raw_sha256)
        except GeoParseError as exc:
            if exc.code == ERROR_CODE_UNSUPPORTED_FORMAT:
                return _finalize_skip(exc.message, file_sha256=raw_sha256)
            return _finalize_deterministic_failure(
                exc.code,
                exc.message,
                file_sha256=raw_sha256,
            )
        except StaleAttemptError:
            logger.info(
                "Batch file %d attempt %s fenced out as stale",
                batch_file_id,
                attempt_id,
            )
            return BatchFileJobOutcome(
                batch_file_id=batch_file_id,
                claimed=True,
                status="STALE",
                batch_id=batch_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                stale=True,
            )
        except Exception as exc:
            technical_exc = exc
        else:
            with session_factory() as session, session.begin():
                fin = try_finalize_batch_import(session, batch_id)
            return BatchFileJobOutcome(
                batch_file_id=batch_file_id,
                claimed=True,
                status=BatchFileStatus.COMPLETED.value,
                batch_id=batch_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
                ingestion_result=result,
                finalization=fin,
            )

    assert technical_exc is not None
    error_category = _classify_technical_error(technical_exc)
    logger.warning(
        "Batch file %d attempt %d failed with technical error (%s): %s",
        batch_file_id,
        attempt_count,
        error_category,
        type(technical_exc).__name__,
    )

    pending_alert: TechnicalFailureAlert | None = None
    retry_scheduled = False
    fin_after_fail: BatchImportFinalizationResult | None = None
    target_status: str

    try:
        with session_factory() as session, session.begin():
            transition = record_batch_file_technical_failure(
                session,
                batch_file_id,
                attempt_id,
                attempt_count=attempt_count,
                max_attempts=effective_max_attempts,
                error_category=error_category,
            )
            target_status = transition.target_status
            pending_alert = transition.alert
            if target_status == BatchFileStatus.RETRY.value:
                delay_s = compute_retry_backoff_seconds(
                    transition.attempt_count,
                    base_seconds=effective_worker.worker_retry_backoff_base_s,
                )
                schedule_at = datetime.now(UTC) + timedelta(seconds=delay_s)
                job_id = _schedule_batch_file_retry_in_savepoint(
                    session,
                    batch_file_id,
                    schedule_at=schedule_at,
                )
                retry_scheduled = job_id is not None
            else:
                fin_after_fail = try_finalize_batch_import(session, batch_id)
    except StaleAttemptError:
        logger.info(
            "Batch file %d attempt %s fenced out during failure transition",
            batch_file_id,
            attempt_id,
        )
        return BatchFileJobOutcome(
            batch_file_id=batch_file_id,
            claimed=True,
            status="STALE",
            batch_id=batch_id,
            attempt_id=attempt_id,
            attempt_count=attempt_count,
            stale=True,
        )

    if pending_alert is not None:
        dispatch_technical_failure_alert(pending_alert, hook=alert_hook)

    return BatchFileJobOutcome(
        batch_file_id=batch_file_id,
        claimed=True,
        status=target_status,
        batch_id=batch_id,
        attempt_id=attempt_id,
        attempt_count=attempt_count,
        retry_scheduled=retry_scheduled,
        error_category=error_category,
        finalization=fin_after_fail,
    )


def handle_send_batch_email(
    session_factory: Callable[[], Session],
    batch_id: UUID,
    *,
    mail_sender: MailSender | None = None,
    core_settings: Settings | None = None,
    worker_settings: WorkerSettings | None = None,
    max_attempts: int | None = None,
) -> BatchEmailJobOutcome:
    """Execute the decoupled at-least-once localized batch summary/failure email job."""
    effective_core = core_settings or get_settings()
    effective_worker = worker_settings or get_worker_settings()
    effective_max_attempts = (
        effective_core.worker_max_attempts if max_attempts is None else max_attempts
    )
    try:
        sender = mail_sender if mail_sender is not None else create_mail_sender()
        delivery = deliver_batch_import_email(
            session_factory,
            batch_id,
            mail_sender=sender,
        )
        return BatchEmailJobOutcome(
            batch_id=batch_id,
            sent=delivery.sent,
            skipped_already_sent=delivery.skipped_already_sent,
            not_found=delivery.not_found,
            delivery=delivery,
        )
    except Exception as exc:
        error_category = _classify_technical_error(exc)
        logger.warning(
            "Batch email delivery failed for batch %s (%s): %s",
            batch_id,
            error_category,
            type(exc).__name__,
        )

        lock_key = batch_email_queueing_lock(batch_id)
        retry_scheduled = False
        attempt_count = 1

        with session_factory() as session, session.begin():
            count_row = session.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM procrastinate_jobs
                    WHERE queueing_lock = :lock_key
                    """
                ),
                {"lock_key": lock_key},
            ).one()
            attempt_count = max(1, int(count_row[0]))
            if attempt_count < effective_max_attempts:
                delay_s = compute_retry_backoff_seconds(
                    attempt_count,
                    base_seconds=effective_worker.worker_retry_backoff_base_s,
                )
                schedule_at = datetime.now(UTC) + timedelta(seconds=delay_s)
                job_id = _schedule_batch_email_retry_in_savepoint(
                    session,
                    batch_id,
                    schedule_at=schedule_at,
                )
                retry_scheduled = job_id is not None

        exhausted = attempt_count >= effective_max_attempts
        return BatchEmailJobOutcome(
            batch_id=batch_id,
            sent=False,
            retry_scheduled=retry_scheduled,
            exhausted=exhausted,
            attempt_count=attempt_count,
            error_category=error_category,
        )


def handle_reconcile_stalled_jobs(
    session_factory: Callable[[], Session],
    *,
    alert_hook: OperationalAlertHook | None = None,
) -> ReconciliationResult:
    """Reclaim abandoned leases, re-enqueue orphans, and finalize any newly completed batches."""
    result = reconcile_stalled_jobs(session_factory, alert_hook=alert_hook)
    with session_factory() as session, session.begin():
        finalize_ready_batch_imports(session)
    return result


def build_ingestion_worker_handlers(
    *,
    storage: FileStorageAdapter | None = None,
    track_source_factory: TrackSourceResolver | None = None,
    mail_sender: MailSender | None = None,
    on_upload_rejected: OnUploadRejectedHook | None = None,
    alert_hook: OperationalAlertHook | None = None,
    core_settings: Settings | None = None,
    worker_settings: WorkerSettings | None = None,
    ingestion_settings: IngestionSettings | None = None,
    lease_duration_s: float | None = None,
    heartbeat_interval_s: float | None = None,
    max_attempts: int | None = None,
) -> WorkerTaskHandlers:
    """Build ``WorkerTaskHandlers`` wiring T-014 ingestion, batch, email, and reconcile tasks."""

    def _on_ingest_upload(
        session_factory: Callable[[], Session],
        upload_id: UUID,
    ) -> UploadJobOutcome:
        return handle_ingest_upload(
            session_factory,
            upload_id,
            storage=storage,
            on_upload_rejected=on_upload_rejected,
            alert_hook=alert_hook,
            core_settings=core_settings,
            worker_settings=worker_settings,
            ingestion_settings=ingestion_settings,
            lease_duration_s=lease_duration_s,
            heartbeat_interval_s=heartbeat_interval_s,
            max_attempts=max_attempts,
        )

    def _on_ingest_batch_file(
        session_factory: Callable[[], Session],
        batch_file_id: int,
    ) -> BatchFileJobOutcome:
        return handle_ingest_batch_file(
            session_factory,
            batch_file_id,
            track_source_factory=track_source_factory,
            storage=storage,
            alert_hook=alert_hook,
            core_settings=core_settings,
            worker_settings=worker_settings,
            ingestion_settings=ingestion_settings,
            lease_duration_s=lease_duration_s,
            heartbeat_interval_s=heartbeat_interval_s,
            max_attempts=max_attempts,
        )

    def _on_send_batch_email(
        session_factory: Callable[[], Session],
        batch_id: UUID,
    ) -> BatchEmailJobOutcome:
        return handle_send_batch_email(
            session_factory,
            batch_id,
            mail_sender=mail_sender,
            core_settings=core_settings,
            worker_settings=worker_settings,
            max_attempts=max_attempts,
        )

    def _on_reconcile(session_factory: Callable[[], Session]) -> ReconciliationResult:
        return handle_reconcile_stalled_jobs(session_factory, alert_hook=alert_hook)

    return WorkerTaskHandlers(
        on_ingest_upload=_on_ingest_upload,
        on_ingest_batch_file=_on_ingest_batch_file,
        on_send_batch_email=_on_send_batch_email,
        on_reconcile=_on_reconcile,
    )


__all__ = [
    "BatchEmailJobOutcome",
    "BatchFileJobOutcome",
    "TrackSourceResolver",
    "UploadJobOutcome",
    "build_ingestion_worker_handlers",
    "handle_ingest_batch_file",
    "handle_ingest_upload",
    "handle_reconcile_stalled_jobs",
    "handle_send_batch_email",
]
