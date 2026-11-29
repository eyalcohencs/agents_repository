"""Production IngestionService, config snapshotting, and durable batch orchestration (T-014)."""

from __future__ import annotations

import importlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from procrastinate import exceptions as procrastinate_exceptions
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth.dependencies import as_utc
from app.contracts.common import (
    BatchFileStatus,
    BatchImportSource,
    BatchImportStatus,
    ErrorCode,
    RejectionCode,
    UploadStatus,
)
from app.contracts.protocols import FileStorageAdapter, TrackSource
from app.contracts.schemas import BatchImportStatusResponse
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.models import BatchFile, BatchImport, Upload, User
from app.domain.geo.models import (
    ERROR_CODE_DEGENERATE_GEOMETRY,
    GeoParseError,
    IngestionResult,
    ParsedTrack,
    SnappingConfig,
)
from app.domain.geo.parser import parse_gpx
from app.ingestion.config import (
    IngestionSettings,
    get_ingestion_settings,
    load_snapping_config_from_db,
    snapping_config_from_snapshot,
    snapping_config_to_snapshot,
)
from app.ingestion.sql import (
    BATCH_IMPORT_START_ADVISORY_LOCK_KEY,
    execute_production_ingestion_in_session,
    prepare_track_geometry,
    run_with_pg_retry,
)
from app.integrations.mail.sender import EmailPayload, MailSender
from app.integrations.mail.templates import (
    BatchImportEmailContext,
    normalize_language,
    render_batch_import_email,
)
from app.integrations.storage.errors import StorageConfigurationError
from app.workers.app import enqueue_batch_email, enqueue_batch_file_ingestion
from app.workers.lease import StaleAttemptError, mark_upload_rejected

logger = logging.getLogger(__name__)

OnUploadRejectedHook = Callable[[Session, int, UUID], Any]

_TERMINAL_BATCH_STATUSES: frozenset[str] = frozenset(
    {
        BatchImportStatus.COMPLETED.value,
        BatchImportStatus.COMPLETED_WITH_ERRORS.value,
        BatchImportStatus.FAILED.value,
    }
)


class UploadBusinessRejectedError(GeoParseError):
    """Raised after an upload is fenced-transitioned to ``REJECTED`` for business invalidity."""

    def __init__(
        self,
        *,
        upload_id: UUID,
        rejection_code: RejectionCode,
        message: str,
    ) -> None:
        self.upload_id = upload_id
        self.rejection_code = rejection_code
        super().__init__(rejection_code.value, message)


@dataclass(frozen=True, slots=True)
class BatchImportFinalizationResult:
    """Outcome of checking and optionally finalizing a durable ``batch_imports`` run."""

    batch_id: UUID
    finalized: bool
    already_terminal: bool
    status: BatchImportStatus | None
    total_files: int
    imported_count: int
    skipped_count: int
    failed_count: int
    remaining_files: int
    email_enqueued: bool = False
    email_job_id: int | None = None


@dataclass(frozen=True, slots=True)
class BatchEmailDeliveryResult:
    """Outcome of executing the decoupled at-least-once batch summary/failure email job."""

    batch_id: UUID
    sent: bool
    skipped_already_sent: bool = False
    not_found: bool = False
    recipient_email: str | None = None
    language: str | None = None


def default_on_upload_rejected(session: Session, user_id: int, upload_id: UUID) -> Any:
    """Lazily invoke ``app.eligibility.service.apply_rejection_grace_in_session`` when available."""
    try:
        eligibility_module = importlib.import_module("app.eligibility.service")
    except ImportError:
        logger.debug(
            "app.eligibility.service not available; skipping rejection grace hook for upload %s",
            upload_id,
        )
        return None

    apply_grace = getattr(eligibility_module, "apply_rejection_grace_in_session", None)
    if callable(apply_grace):
        return apply_grace(session, user_id, rejected_upload_id=upload_id)
    return None


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return as_utc(now)


def ensure_upload_config_snapshot(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    *,
    core_settings: Settings | None = None,
) -> SnappingConfig:
    """Snapshot FR-022 snapping thresholds on attempt 1 and reuse them on retries (AC-77)."""
    row = session.execute(
        text(
            """
            SELECT ingestion_config_snapshot
            FROM uploads
            WHERE id = :upload_id
            """
        ),
        {"upload_id": upload_id},
    ).mappings().first()

    existing = row["ingestion_config_snapshot"] if row is not None else None
    if isinstance(existing, dict) and existing:
        return snapping_config_from_snapshot(existing, core_settings=core_settings)

    config = load_snapping_config_from_db(session, core_settings=core_settings)
    snapshot_json = json.dumps(snapping_config_to_snapshot(config), sort_keys=True)
    session.execute(
        text(
            """
            UPDATE uploads
            SET ingestion_config_snapshot = CAST(:snapshot AS jsonb)
            WHERE id = :upload_id
              AND active_attempt_id = :attempt_id
              AND ingestion_config_snapshot IS NULL
            """
        ),
        {
            "upload_id": upload_id,
            "attempt_id": attempt_id,
            "snapshot": snapshot_json,
        },
    )
    return config


def ensure_batch_file_config_snapshot(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    *,
    core_settings: Settings | None = None,
) -> SnappingConfig:
    """Snapshot FR-022 snapping thresholds for a batch file on attempt 1 and reuse on retries."""
    row = session.execute(
        text(
            """
            SELECT ingestion_config_snapshot
            FROM batch_files
            WHERE id = :batch_file_id
            """
        ),
        {"batch_file_id": batch_file_id},
    ).mappings().first()

    existing = row["ingestion_config_snapshot"] if row is not None else None
    if isinstance(existing, dict) and existing:
        return snapping_config_from_snapshot(existing, core_settings=core_settings)

    config = load_snapping_config_from_db(session, core_settings=core_settings)
    snapshot_json = json.dumps(snapping_config_to_snapshot(config), sort_keys=True)
    session.execute(
        text(
            """
            UPDATE batch_files
            SET ingestion_config_snapshot = CAST(:snapshot AS jsonb)
            WHERE id = :batch_file_id
              AND active_attempt_id = :attempt_id
              AND ingestion_config_snapshot IS NULL
            """
        ),
        {
            "batch_file_id": batch_file_id,
            "attempt_id": attempt_id,
            "snapshot": snapshot_json,
        },
    )
    return config


def _try_enqueue_batch_email_in_savepoint(session: Session, batch_id: UUID) -> int | None:
    try:
        with session.begin_nested():
            return enqueue_batch_email(session, batch_id)
    except procrastinate_exceptions.AlreadyEnqueued:
        return None


def _batch_to_response(batch: BatchImport) -> BatchImportStatusResponse:
    return BatchImportStatusResponse(
        batch_id=batch.id,
        source=cast(BatchImportSource, batch.source),
        status=BatchImportStatus(batch.status),
        total_files=int(batch.total_files),
        imported_count=int(batch.imported_count),
        skipped_count=int(batch.skipped_count),
        failed_count=int(batch.failed_count),
        started_at=as_utc(batch.started_at),
        finished_at=as_utc(batch.finished_at) if batch.finished_at is not None else None,
    )


def start_batch_import(
    session: Session,
    *,
    initiated_by: int,
    source: BatchImportSource,
    track_source_or_factory: TrackSource | Callable[[], TrackSource],
    now: datetime | None = None,
) -> BatchImportStatusResponse:
    """Create a durable ``batch_imports`` run, scan files, and enqueue ``batch_files`` atomically.

    Implements AC-43 (distinct advisory lock + 409 conflict on active batch), AC-44, AC-45
    (early source-scan failure sets ``FAILED`` and still enqueues the failure email), and AC-89.
    """
    effective_now = _normalize_now(now)

    # Acquire distinct batch-start advisory lock (never GRAPH_WRITER_ADVISORY_LOCK_KEY).
    session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": BATCH_IMPORT_START_ADVISORY_LOCK_KEY},
    )

    active_batch = session.execute(
        text(
            """
            SELECT id, status
            FROM batch_imports
            WHERE status IN ('QUEUED', 'RUNNING')
            LIMIT 1
            """
        )
    ).first()
    if active_batch is not None:
        raise AppError(
            status_code=409,
            code=ErrorCode.BATCH_IMPORT_ALREADY_RUNNING.value,
            message="A batch track import is already queued or running.",
        )

    batch_id = uuid4()
    batch = BatchImport(
        id=batch_id,
        initiated_by=initiated_by,
        source=source,
        status=BatchImportStatus.QUEUED.value,
        total_files=0,
        imported_count=0,
        skipped_count=0,
        failed_count=0,
        started_at=effective_now,
        finished_at=None,
    )
    session.add(batch)
    session.flush()

    try:
        resolved_source = (
            track_source_or_factory()
            if callable(track_source_or_factory)
            else track_source_or_factory
        )
        entries = list(resolved_source.list_tracks())
    except Exception as exc:
        logger.warning(
            "Batch import %s source scan failed (source=%s, error=%s)",
            batch_id,
            source,
            type(exc).__name__,
        )
        batch.status = BatchImportStatus.FAILED.value
        batch.total_files = 0
        batch.finished_at = effective_now
        session.flush()
        _try_enqueue_batch_email_in_savepoint(session, batch_id)
        return _batch_to_response(batch)

    # Deduplicate source_ref preserving scan order so uq_batch_files_batch_source_ref never trips.
    seen_refs: set[str] = set()
    unique_entries = []
    for entry in entries:
        if entry.source_ref not in seen_refs:
            seen_refs.add(entry.source_ref)
            unique_entries.append(entry)

    if not unique_entries:
        batch.status = BatchImportStatus.COMPLETED.value
        batch.total_files = 0
        batch.finished_at = effective_now
        session.flush()
        _try_enqueue_batch_email_in_savepoint(session, batch_id)
        return _batch_to_response(batch)

    batch.total_files = len(unique_entries)
    batch_file_rows: list[BatchFile] = [
        BatchFile(
            batch_id=batch_id,
            source_ref=entry.source_ref,
            status=BatchFileStatus.PENDING.value,
        )
        for entry in unique_entries
    ]
    session.add_all(batch_file_rows)
    session.flush()

    for bf in batch_file_rows:
        enqueue_batch_file_ingestion(session, int(bf.id))

    return _batch_to_response(batch)


def mark_batch_import_running(session: Session, batch_id: UUID) -> None:
    """Transition a ``QUEUED`` batch import to ``RUNNING`` once file processing starts."""
    session.execute(
        text(
            """
            UPDATE batch_imports
            SET status = 'RUNNING'
            WHERE id = :batch_id
              AND status = 'QUEUED'
            """
        ),
        {"batch_id": batch_id},
    )


def try_finalize_batch_import(
    session: Session,
    batch_id: UUID,
    *,
    now: datetime | None = None,
) -> BatchImportFinalizationResult:
    """Recompute batch file counts, finalize terminal status once, and enqueue email once.

    Locks the ``batch_imports`` row ``FOR UPDATE`` so concurrent worker completions never
    race or enqueue duplicate completion emails. Safe to call on every terminal ``batch_files``
    transition and after stalled-job reconciliation.
    """
    effective_now = _normalize_now(now)

    batch_row = session.execute(
        text(
            """
            SELECT id, status, total_files, imported_count, skipped_count,
                   failed_count, email_sent_at, finished_at
            FROM batch_imports
            WHERE id = :batch_id
            FOR UPDATE
            """
        ),
        {"batch_id": batch_id},
    ).mappings().first()

    if batch_row is None:
        return BatchImportFinalizationResult(
            batch_id=batch_id,
            finalized=False,
            already_terminal=False,
            status=None,
            total_files=0,
            imported_count=0,
            skipped_count=0,
            failed_count=0,
            remaining_files=0,
        )

    current_status = str(batch_row["status"])
    if current_status in _TERMINAL_BATCH_STATUSES:
        return BatchImportFinalizationResult(
            batch_id=batch_id,
            finalized=False,
            already_terminal=True,
            status=BatchImportStatus(current_status),
            total_files=int(batch_row["total_files"]),
            imported_count=int(batch_row["imported_count"]),
            skipped_count=int(batch_row["skipped_count"]),
            failed_count=int(batch_row["failed_count"]),
            remaining_files=0,
        )

    counts = session.execute(
        text(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'COMPLETED') AS completed_cnt,
                COUNT(*) FILTER (WHERE status = 'SKIPPED') AS skipped_cnt,
                COUNT(*) FILTER (WHERE status = 'FAILED') AS failed_cnt,
                COUNT(*) FILTER (WHERE status IN ('PENDING', 'PROCESSING', 'RETRY'))
                    AS remaining_cnt
            FROM batch_files
            WHERE batch_id = :batch_id
            """
        ),
        {"batch_id": batch_id},
    ).mappings().one()

    total_cnt = int(counts["total"])
    completed_cnt = int(counts["completed_cnt"])
    skipped_cnt = int(counts["skipped_cnt"])
    failed_cnt = int(counts["failed_cnt"])
    remaining_cnt = int(counts["remaining_cnt"])

    if remaining_cnt > 0:
        next_status = (
            BatchImportStatus.RUNNING.value
            if current_status == BatchImportStatus.QUEUED.value
            and (completed_cnt + skipped_cnt + failed_cnt) > 0
            else current_status
        )
        session.execute(
            text(
                """
                UPDATE batch_imports
                SET status = :status,
                    total_files = GREATEST(total_files, :total),
                    imported_count = :imported_count,
                    skipped_count = :skipped_count,
                    failed_count = :failed_count
                WHERE id = :batch_id
                """
            ),
            {
                "batch_id": batch_id,
                "status": next_status,
                "total": total_cnt,
                "imported_count": completed_cnt,
                "skipped_count": skipped_cnt,
                "failed_count": failed_cnt,
            },
        )
        return BatchImportFinalizationResult(
            batch_id=batch_id,
            finalized=False,
            already_terminal=False,
            status=BatchImportStatus(next_status),
            total_files=max(int(batch_row["total_files"]), total_cnt),
            imported_count=completed_cnt,
            skipped_count=skipped_cnt,
            failed_count=failed_cnt,
            remaining_files=remaining_cnt,
        )

    if failed_cnt == 0:
        final_status = BatchImportStatus.COMPLETED
    elif completed_cnt > 0 or skipped_cnt > 0:
        final_status = BatchImportStatus.COMPLETED_WITH_ERRORS
    else:
        final_status = BatchImportStatus.FAILED

    session.execute(
        text(
            """
            UPDATE batch_imports
            SET status = :status,
                total_files = :total,
                imported_count = :imported_count,
                skipped_count = :skipped_count,
                failed_count = :failed_count,
                finished_at = COALESCE(finished_at, :finished_at)
            WHERE id = :batch_id
            """
        ),
        {
            "batch_id": batch_id,
            "status": final_status.value,
            "total": total_cnt,
            "imported_count": completed_cnt,
            "skipped_count": skipped_cnt,
            "failed_count": failed_cnt,
            "finished_at": effective_now,
        },
    )

    email_job_id: int | None = None
    if batch_row["email_sent_at"] is None:
        email_job_id = _try_enqueue_batch_email_in_savepoint(session, batch_id)

    return BatchImportFinalizationResult(
        batch_id=batch_id,
        finalized=True,
        already_terminal=False,
        status=final_status,
        total_files=total_cnt,
        imported_count=completed_cnt,
        skipped_count=skipped_cnt,
        failed_count=failed_cnt,
        remaining_files=0,
        email_enqueued=email_job_id is not None,
        email_job_id=email_job_id,
    )


def finalize_ready_batch_imports(
    session: Session,
    *,
    now: datetime | None = None,
) -> tuple[BatchImportFinalizationResult, ...]:
    """Finalize any ``QUEUED``/``RUNNING`` batch imports whose ``batch_files`` are all terminal."""
    candidate_rows = session.execute(
        text(
            """
            SELECT bi.id
            FROM batch_imports AS bi
            WHERE bi.status IN ('QUEUED', 'RUNNING')
              AND NOT EXISTS (
                  SELECT 1
                  FROM batch_files AS bf
                  WHERE bf.batch_id = bi.id
                    AND bf.status IN ('PENDING', 'PROCESSING', 'RETRY')
              )
            ORDER BY bi.started_at ASC
            """
        )
    ).all()

    results: list[BatchImportFinalizationResult] = []
    for row in candidate_rows:
        results.append(try_finalize_batch_import(session, UUID(str(row[0])), now=now))
    return tuple(results)


def deliver_batch_import_email(
    session_factory: Callable[[], Session],
    batch_id: UUID,
    *,
    mail_sender: MailSender,
    now: datetime | None = None,
) -> BatchEmailDeliveryResult:
    """Deliver a localized batch import notification email with best-effort duplicate suppression.

    DB read and post-send ``email_sent_at`` stamp run in separate short transactions so no
    DB connection is held across SMTP network I/O. Propagates ``MailDeliveryError`` on failure
    without setting ``email_sent_at`` so callers can retry at-least-once.
    """
    effective_now = _normalize_now(now)

    with session_factory() as session, session.begin():
        row = session.execute(
            select(BatchImport, User)
            .join(User, BatchImport.initiated_by == User.id)
            .where(BatchImport.id == batch_id)
        ).first()
        if row is None:
            return BatchEmailDeliveryResult(batch_id=batch_id, sent=False, not_found=True)

        batch: BatchImport = row[0]
        admin_user: User = row[1]

        if batch.email_sent_at is not None:
            return BatchEmailDeliveryResult(
                batch_id=batch_id,
                sent=False,
                skipped_already_sent=True,
                recipient_email=admin_user.email,
                language=normalize_language(admin_user.preferred_language),
            )

        started_at = as_utc(batch.started_at)
        finished_at = as_utc(batch.finished_at) if batch.finished_at is not None else effective_now
        duration_s = max(0.0, (finished_at - started_at).total_seconds())
        recipient_name = f"{admin_user.first_name} {admin_user.last_name}".strip() or None
        recipient_email = admin_user.email
        recipient_lang = normalize_language(admin_user.preferred_language)

        context = BatchImportEmailContext(
            batch_id=batch.id,
            source=cast(BatchImportSource, batch.source),
            status=BatchImportStatus(batch.status),
            total_files=int(batch.total_files),
            imported_count=int(batch.imported_count),
            skipped_count=int(batch.skipped_count),
            failed_count=int(batch.failed_count),
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_s,
            recipient_name=recipient_name,
        )

    rendered = render_batch_import_email(context, language=recipient_lang)
    payload = EmailPayload(
        to_email=recipient_email,
        subject=rendered.subject,
        text_body=rendered.text_body,
        html_body=rendered.html_body,
        language=rendered.language,
    )

    # Deliver outside any open DB transaction.
    mail_sender.send(payload)

    sent_at = _normalize_now(now)
    with session_factory() as session, session.begin():
        session.execute(
            text(
                """
                UPDATE batch_imports
                SET email_sent_at = COALESCE(email_sent_at, :sent_at)
                WHERE id = :batch_id
                """
            ),
            {"batch_id": batch_id, "sent_at": sent_at},
        )

    return BatchEmailDeliveryResult(
        batch_id=batch_id,
        sent=True,
        recipient_email=recipient_email,
        language=rendered.language,
    )


class IngestionPipelineService:
    """Production async ingestion service implementing ``ingest_upload`` & ``ingest_batch_file``.

    Reads raw GPX bytes from ``FileStorageAdapter`` (capturing finite ``ele`` on new nodes),
    executes production PostGIS snapping/provenance SQL with strict lock order and bounded
    ``40P01``/``40001`` retries, and handles deterministic ``DEGENERATE_GEOMETRY`` business
    rejection via fenced ``mark_upload_rejected`` + injectable rejection-grace hook.
    """

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session],
        storage: FileStorageAdapter | None = None,
        core_settings: Settings | None = None,
        ingestion_settings: IngestionSettings | None = None,
        on_upload_rejected: OnUploadRejectedHook | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._core_settings = core_settings or get_settings()
        self._ingestion_settings = ingestion_settings or get_ingestion_settings()
        self._on_upload_rejected: OnUploadRejectedHook = (
            on_upload_rejected if on_upload_rejected is not None else default_on_upload_rejected
        )

    def _reject_upload_degenerate(
        self,
        *,
        upload_id: UUID,
        user_id: int,
        attempt_id: UUID,
        reason_message: str,
    ) -> None:
        def _run_reject(session: Session) -> None:
            mark_upload_rejected(
                session,
                upload_id,
                attempt_id,
                rejection_code=RejectionCode.DEGENERATE_GEOMETRY,
                error_category=RejectionCode.DEGENERATE_GEOMETRY.value,
                safe_error_message=reason_message,
                pre_commit_work=lambda s: self._on_upload_rejected(s, user_id, upload_id),
            )

        run_with_pg_retry(
            self._session_factory,
            _run_reject,
            max_attempts=self._ingestion_settings.ingestion_db_retry_max_attempts,
            base_backoff_s=self._ingestion_settings.ingestion_db_retry_backoff_ms / 1000.0,
        )

    def ingest_upload(
        self,
        upload_id: UUID,
        attempt_id: UUID,
        *,
        config_snapshot: SnappingConfig,
    ) -> IngestionResult:
        """Execute fenced asynchronous ingestion for a confirmed user upload (AC-57/61/64/77/99)."""
        with self._session_factory() as session, session.begin():
            upload = session.get(Upload, upload_id)
            if (
                upload is None
                or upload.status != UploadStatus.PROCESSING.value
                or upload.active_attempt_id != attempt_id
            ):
                raise StaleAttemptError(
                    entity_type="upload",
                    entity_id=upload_id,
                    attempt_id=attempt_id,
                    target_status=UploadStatus.ACTIVE.value,
                )
            user_id = int(upload.user_id)
            original_ref = str(upload.original_ref)
            difficulty = (
                int(upload.overall_difficulty)
                if upload.overall_difficulty is not None
                else int(config_snapshot.default_difficulty)
            )

        snapshot_payload = snapping_config_to_snapshot(config_snapshot)

        if self._storage is None:
            raise StorageConfigurationError(
                "FileStorageAdapter must be configured for upload ingestion."
            )

        # Read raw GPX bytes outside the graph-writer lock so finite `ele` is captured cleanly.
        raw_bytes = self._storage.read_bytes(original_ref)

        try:
            parsed_track = parse_gpx(
                raw_bytes,
                max_upload_mb=config_snapshot.max_upload_mb,
                max_upload_points=config_snapshot.max_upload_points,
            )
            prepared = prepare_track_geometry(parsed_track, config_snapshot)
        except GeoParseError as exc:
            if exc.code == ERROR_CODE_DEGENERATE_GEOMETRY:
                self._reject_upload_degenerate(
                    upload_id=upload_id,
                    user_id=user_id,
                    attempt_id=attempt_id,
                    reason_message=exc.message,
                )
                raise UploadBusinessRejectedError(
                    upload_id=upload_id,
                    rejection_code=RejectionCode.DEGENERATE_GEOMETRY,
                    message=exc.message,
                ) from exc
            raise

        try:
            outcome = run_with_pg_retry(
                self._session_factory,
                lambda session: execute_production_ingestion_in_session(
                    session,
                    source_type="upload",
                    entity_id=upload_id,
                    attempt_id=attempt_id,
                    prepared=prepared,
                    config=config_snapshot,
                    difficulty=difficulty,
                    config_snapshot_payload=snapshot_payload,
                ),
                max_attempts=self._ingestion_settings.ingestion_db_retry_max_attempts,
                base_backoff_s=self._ingestion_settings.ingestion_db_retry_backoff_ms / 1000.0,
            )
        except GeoParseError as exc:
            if exc.code == ERROR_CODE_DEGENERATE_GEOMETRY:
                self._reject_upload_degenerate(
                    upload_id=upload_id,
                    user_id=user_id,
                    attempt_id=attempt_id,
                    reason_message=exc.message,
                )
                raise UploadBusinessRejectedError(
                    upload_id=upload_id,
                    rejection_code=RejectionCode.DEGENERATE_GEOMETRY,
                    message=exc.message,
                ) from exc
            raise

        return outcome.ingestion_result

    def ingest_batch_file(
        self,
        batch_file_id: int,
        attempt_id: UUID,
        parsed_track: ParsedTrack,
        *,
        config_snapshot: SnappingConfig,
    ) -> IngestionResult:
        """Execute fenced asynchronous ingestion for a single admin batch-import file."""
        prepared = prepare_track_geometry(parsed_track, config_snapshot)
        snapshot_payload = snapping_config_to_snapshot(config_snapshot)

        outcome = run_with_pg_retry(
            self._session_factory,
            lambda session: execute_production_ingestion_in_session(
                session,
                source_type="batch_file",
                entity_id=batch_file_id,
                attempt_id=attempt_id,
                prepared=prepared,
                config=config_snapshot,
                difficulty=1,
                config_snapshot_payload=snapshot_payload,
                file_sha256=parsed_track.file_sha256,
            ),
            max_attempts=self._ingestion_settings.ingestion_db_retry_max_attempts,
            base_backoff_s=self._ingestion_settings.ingestion_db_retry_backoff_ms / 1000.0,
        )
        return outcome.ingestion_result


DefaultIngestionService = IngestionPipelineService

__all__ = [
    "BatchEmailDeliveryResult",
    "BatchImportFinalizationResult",
    "DefaultIngestionService",
    "IngestionPipelineService",
    "OnUploadRejectedHook",
    "UploadBusinessRejectedError",
    "default_on_upload_rejected",
    "deliver_batch_import_email",
    "ensure_batch_file_config_snapshot",
    "ensure_upload_config_snapshot",
    "finalize_ready_batch_imports",
    "mark_batch_import_running",
    "start_batch_import",
    "try_finalize_batch_import",
]
