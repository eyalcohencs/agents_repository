"""User track upload validation, atomic confirmation, draft deletion, and My Tracks (T-015).

Implements ARCHITECTURE.md §4.9 & §4.19 and SPEC AC-53..AC-61, AC-73, AC-83, AC-88, AC-91..AC-92,
AC-94, AC-99, AC-100..AC-103:
- ``validate_upload``: GPX-only parsing, active draft pre-check, durable storage write BEFORE any
  DB insert (``AC-91``), row-locked ``enforce_active_draft_limit`` (``AC-88``), and ``DRAFT`` +
  ``UploadSegment`` persistence.
- ``confirm_upload``: single atomic transaction locking ``User`` then ``Upload`` (``FOR UPDATE``),
  payload-bound ``Idempotency-Key`` replay/mismatch (``AC-60``, ``AC-83``), same-user canonical
  ``normalized_fingerprint`` duplicate enforcement across ``CREDIT_BEARING_UPLOAD_STATUSES``
  (``AC-94``), ``DRAFT -> PENDING`` transition, same-tx ``enqueue_upload_ingestion`` (``AC-58/59``),
  and immediate provisional entitlement update.
- ``delete_draft``: row-locked ``DRAFT`` ownership verification, DB delete first, post-commit
  storage unlink only if unreferenced (``AC-55``, ``AC-92``).
- ``list_my_uploads``: caller-scoped non-``DRAFT`` uploads with derived ``credit_state``, sanitized
  messages (zero stack traces), latest ``IngestionRun`` summary, entitlement, and ``ACTIVE``-only
  community contribution level (``AC-73``, ``AC-100``).
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from geoalchemy2.elements import WKTElement
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import as_utc
from app.contracts.common import (
    CREDIT_BEARING_UPLOAD_STATUSES,
    CoordinateSchema,
    CreditState,
    DifficultyLevel,
    ErrorCode,
    IngestionRunSourceType,
    IngestionRunStatus,
    RejectionCode,
    UploadStatus,
)
from app.contracts.protocols import (
    ConfirmedUploadResult,
    FileStorageAdapter,
    ValidatedUploadDraft,
)
from app.contracts.schemas import (
    IngestionRunSummarySchema,
    MyUploadItemSchema,
    MyUploadsResponse,
    UploadConfirmResponse,
    UploadDeleteResponse,
    UploadPreviewSegmentSchema,
    UploadValidateResponse,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.models import (
    BatchFile,
    IdempotencyRecord,
    IngestionRun,
    Upload,
    UploadSegment,
    User,
)
from app.core.rate_limit import (
    RateLimitSettings,
    enforce_active_draft_limit,
    get_rate_limit_settings,
)
from app.domain.geo.models import (
    ERROR_CODE_FILE_TOO_LARGE,
    GeoParseError,
    ParsedTrack,
    TrackSegment,
)
from app.domain.geo.parser import parse_track_file
from app.eligibility.service import decision_to_entitlement_response, evaluate_entitlement
from app.integrations.storage.errors import StorageError
from app.integrations.storage.validation import validate_storage_key
from app.tracks.config import TracksSettings, get_tracks_settings
from app.workers.app import enqueue_upload_ingestion
from app.workers.lease import (
    DEFAULT_UPLOAD_REJECTED_MESSAGE,
    DEFAULT_UPLOAD_RETRY_MESSAGE,
    DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
)

logger = logging.getLogger(__name__)

OPERATION_UPLOAD_CONFIRM: str = "upload_confirm"
_DUPLICATE_FINGERPRINT_CONSTRAINT = "uq_uploads_user_credit_fingerprint"
_CREDIT_BEARING_STATUS_VALUES: tuple[str, ...] = tuple(
    status.value for status in CREDIT_BEARING_UPLOAD_STATUSES
)
_GPX_ONLY_FORMATS: frozenset[str] = frozenset({"gpx"})
_MAX_FILENAME_LENGTH = 255
_MAX_SAFE_MESSAGE_LENGTH = 300
_UNSAFE_MESSAGE_PATTERN = re.compile(
    r"(?:"
    r"traceback|exception|error:|file\s+\"|sqlalchemy|psycopg|pg_catalog|sqlstate|line\s+\d+"
    r"|(?:^|[\s\"'(\[:=])/(?:[^\s/\"']+/)*[^\s/\"']+/(?=[^\s/\"'])"
    r"|(?:^|[\s\"'(\[:=])/(?:data|var|tmp|etc|home|users|opt|usr|app|srv|mnt|root|proc|sys|dev|"
    r"private|volumes)(?=$|[\s/\"',.;:)\]])"
    r"|(?:^|[\s\"'(\[:=])[a-z]:[\\/][^\s\"']*"
    r"|(?:^|[\s\"'(\[:=])\\\\[^\s\\/]+[\\/][^\s\\/]+"
    r")",
    re.IGNORECASE,
)

_REJECTION_CODE_MESSAGES: dict[RejectionCode, str] = {
    RejectionCode.DEGENERATE_GEOMETRY: (
        "Track could not be added to the network because its geometry produced no usable segments."
    ),
    RejectionCode.OUTSIDE_SERVICE_AREA: (
        "Track could not be added because it lies outside the supported service area."
    ),
    RejectionCode.QUALITY_RULE_FAILED: (
        "Track could not be added because it did not meet network quality requirements."
    ),
}

EnqueueUploadFn = Callable[[Session, UUID], int]


def sanitize_upload_filename(raw_filename: str) -> str:
    """Strip directory components and reject control characters while preserving UTF-8 basenames."""
    if not isinstance(raw_filename, str):
        raise AppError(
            status_code=422,
            code=ErrorCode.UNSUPPORTED_FORMAT.value,
            message="Uploaded file must include a valid .gpx filename.",
        )
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in raw_filename):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Uploaded filename contains forbidden control characters.",
        )

    # Strip both POSIX and Windows directory prefixes without translating user characters.
    basename = raw_filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not basename or basename in (".", ".."):
        raise AppError(
            status_code=422,
            code=ErrorCode.UNSUPPORTED_FORMAT.value,
            message="Uploaded file must include a valid .gpx filename.",
        )
    if len(basename) > _MAX_FILENAME_LENGTH:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message=f"Uploaded filename must not exceed {_MAX_FILENAME_LENGTH} characters.",
        )
    return basename


def compute_confirm_payload_fingerprint(upload_id: UUID, overall_difficulty: int) -> str:
    """Compute canonical SHA-256 fingerprint binding ``Idempotency-Key`` to confirm payload."""
    payload = f"{OPERATION_UPLOAD_CONFIRM}:{upload_id}:{overall_difficulty}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def derive_credit_state(upload_status: UploadStatus) -> CreditState:
    """Derive ``CreditState`` from an upload's durable lifecycle status."""
    if upload_status == UploadStatus.ACTIVE:
        return CreditState.PERMANENT
    if upload_status in CREDIT_BEARING_UPLOAD_STATUSES:
        return CreditState.PROVISIONAL
    return CreditState.NONE


def _segment_to_linestring_wkt(segment: TrackSegment) -> str:
    coords = ", ".join(f"{pt.lon:.6f} {pt.lat:.6f}" for pt in segment.points)
    return f"LINESTRING({coords})"


def _is_duplicate_fingerprint_integrity_error(exc: IntegrityError) -> bool:
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    if sqlstate is not None and sqlstate != "23505":
        return False
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None)
    if isinstance(constraint_name, str) and (
        constraint_name.lower() == _DUPLICATE_FINGERPRINT_CONSTRAINT
    ):
        return True
    return _DUPLICATE_FINGERPRINT_CONSTRAINT in str(orig if orig is not None else exc).lower()


def _is_safe_display_message(message: str | None) -> bool:
    if not message:
        return False
    stripped = message.strip()
    if not stripped or len(stripped) > _MAX_SAFE_MESSAGE_LENGTH:
        return False
    if "\n" in stripped or "\r" in stripped:
        return False
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in stripped):
        return False
    return _UNSAFE_MESSAGE_PATTERN.search(stripped) is None


def _build_safe_upload_message(
    upload: Upload,
    upload_status: UploadStatus,
    rejection_code: RejectionCode | None,
) -> str | None:
    if upload_status in (UploadStatus.ACTIVE, UploadStatus.PENDING, UploadStatus.PROCESSING):
        return None
    if _is_safe_display_message(upload.safe_error_message):
        assert upload.safe_error_message is not None
        return upload.safe_error_message.strip()
    if upload_status == UploadStatus.REJECTED:
        if rejection_code is not None:
            return _REJECTION_CODE_MESSAGES.get(rejection_code, DEFAULT_UPLOAD_REJECTED_MESSAGE)
        return DEFAULT_UPLOAD_REJECTED_MESSAGE
    if upload_status == UploadStatus.RETRY:
        return DEFAULT_UPLOAD_RETRY_MESSAGE
    if upload_status == UploadStatus.TECHNICAL_FAILED:
        return DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE
    return None


def _derive_ingestion_run_status(
    run: IngestionRun,
    upload_status: UploadStatus,
) -> IngestionRunStatus:
    if run.completed_at is not None:
        return IngestionRunStatus.COMPLETED
    if upload_status == UploadStatus.REJECTED:
        return IngestionRunStatus.REJECTED
    if upload_status == UploadStatus.TECHNICAL_FAILED:
        return IngestionRunStatus.FAILED
    return IngestionRunStatus.RUNNING


def _validate_idempotency_key(raw_key: str) -> str:
    if not isinstance(raw_key, str):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Idempotency-Key header is required.",
        )
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in raw_key):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Idempotency-Key header contains forbidden control characters.",
        )
    cleaned = raw_key.strip()
    if not (1 <= len(cleaned) <= 255):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Idempotency-Key header must be between 1 and 255 characters.",
        )
    return cleaned


def _build_validate_response(draft: ValidatedUploadDraft) -> UploadValidateResponse:
    segments = [
        UploadPreviewSegmentSchema(
            segment_index=seg.index,
            points=[
                CoordinateSchema(lat=pt.lat, lng=pt.lon, ele=pt.ele)
                for pt in seg.points
            ],
        )
        for seg in draft.parsed_track.segments
    ]
    point_count = sum(len(seg.points) for seg in draft.parsed_track.segments)
    return UploadValidateResponse(
        upload_id=draft.upload_id,
        filename=draft.filename,
        status=UploadStatus.DRAFT,
        credit_state=CreditState.NONE,
        point_count=point_count,
        segments=segments,
        expires_at=draft.expires_at,
    )


class TracksService:
    """User track upload lifecycle service implementing validate, confirm, delete, and listing."""

    def __init__(
        self,
        db: Session,
        storage: FileStorageAdapter,
        *,
        core_settings: Settings | None = None,
        tracks_settings: TracksSettings | None = None,
        rate_limit_settings: RateLimitSettings | None = None,
        enqueue_fn: EnqueueUploadFn = enqueue_upload_ingestion,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._storage = storage
        self._core_settings = core_settings or get_settings()
        self._tracks_settings = tracks_settings or get_tracks_settings()
        self._rate_limit_settings = rate_limit_settings or get_rate_limit_settings()
        self._enqueue_fn = enqueue_fn
        self._clock = clock

    def _now(self, now: datetime | None = None) -> datetime:
        if now is not None:
            return as_utc(now)
        if self._clock is not None:
            return as_utc(self._clock())
        return datetime.now(UTC)

    def _precheck_active_draft_limit(self, user_id: int, *, now: datetime) -> None:
        limit = self._rate_limit_settings.max_active_drafts_per_user
        active_draft_count = int(
            self._db.scalar(
                select(func.count(Upload.id)).where(
                    Upload.user_id == user_id,
                    Upload.status == UploadStatus.DRAFT.value,
                    or_(
                        Upload.draft_expires_at.is_(None),
                        Upload.draft_expires_at > now,
                    ),
                )
            )
            or 0
        )
        # Release any implicit read transaction before durable storage I/O.
        if self._db.in_transaction():
            self._db.rollback()

        if active_draft_count >= limit:
            raise AppError(
                status_code=429,
                code=ErrorCode.DRAFT_LIMIT_EXCEEDED.value,
                message=(
                    f"Maximum of {limit} active draft uploads reached. "
                    "Please confirm or cancel an existing draft before uploading another file."
                ),
                details={
                    "active_drafts": active_draft_count,
                    "max_active_drafts": limit,
                },
            )

    def validate_upload(
        self,
        user_id: int,
        filename: str,
        content: bytes,
        *,
        now: datetime | None = None,
    ) -> ValidatedUploadDraft:
        """Validate GPX bytes, publish durably to storage first, then create DRAFT + segments."""
        effective_now = self._now(now)
        sanitized_name = sanitize_upload_filename(filename)

        try:
            parsed_track: ParsedTrack = parse_track_file(
                sanitized_name,
                content,
                max_upload_mb=self._core_settings.max_upload_mb,
                max_upload_points=self._core_settings.max_upload_points,
                allowed_formats=_GPX_ONLY_FORMATS,
            )
        except GeoParseError as exc:
            status_code = 413 if exc.code == ERROR_CODE_FILE_TOO_LARGE else 422
            raise AppError(
                status_code=status_code,
                code=exc.code,
                message=exc.message,
            ) from exc

        # Pre-check active draft quota before performing durable storage I/O.
        self._precheck_active_draft_limit(user_id, now=effective_now)

        upload_id = uuid4()
        storage_key = f"uploads/{user_id}/{upload_id}.gpx"
        validate_storage_key(storage_key)

        # AC-91: durable file publication MUST complete before any DB row is inserted.
        try:
            stored_ref = self._storage.put_durable(storage_key, content)
        except StorageError as exc:
            raise AppError(
                status_code=503,
                code=ErrorCode.STORAGE_FAILURE.value,
                message=exc.message,
            ) from exc

        draft_expires_at = effective_now + timedelta(
            minutes=self._tracks_settings.draft_ttl_minutes
        )

        try:
            # Row-locked quota enforcement closes TOCTOU races between concurrent uploads.
            enforce_active_draft_limit(
                self._db,
                user_id,
                max_active_drafts=self._rate_limit_settings.max_active_drafts_per_user,
                now=effective_now,
            )

            upload = Upload(
                id=upload_id,
                user_id=user_id,
                filename=sanitized_name,
                original_ref=stored_ref.key,
                file_sha256=parsed_track.file_sha256,
                normalized_fingerprint=parsed_track.normalized_fingerprint,
                status=UploadStatus.DRAFT.value,
                overall_difficulty=None,
                draft_expires_at=draft_expires_at,
                created_at=effective_now,
            )
            self._db.add(upload)
            self._db.flush()

            for segment in parsed_track.segments:
                self._db.add(
                    UploadSegment(
                        upload_id=upload_id,
                        segment_index=segment.index,
                        geom=WKTElement(_segment_to_linestring_wkt(segment), srid=4326),
                    )
                )
            self._db.commit()
        except Exception:
            self._db.rollback()
            # Best-effort unlink of the just-written unreferenced object; orphan cleanup backs this.
            try:
                self._storage.delete_if_exists(stored_ref.key)
            except Exception:
                logger.warning("Best-effort cleanup failed for uncommitted upload key")
            raise

        return ValidatedUploadDraft(
            upload_id=upload_id,
            filename=sanitized_name,
            original_ref=stored_ref.key,
            parsed_track=parsed_track,
            expires_at=draft_expires_at,
        )

    def validate_upload_for_http(
        self,
        user_id: int,
        filename: str,
        content: bytes,
        *,
        now: datetime | None = None,
    ) -> UploadValidateResponse:
        """Validate GPX upload and build the frozen ``UploadValidateResponse`` HTTP payload."""
        draft = self.validate_upload(user_id, filename, content, now=now)
        return _build_validate_response(draft)

    def confirm_upload_for_http(
        self,
        user_id: int,
        upload_id: UUID,
        overall_difficulty: DifficultyLevel,
        *,
        idempotency_key: str,
        session_id: UUID | None = None,
        now: datetime | None = None,
    ) -> tuple[UploadConfirmResponse, bool]:
        """Atomically confirm a DRAFT upload, enqueue ingestion, and return response + replay."""
        if isinstance(overall_difficulty, bool) or overall_difficulty not in (1, 2, 3):
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message="Overall difficulty must be an integer between 1 and 3.",
            )
        cleaned_key = _validate_idempotency_key(idempotency_key)
        effective_now = self._now(now)
        payload_fingerprint = compute_confirm_payload_fingerprint(upload_id, overall_difficulty)

        # Ensure a clean transaction boundary (releasing any prior auth-lookup read transaction).
        if self._db.in_transaction():
            self._db.rollback()

        try:
            # 1. Lock the user row first (consistent lock order: users -> uploads).
            user = self._db.scalar(select(User).where(User.id == user_id).with_for_update())
            if user is None:
                raise AppError(
                    status_code=404,
                    code=ErrorCode.NOT_FOUND.value,
                    message="User account was not found.",
                )

            # 2. Check IdempotencyRecord for (user_id, "upload_confirm", key).
            existing_idem = self._db.scalar(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.user_id == user_id,
                    IdempotencyRecord.operation == OPERATION_UPLOAD_CONFIRM,
                    IdempotencyRecord.key == cleaned_key,
                )
            )
            if existing_idem is not None:
                if as_utc(existing_idem.expires_at) <= effective_now:
                    self._db.delete(existing_idem)
                    self._db.flush()
                elif existing_idem.payload_fingerprint != payload_fingerprint:
                    raise AppError(
                        status_code=422,
                        code=ErrorCode.IDEMPOTENCY_KEY_MISMATCH.value,
                        message=(
                            "Idempotency-Key was already used with a different upload or "
                            "difficulty payload."
                        ),
                    )
                else:
                    replayed = UploadConfirmResponse.model_validate(existing_idem.response_json)
                    self._db.rollback()
                    return replayed, True

            # 3. Lock the target Upload row and verify ownership, DRAFT status, and expiry.
            upload = self._db.scalar(
                select(Upload).where(Upload.id == upload_id).with_for_update()
            )
            if upload is None:
                raise AppError(
                    status_code=404,
                    code=ErrorCode.NOT_FOUND.value,
                    message="Upload draft was not found.",
                )
            if upload.user_id != user_id:
                raise AppError(
                    status_code=403,
                    code=ErrorCode.FORBIDDEN.value,
                    message="You do not have permission to confirm this upload.",
                )
            if upload.status != UploadStatus.DRAFT.value:
                raise AppError(
                    status_code=409,
                    code=ErrorCode.CONFLICT.value,
                    message=(
                        f"Upload cannot be confirmed because its status is '{upload.status}'."
                    ),
                )
            if (
                upload.draft_expires_at is not None
                and as_utc(upload.draft_expires_at) <= effective_now
            ):
                raise AppError(
                    status_code=409,
                    code=ErrorCode.CONFLICT.value,
                    message="Upload draft has expired. Please upload the GPX file again.",
                )

            # 4. Enforce same-user canonical duplicate policy across credit-bearing statuses.
            duplicate_id = self._db.scalar(
                select(Upload.id)
                .where(
                    Upload.user_id == user_id,
                    Upload.id != upload_id,
                    Upload.normalized_fingerprint == upload.normalized_fingerprint,
                    Upload.status.in_(_CREDIT_BEARING_STATUS_VALUES),
                )
                .limit(1)
            )
            if duplicate_id is not None:
                raise AppError(
                    status_code=409,
                    code=ErrorCode.DUPLICATE_UPLOAD.value,
                    message="You have already submitted a track with identical route geometry.",
                )

            # 5. Transition DRAFT -> PENDING and enqueue ingestion job in the SAME DB transaction.
            upload.status = UploadStatus.PENDING.value
            upload.overall_difficulty = int(overall_difficulty)
            upload.accepted_at = effective_now
            upload.draft_expires_at = None
            self._db.flush()

            self._enqueue_fn(self._db, upload.id)

            # 6. Compute updated entitlement (now including this PENDING upload) and persist replay.
            decision = evaluate_entitlement(
                self._db,
                user_id,
                session_id=session_id,
                now=effective_now,
            )
            response = UploadConfirmResponse(
                upload_id=upload.id,
                filename=upload.filename,
                status=UploadStatus.PENDING,
                credit_state=CreditState.PROVISIONAL,
                overall_difficulty=overall_difficulty,
                accepted_at=effective_now,
                entitlement=decision_to_entitlement_response(decision),
            )
            self._db.add(
                IdempotencyRecord(
                    user_id=user_id,
                    operation=OPERATION_UPLOAD_CONFIRM,
                    key=cleaned_key,
                    payload_fingerprint=payload_fingerprint,
                    status_code=202,
                    response_json=response.model_dump(mode="json"),
                    created_at=effective_now,
                    expires_at=effective_now
                    + timedelta(hours=self._tracks_settings.idempotency_ttl_hours),
                )
            )
            self._db.commit()
            return response, False
        except IntegrityError as exc:
            self._db.rollback()
            if _is_duplicate_fingerprint_integrity_error(exc):
                raise AppError(
                    status_code=409,
                    code=ErrorCode.DUPLICATE_UPLOAD.value,
                    message="You have already submitted a track with identical route geometry.",
                ) from exc
            raise
        except Exception:
            self._db.rollback()
            raise

    def confirm_upload(
        self,
        user_id: int,
        upload_id: UUID,
        overall_difficulty: DifficultyLevel,
        *,
        idempotency_key: str,
        session_id: UUID | None = None,
        now: datetime | None = None,
    ) -> ConfirmedUploadResult:
        """Protocol-compatible confirm returning ``ConfirmedUploadResult``."""
        response, replayed = self.confirm_upload_for_http(
            user_id,
            upload_id,
            overall_difficulty,
            idempotency_key=idempotency_key,
            session_id=session_id,
            now=now,
        )
        return ConfirmedUploadResult(
            upload_id=response.upload_id,
            status=response.status,
            credit_state=response.credit_state,
            overall_difficulty=response.overall_difficulty,
            accepted_at=response.accepted_at,
            idempotent_replay=replayed,
        )

    def delete_draft(self, user_id: int, upload_id: UUID) -> UploadDeleteResponse:
        """Delete an owned ``DRAFT`` upload inside DB first, then unlink storage post-commit."""
        if self._db.in_transaction():
            self._db.rollback()

        original_ref: str | None = None
        should_delete_file = False

        try:
            upload = self._db.scalar(
                select(Upload).where(Upload.id == upload_id).with_for_update()
            )
            if upload is None:
                raise AppError(
                    status_code=404,
                    code=ErrorCode.NOT_FOUND.value,
                    message="Upload draft was not found.",
                )
            if upload.user_id != user_id:
                raise AppError(
                    status_code=403,
                    code=ErrorCode.FORBIDDEN.value,
                    message="You do not have permission to delete this upload.",
                )
            if upload.status != UploadStatus.DRAFT.value:
                raise AppError(
                    status_code=409,
                    code=ErrorCode.CONFLICT.value,
                    message="Only unconfirmed DRAFT uploads can be cancelled.",
                )

            original_ref = upload.original_ref
            self._db.delete(upload)
            self._db.flush()

            if original_ref:
                still_in_uploads = self._db.scalar(
                    select(Upload.id).where(Upload.original_ref == original_ref).limit(1)
                )
                still_in_batch = self._db.scalar(
                    select(BatchFile.id).where(BatchFile.source_ref == original_ref).limit(1)
                )
                should_delete_file = still_in_uploads is None and still_in_batch is None

            self._db.commit()
        except Exception:
            self._db.rollback()
            raise

        # Post-commit storage deletion guarantees DB reference is removed first (AC-92).
        if should_delete_file and original_ref:
            try:
                self._storage.delete_if_exists(original_ref)
            except Exception:
                logger.warning("Post-commit storage deletion failed after draft cancellation")

        return UploadDeleteResponse(upload_id=upload_id, deleted=True)

    def list_my_uploads(
        self,
        user_id: int,
        *,
        session_id: UUID | None = None,
        now: datetime | None = None,
    ) -> MyUploadsResponse:
        """Return strictly current user's non-DRAFT uploads, entitlement, and ACTIVE-only level."""
        effective_now = self._now(now)

        uploads = list(
            self._db.scalars(
                select(Upload)
                .where(
                    Upload.user_id == user_id,
                    Upload.status != UploadStatus.DRAFT.value,
                )
                .order_by(Upload.created_at.desc(), Upload.id.desc())
            ).all()
        )

        latest_runs_by_upload: dict[UUID, IngestionRun] = {}
        if uploads:
            upload_ids = [upload.id for upload in uploads]
            runs = list(
                self._db.scalars(
                    select(IngestionRun)
                    .where(IngestionRun.upload_id.in_(upload_ids))
                    .order_by(IngestionRun.created_at.desc())
                ).all()
            )
            for run in runs:
                if run.upload_id is not None and run.upload_id not in latest_runs_by_upload:
                    latest_runs_by_upload[run.upload_id] = run

        items: list[MyUploadItemSchema] = []
        for upload in uploads:
            upload_status = UploadStatus(upload.status)
            rejection_code = (
                RejectionCode(upload.rejection_code)
                if upload.rejection_code is not None
                else None
            )
            overall_difficulty = (
                cast(DifficultyLevel, upload.overall_difficulty)
                if upload.overall_difficulty in (1, 2, 3)
                else None
            )
            latest_run = latest_runs_by_upload.get(upload.id)
            run_summary: IngestionRunSummarySchema | None = None
            if latest_run is not None:
                run_summary = IngestionRunSummarySchema(
                    id=latest_run.id,
                    source_type=cast(IngestionRunSourceType, latest_run.source_type),
                    status=_derive_ingestion_run_status(latest_run, upload_status),
                    track_id=latest_run.track_id,
                    graph_revision_before=int(latest_run.graph_revision_before),
                    created_at=as_utc(latest_run.created_at),
                    completed_at=(
                        as_utc(latest_run.completed_at)
                        if latest_run.completed_at is not None
                        else None
                    ),
                )

            submitted_dt = upload.accepted_at or upload.created_at
            items.append(
                MyUploadItemSchema(
                    upload_id=upload.id,
                    filename=upload.filename,
                    status=upload_status,
                    credit_state=derive_credit_state(upload_status),
                    overall_difficulty=overall_difficulty,
                    rejection_code=rejection_code,
                    safe_error_message=_build_safe_upload_message(
                        upload,
                        upload_status,
                        rejection_code,
                    ),
                    submitted_at=as_utc(submitted_dt),
                    processed_at=(
                        as_utc(upload.processed_at) if upload.processed_at is not None else None
                    ),
                    latest_ingestion_run=run_summary,
                )
            )

        decision = evaluate_entitlement(
            self._db,
            user_id,
            session_id=session_id,
            now=effective_now,
        )
        entitlement = decision_to_entitlement_response(decision)
        return MyUploadsResponse(
            uploads=items,
            entitlement=entitlement,
            contribution_level=decision.contribution_level,
        )


__all__ = [
    "EnqueueUploadFn",
    "OPERATION_UPLOAD_CONFIRM",
    "TracksService",
    "compute_confirm_payload_fingerprint",
    "derive_credit_state",
    "sanitize_upload_filename",
]
