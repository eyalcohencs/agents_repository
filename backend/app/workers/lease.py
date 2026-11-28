"""Per-attempt lease claiming, heartbeat renewal, universal fencing, and alerts (T-012).

Implements ARCHITECTURE.md §4.5, SPEC AC-63, AC-79, AC-80, and QA_REPORT.md §4 hardening:
- Supports both ``uploads`` (``UUID`` PK) and ``batch_files`` (``int`` PK).
- Rejects ``bool`` and invalid values on all duration/count arguments; caps retry backoff.
- Universal stale-worker fencing: every transition (``ACTIVE``/``REJECTED``/``RETRY``/
  ``TECHNICAL_FAILED`` on ``uploads``; ``COMPLETED``/``SKIPPED``/``RETRY``/``FAILED`` on
  ``batch_files``) executes inside a savepoint with
  ``WHERE id = :id AND status = 'PROCESSING' AND active_attempt_id = :attempt_id``,
  rolling back and raising ``StaleAttemptError`` on ``rowcount == 0``.
- Background ``LeaseHeartbeatThread`` catches ``Exception`` (never ``BaseException``) and
  stops cleanly on context exit or lease loss.
- Post-commit ``OperationalAlertHook`` protocol + ``TechnicalFailureAlert`` (zero PII/traces).
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, cast, runtime_checkable
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.contracts.common import BatchFileStatus, RejectionCode, UploadStatus
from app.core.config import get_settings

logger = logging.getLogger(__name__)

EntityType = Literal["upload", "batch_file"]
UploadTerminalOrRetryStatus = Literal["ACTIVE", "REJECTED", "RETRY", "TECHNICAL_FAILED"]
BatchFileTerminalOrRetryStatus = Literal["COMPLETED", "SKIPPED", "RETRY", "FAILED"]

MAX_BACKOFF_EXPONENT: int = 10
MAX_RETRY_BACKOFF_SECONDS: float = 3600.0

_VALID_UPLOAD_FENCED_TARGETS: frozenset[str] = frozenset(
    {
        UploadStatus.ACTIVE.value,
        UploadStatus.REJECTED.value,
        UploadStatus.RETRY.value,
        UploadStatus.TECHNICAL_FAILED.value,
    }
)
_VALID_BATCH_FILE_FENCED_TARGETS: frozenset[str] = frozenset(
    {
        BatchFileStatus.COMPLETED.value,
        BatchFileStatus.SKIPPED.value,
        BatchFileStatus.RETRY.value,
        BatchFileStatus.FAILED.value,
    }
)
_VALID_REJECTION_CODES: frozenset[str] = frozenset(code.value for code in RejectionCode)

DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE = (
    "Track processing is delayed after maximum retry attempts. "
    "Your contribution credit is preserved."
)
DEFAULT_UPLOAD_RETRY_MESSAGE = "Temporary processing error; automatic retry scheduled."
DEFAULT_UPLOAD_REJECTED_MESSAGE = "Track could not be added to the network."
DEFAULT_BATCH_FILE_FAILED_MESSAGE = "Batch file processing failed after maximum retry attempts."
DEFAULT_BATCH_FILE_RETRY_MESSAGE = "Temporary batch processing error; automatic retry scheduled."
DEFAULT_BATCH_FILE_SKIPPED_MESSAGE = "Batch file was skipped."


def _validate_positive_float(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number.")
    as_float = float(value)
    if not math.isfinite(as_float) or as_float <= 0.0:
        raise ValueError(f"{name} must be a finite positive number.")
    return as_float


def _validate_non_negative_float(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number.")
    as_float = float(value)
    if not math.isfinite(as_float) or as_float < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number.")
    return as_float


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _validate_non_negative_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def _normalize_optional_now(now: datetime | None) -> datetime | None:
    if now is None:
        return None
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime.")
    return now.astimezone(UTC)


def compute_retry_backoff_seconds(
    attempt_count: int,
    *,
    base_seconds: float = 5.0,
    max_exponent: int = MAX_BACKOFF_EXPONENT,
    max_delay_seconds: float = MAX_RETRY_BACKOFF_SECONDS,
) -> float:
    """Compute capped exponential backoff delay in seconds (QA_REPORT.md §4)."""
    validated_attempt = _validate_positive_int("attempt_count", attempt_count)
    validated_base = _validate_non_negative_float("base_seconds", base_seconds)
    validated_max_exp = _validate_non_negative_int("max_exponent", max_exponent)
    validated_max_delay = _validate_non_negative_float("max_delay_seconds", max_delay_seconds)

    exponent = min(validated_attempt - 1, validated_max_exp)
    delay = validated_base * float(2**exponent)
    return min(delay, validated_max_delay)


def should_exhaust_attempts(
    attempt_count: int,
    *,
    max_attempts: int | None = None,
) -> bool:
    """Return ``True`` when ``attempt_count`` has reached the configured retry limit."""
    validated_attempt = _validate_positive_int("attempt_count", attempt_count)
    effective_max = (
        get_settings().worker_max_attempts if max_attempts is None else max_attempts
    )
    validated_max = _validate_positive_int("max_attempts", effective_max)
    return validated_attempt >= validated_max


class StaleAttemptError(RuntimeError):
    """Raised when a fenced worker transition matches 0 rows due to lease takeover (AC-80)."""

    def __init__(
        self,
        *,
        entity_type: EntityType,
        entity_id: UUID | int,
        attempt_id: UUID,
        target_status: str,
    ) -> None:
        self.entity_type = entity_type
        self.entity_id = entity_id
        self.attempt_id = attempt_id
        self.target_status = target_status
        super().__init__(
            f"Stale attempt fenced out for {entity_type} {entity_id} "
            f"(attempt={attempt_id}, target={target_status})."
        )


@dataclass(frozen=True, slots=True)
class TechnicalFailureAlert:
    """Safe operational alert payload emitted post-commit on retry exhaustion (zero PII)."""

    entity_type: EntityType
    entity_id: str
    attempt_count: int
    error_category: str
    safe_message: str
    occurred_at: datetime
    credit_preserved: bool


@runtime_checkable
class OperationalAlertHook(Protocol):
    """Protocol for dispatching operational alerts when jobs exhaust retries."""

    def emit(self, alert: TechnicalFailureAlert) -> None:
        """Emit a sanitized technical failure alert (must be invoked post-commit)."""
        ...


class StructuredLogAlertHook:
    """Default ``OperationalAlertHook`` logging structured operational alert records."""

    def __init__(self, alert_logger: logging.Logger | None = None) -> None:
        self._logger = alert_logger or logger

    def emit(self, alert: TechnicalFailureAlert) -> None:
        self._logger.error(
            "operational_alert.technical_failure "
            "entity_type=%s entity_id=%s attempt_count=%d error_category=%s "
            "credit_preserved=%s occurred_at=%s safe_message=%s",
            alert.entity_type,
            alert.entity_id,
            alert.attempt_count,
            alert.error_category,
            alert.credit_preserved,
            alert.occurred_at.isoformat(),
            alert.safe_message,
        )


def dispatch_technical_failure_alert(
    alert: TechnicalFailureAlert,
    hook: OperationalAlertHook | None = None,
) -> bool:
    """Dispatch a ``TechnicalFailureAlert`` post-commit, isolating hook failures."""
    effective_hook: OperationalAlertHook = hook if hook is not None else StructuredLogAlertHook()
    try:
        effective_hook.emit(alert)
        return True
    except Exception as exc:
        logger.warning(
            "Operational alert dispatch failed for %s %s: %s",
            alert.entity_type,
            alert.entity_id,
            type(exc).__name__,
        )
        return False


@dataclass(frozen=True, slots=True)
class UploadClaimResult:
    """Outcome of claiming a ``PENDING``/``RETRY`` upload into ``PROCESSING``."""

    claimed: bool
    upload_id: UUID
    attempt_id: UUID | None
    attempt_count: int
    status: str | None
    processing_started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BatchFileClaimResult:
    """Outcome of claiming a ``PENDING``/``RETRY`` batch file into ``PROCESSING``."""

    claimed: bool
    batch_file_id: int
    attempt_id: UUID | None
    attempt_count: int
    status: str | None
    processing_started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FencedTransitionResult:
    """Outcome of a universally fenced ``PROCESSING -> target_status`` transition."""

    entity_type: EntityType
    entity_id: UUID | int
    attempt_id: UUID
    target_status: str
    attempt_count: int
    error_category: str | None = None
    safe_message: str | None = None
    alert: TechnicalFailureAlert | None = None


def claim_upload_attempt(
    session: Session,
    upload_id: UUID,
    *,
    lease_duration_s: float | None = None,
    attempt_id: UUID | None = None,
    now: datetime | None = None,
) -> UploadClaimResult:
    """Atomically claim a ``PENDING`` or ``RETRY`` upload into ``PROCESSING`` with a lease."""
    effective_lease = (
        float(get_settings().worker_lease_duration_s)
        if lease_duration_s is None
        else lease_duration_s
    )
    validated_lease = _validate_positive_float("lease_duration_s", effective_lease)
    effective_now = _normalize_optional_now(now)
    new_attempt_id = attempt_id or uuid4()

    if effective_now is None:
        sql = """
            UPDATE uploads
            SET status = 'PROCESSING',
                active_attempt_id = :attempt_id,
                attempt_count = attempt_count + 1,
                processing_started_at = now(),
                last_heartbeat_at = now(),
                lease_expires_at = now() + make_interval(
                    secs => CAST(:lease_duration_s AS double precision)
                )
            WHERE id = :upload_id
              AND status IN ('PENDING', 'RETRY')
            RETURNING
                id,
                active_attempt_id,
                attempt_count,
                status,
                processing_started_at,
                last_heartbeat_at,
                lease_expires_at
        """
        params: dict[str, Any] = {
            "upload_id": upload_id,
            "attempt_id": new_attempt_id,
            "lease_duration_s": validated_lease,
        }
    else:
        lease_expires = effective_now + timedelta(seconds=validated_lease)
        sql = """
            UPDATE uploads
            SET status = 'PROCESSING',
                active_attempt_id = :attempt_id,
                attempt_count = attempt_count + 1,
                processing_started_at = :now,
                last_heartbeat_at = :now,
                lease_expires_at = :lease_expires_at
            WHERE id = :upload_id
              AND status IN ('PENDING', 'RETRY')
            RETURNING
                id,
                active_attempt_id,
                attempt_count,
                status,
                processing_started_at,
                last_heartbeat_at,
                lease_expires_at
        """
        params = {
            "upload_id": upload_id,
            "attempt_id": new_attempt_id,
            "now": effective_now,
            "lease_expires_at": lease_expires,
        }

    row = session.execute(text(sql), params).mappings().first()
    if row is not None:
        return UploadClaimResult(
            claimed=True,
            upload_id=UUID(str(row["id"])),
            attempt_id=UUID(str(row["active_attempt_id"])),
            attempt_count=int(row["attempt_count"]),
            status=str(row["status"]),
            processing_started_at=cast(datetime | None, row["processing_started_at"]),
            last_heartbeat_at=cast(datetime | None, row["last_heartbeat_at"]),
            lease_expires_at=cast(datetime | None, row["lease_expires_at"]),
        )

    existing = session.execute(
        text("SELECT status, attempt_count FROM uploads WHERE id = :upload_id"),
        {"upload_id": upload_id},
    ).mappings().first()
    return UploadClaimResult(
        claimed=False,
        upload_id=upload_id,
        attempt_id=None,
        attempt_count=int(existing["attempt_count"]) if existing is not None else 0,
        status=str(existing["status"]) if existing is not None else None,
    )


def claim_batch_file_attempt(
    session: Session,
    batch_file_id: int,
    *,
    lease_duration_s: float | None = None,
    attempt_id: UUID | None = None,
    now: datetime | None = None,
) -> BatchFileClaimResult:
    """Atomically claim a ``PENDING`` or ``RETRY`` batch file into ``PROCESSING`` with a lease."""
    validated_id = _validate_positive_int("batch_file_id", batch_file_id)
    effective_lease = (
        float(get_settings().worker_lease_duration_s)
        if lease_duration_s is None
        else lease_duration_s
    )
    validated_lease = _validate_positive_float("lease_duration_s", effective_lease)
    effective_now = _normalize_optional_now(now)
    new_attempt_id = attempt_id or uuid4()

    if effective_now is None:
        sql = """
            UPDATE batch_files
            SET status = 'PROCESSING',
                active_attempt_id = :attempt_id,
                attempt_count = attempt_count + 1,
                processing_started_at = now(),
                last_heartbeat_at = now(),
                lease_expires_at = now() + make_interval(
                    secs => CAST(:lease_duration_s AS double precision)
                ),
                started_at = COALESCE(started_at, now())
            WHERE id = :batch_file_id
              AND status IN ('PENDING', 'RETRY')
            RETURNING
                id,
                active_attempt_id,
                attempt_count,
                status,
                processing_started_at,
                last_heartbeat_at,
                lease_expires_at
        """
        params: dict[str, Any] = {
            "batch_file_id": validated_id,
            "attempt_id": new_attempt_id,
            "lease_duration_s": validated_lease,
        }
    else:
        lease_expires = effective_now + timedelta(seconds=validated_lease)
        sql = """
            UPDATE batch_files
            SET status = 'PROCESSING',
                active_attempt_id = :attempt_id,
                attempt_count = attempt_count + 1,
                processing_started_at = :now,
                last_heartbeat_at = :now,
                lease_expires_at = :lease_expires_at,
                started_at = COALESCE(started_at, :now)
            WHERE id = :batch_file_id
              AND status IN ('PENDING', 'RETRY')
            RETURNING
                id,
                active_attempt_id,
                attempt_count,
                status,
                processing_started_at,
                last_heartbeat_at,
                lease_expires_at
        """
        params = {
            "batch_file_id": validated_id,
            "attempt_id": new_attempt_id,
            "now": effective_now,
            "lease_expires_at": lease_expires,
        }

    row = session.execute(text(sql), params).mappings().first()
    if row is not None:
        return BatchFileClaimResult(
            claimed=True,
            batch_file_id=int(row["id"]),
            attempt_id=UUID(str(row["active_attempt_id"])),
            attempt_count=int(row["attempt_count"]),
            status=str(row["status"]),
            processing_started_at=cast(datetime | None, row["processing_started_at"]),
            last_heartbeat_at=cast(datetime | None, row["last_heartbeat_at"]),
            lease_expires_at=cast(datetime | None, row["lease_expires_at"]),
        )

    existing = session.execute(
        text("SELECT status, attempt_count FROM batch_files WHERE id = :batch_file_id"),
        {"batch_file_id": validated_id},
    ).mappings().first()
    return BatchFileClaimResult(
        claimed=False,
        batch_file_id=validated_id,
        attempt_id=None,
        attempt_count=int(existing["attempt_count"]) if existing is not None else 0,
        status=str(existing["status"]) if existing is not None else None,
    )


def renew_upload_lease(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    *,
    lease_duration_s: float | None = None,
    now: datetime | None = None,
) -> bool:
    """Fenced heartbeat renewal extending ``lease_expires_at`` for an active upload attempt."""
    effective_lease = (
        float(get_settings().worker_lease_duration_s)
        if lease_duration_s is None
        else lease_duration_s
    )
    validated_lease = _validate_positive_float("lease_duration_s", effective_lease)
    effective_now = _normalize_optional_now(now)

    if effective_now is None:
        sql = """
            UPDATE uploads
            SET last_heartbeat_at = now(),
                lease_expires_at = now() + make_interval(
                    secs => CAST(:lease_duration_s AS double precision)
                )
            WHERE id = :upload_id
              AND status = 'PROCESSING'
              AND active_attempt_id = :attempt_id
        """
        params: dict[str, Any] = {
            "upload_id": upload_id,
            "attempt_id": attempt_id,
            "lease_duration_s": validated_lease,
        }
    else:
        sql = """
            UPDATE uploads
            SET last_heartbeat_at = :now,
                lease_expires_at = :lease_expires_at
            WHERE id = :upload_id
              AND status = 'PROCESSING'
              AND active_attempt_id = :attempt_id
        """
        params = {
            "upload_id": upload_id,
            "attempt_id": attempt_id,
            "now": effective_now,
            "lease_expires_at": effective_now + timedelta(seconds=validated_lease),
        }

    result = cast(CursorResult[Any], session.execute(text(sql), params))
    return bool(result.rowcount == 1)


def renew_batch_file_lease(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    *,
    lease_duration_s: float | None = None,
    now: datetime | None = None,
) -> bool:
    """Fenced heartbeat renewal extending ``lease_expires_at`` for an active batch file attempt."""
    validated_id = _validate_positive_int("batch_file_id", batch_file_id)
    effective_lease = (
        float(get_settings().worker_lease_duration_s)
        if lease_duration_s is None
        else lease_duration_s
    )
    validated_lease = _validate_positive_float("lease_duration_s", effective_lease)
    effective_now = _normalize_optional_now(now)

    if effective_now is None:
        sql = """
            UPDATE batch_files
            SET last_heartbeat_at = now(),
                lease_expires_at = now() + make_interval(
                    secs => CAST(:lease_duration_s AS double precision)
                )
            WHERE id = :batch_file_id
              AND status = 'PROCESSING'
              AND active_attempt_id = :attempt_id
        """
        params: dict[str, Any] = {
            "batch_file_id": validated_id,
            "attempt_id": attempt_id,
            "lease_duration_s": validated_lease,
        }
    else:
        sql = """
            UPDATE batch_files
            SET last_heartbeat_at = :now,
                lease_expires_at = :lease_expires_at
            WHERE id = :batch_file_id
              AND status = 'PROCESSING'
              AND active_attempt_id = :attempt_id
        """
        params = {
            "batch_file_id": validated_id,
            "attempt_id": attempt_id,
            "now": effective_now,
            "lease_expires_at": effective_now + timedelta(seconds=validated_lease),
        }

    result = cast(CursorResult[Any], session.execute(text(sql), params))
    return bool(result.rowcount == 1)


class LeaseHeartbeatThread:
    """Background daemon thread periodically renewing an active upload or batch-file lease.

    Catches ``Exception`` (never ``BaseException``) with sanitized logging and stops
    immediately when ``stop()`` is called or when fencing detects lease loss.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        entity_type: EntityType,
        entity_id: UUID | int,
        attempt_id: UUID,
        lease_duration_s: float | None = None,
        heartbeat_interval_s: float | None = None,
    ) -> None:
        if entity_type == "upload":
            if not isinstance(entity_id, UUID):
                raise ValueError("upload entity_id must be a UUID.")
        elif entity_type == "batch_file":
            _validate_positive_int("entity_id", cast(int, entity_id))
        else:
            raise ValueError(f"Unsupported entity_type: {entity_type!r}.")

        settings = get_settings()
        eff_lease = (
            float(settings.worker_lease_duration_s)
            if lease_duration_s is None
            else lease_duration_s
        )
        eff_interval = (
            float(settings.worker_heartbeat_interval_s)
            if heartbeat_interval_s is None
            else heartbeat_interval_s
        )
        validated_lease = _validate_positive_float("lease_duration_s", eff_lease)
        validated_interval = _validate_positive_float("heartbeat_interval_s", eff_interval)
        if validated_interval >= validated_lease:
            raise ValueError("heartbeat_interval_s must be strictly less than lease_duration_s.")

        self._session_factory = session_factory
        self._entity_type: EntityType = entity_type
        self._entity_id = entity_id
        self._attempt_id = attempt_id
        self._lease_duration_s = validated_lease
        self._heartbeat_interval_s = validated_interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.renewals_succeeded: int = 0
        self.lease_lost: bool = False
        self.last_error: Exception | None = None

    def start(self) -> None:
        """Start the background lease heartbeat thread if not already running."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"lease-heartbeat-{self._entity_type}-{self._entity_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        """Signal the heartbeat thread to stop and wait up to ``timeout_s``."""
        validated_timeout = _validate_positive_float("timeout_s", timeout_s)
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=validated_timeout)

    def _run(self) -> None:
        while not self._stop_event.wait(self._heartbeat_interval_s):
            try:
                with self._session_factory() as session, session.begin():
                    if self._entity_type == "upload":
                        renewed = renew_upload_lease(
                            session,
                            cast(UUID, self._entity_id),
                            self._attempt_id,
                            lease_duration_s=self._lease_duration_s,
                        )
                    else:
                        renewed = renew_batch_file_lease(
                            session,
                            cast(int, self._entity_id),
                            self._attempt_id,
                            lease_duration_s=self._lease_duration_s,
                        )
                if renewed:
                    self.renewals_succeeded += 1
                else:
                    self.lease_lost = True
                    logger.warning(
                        "Lease lost during heartbeat renewal for %s %s (attempt=%s)",
                        self._entity_type,
                        self._entity_id,
                        self._attempt_id,
                    )
                    return
            except Exception as exc:
                self.last_error = exc
                logger.warning(
                    "Heartbeat renewal error for %s %s (attempt=%s): %s",
                    self._entity_type,
                    self._entity_id,
                    self._attempt_id,
                    type(exc).__name__,
                )

    def __enter__(self) -> LeaseHeartbeatThread:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _ = (exc_type, exc, tb)
        self.stop()


def transition_upload_fenced(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    target_status: UploadTerminalOrRetryStatus,
    *,
    track_id: str | None = None,
    rejection_code: RejectionCode | str | None = None,
    error_category: str | None = None,
    safe_error_message: str | None = None,
    now: datetime | None = None,
    pre_commit_work: Callable[[Session], None] | None = None,
) -> FencedTransitionResult:
    """Execute a universally fenced ``uploads`` transition (AC-80).

    Executes inside a transaction savepoint with
    ``WHERE id = :id AND status = 'PROCESSING' AND active_attempt_id = :attempt_id``.
    When ``rowcount == 0``, rolls back the savepoint (undoing any ``pre_commit_work``)
    and raises ``StaleAttemptError``.
    """
    if target_status not in _VALID_UPLOAD_FENCED_TARGETS:
        raise ValueError(f"Unsupported fenced upload target_status: {target_status!r}.")

    normalized_rejection: str | None = None
    if rejection_code is not None:
        normalized_rejection = (
            rejection_code.value
            if isinstance(rejection_code, RejectionCode)
            else str(rejection_code)
        )
        if normalized_rejection not in _VALID_REJECTION_CODES:
            raise ValueError(f"Invalid rejection_code: {rejection_code!r}.")

    effective_now = _normalize_optional_now(now)
    is_terminal = target_status in (
        UploadStatus.ACTIVE.value,
        UploadStatus.REJECTED.value,
        UploadStatus.TECHNICAL_FAILED.value,
    )

    if target_status == UploadStatus.ACTIVE.value:
        effective_category: str | None = None
        effective_message: str | None = None
        normalized_rejection = None
    elif target_status == UploadStatus.REJECTED.value:
        effective_category = error_category or "BUSINESS_REJECTED"
        effective_message = safe_error_message or DEFAULT_UPLOAD_REJECTED_MESSAGE
    elif target_status == UploadStatus.RETRY.value:
        effective_category = error_category or "TRANSIENT_ERROR"
        effective_message = safe_error_message or DEFAULT_UPLOAD_RETRY_MESSAGE
    else:  # TECHNICAL_FAILED
        effective_category = error_category or "TECHNICAL_EXHAUSTED"
        effective_message = safe_error_message or DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE

    savepoint = session.begin_nested()
    try:
        if pre_commit_work is not None:
            pre_commit_work(session)

        processed_expr = ":now" if effective_now is not None else "now()"
        processed_clause = (
            f"processed_at = {processed_expr}" if is_terminal else "processed_at = processed_at"
        )
        sql = f"""
            UPDATE uploads
            SET status = :target_status,
                active_attempt_id = NULL,
                lease_expires_at = NULL,
                track_id = COALESCE(:track_id, track_id),
                rejection_code = :rejection_code,
                error_category = :error_category,
                safe_error_message = :safe_error_message,
                {processed_clause}
            WHERE id = :upload_id
              AND status = 'PROCESSING'
              AND active_attempt_id = :attempt_id
            RETURNING attempt_count, processed_at
        """
        params: dict[str, Any] = {
            "upload_id": upload_id,
            "attempt_id": attempt_id,
            "target_status": target_status,
            "track_id": track_id,
            "rejection_code": normalized_rejection,
            "error_category": effective_category,
            "safe_error_message": effective_message,
        }
        if effective_now is not None:
            params["now"] = effective_now

        row = session.execute(text(sql), params).mappings().first()
        if row is None:
            savepoint.rollback()
            raise StaleAttemptError(
                entity_type="upload",
                entity_id=upload_id,
                attempt_id=attempt_id,
                target_status=target_status,
            )

        savepoint.commit()
    except StaleAttemptError:
        raise
    except Exception:
        if savepoint.is_active:
            savepoint.rollback()
        raise

    attempt_count = int(row["attempt_count"])
    occurred_at = cast(datetime | None, row["processed_at"]) or effective_now or datetime.now(UTC)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)

    alert: TechnicalFailureAlert | None = None
    if target_status == UploadStatus.TECHNICAL_FAILED.value:
        alert = TechnicalFailureAlert(
            entity_type="upload",
            entity_id=str(upload_id),
            attempt_count=attempt_count,
            error_category=effective_category or "TECHNICAL_EXHAUSTED",
            safe_message=effective_message or DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
            occurred_at=occurred_at,
            credit_preserved=True,
        )

    return FencedTransitionResult(
        entity_type="upload",
        entity_id=upload_id,
        attempt_id=attempt_id,
        target_status=target_status,
        attempt_count=attempt_count,
        error_category=effective_category,
        safe_message=effective_message,
        alert=alert,
    )


def mark_upload_active(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    *,
    track_id: str | None = None,
    now: datetime | None = None,
    pre_commit_work: Callable[[Session], None] | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> ACTIVE`` transition for a user upload."""
    return transition_upload_fenced(
        session,
        upload_id,
        attempt_id,
        "ACTIVE",
        track_id=track_id,
        now=now,
        pre_commit_work=pre_commit_work,
    )


def mark_upload_rejected(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    *,
    rejection_code: RejectionCode | str | None = None,
    error_category: str = "BUSINESS_REJECTED",
    safe_error_message: str = DEFAULT_UPLOAD_REJECTED_MESSAGE,
    now: datetime | None = None,
    pre_commit_work: Callable[[Session], None] | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> REJECTED`` transition for a deterministic business rejection."""
    return transition_upload_fenced(
        session,
        upload_id,
        attempt_id,
        "REJECTED",
        rejection_code=rejection_code,
        error_category=error_category,
        safe_error_message=safe_error_message,
        now=now,
        pre_commit_work=pre_commit_work,
    )


def mark_upload_retry(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    *,
    error_category: str = "TRANSIENT_ERROR",
    safe_error_message: str = DEFAULT_UPLOAD_RETRY_MESSAGE,
    now: datetime | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> RETRY`` transition for a retryable technical error."""
    return transition_upload_fenced(
        session,
        upload_id,
        attempt_id,
        "RETRY",
        error_category=error_category,
        safe_error_message=safe_error_message,
        now=now,
    )


def mark_upload_technical_failed(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    *,
    error_category: str = "TECHNICAL_EXHAUSTED",
    safe_error_message: str = DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
    now: datetime | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> TECHNICAL_FAILED`` transition retaining provisional credit."""
    return transition_upload_fenced(
        session,
        upload_id,
        attempt_id,
        "TECHNICAL_FAILED",
        error_category=error_category,
        safe_error_message=safe_error_message,
        now=now,
    )


def record_upload_technical_failure(
    session: Session,
    upload_id: UUID,
    attempt_id: UUID,
    *,
    attempt_count: int,
    max_attempts: int | None = None,
    error_category: str = "TRANSIENT_ERROR",
    safe_error_message: str | None = None,
    now: datetime | None = None,
) -> FencedTransitionResult:
    """Transition an upload to ``RETRY`` or ``TECHNICAL_FAILED`` based on ``max_attempts``."""
    if should_exhaust_attempts(attempt_count, max_attempts=max_attempts):
        return mark_upload_technical_failed(
            session,
            upload_id,
            attempt_id,
            error_category=error_category,
            safe_error_message=safe_error_message or DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
            now=now,
        )
    return mark_upload_retry(
        session,
        upload_id,
        attempt_id,
        error_category=error_category,
        safe_error_message=safe_error_message or DEFAULT_UPLOAD_RETRY_MESSAGE,
        now=now,
    )


def transition_batch_file_fenced(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    target_status: BatchFileTerminalOrRetryStatus,
    *,
    track_id: str | None = None,
    error_category: str | None = None,
    safe_reason: str | None = None,
    now: datetime | None = None,
    pre_commit_work: Callable[[Session], None] | None = None,
) -> FencedTransitionResult:
    """Execute a universally fenced ``batch_files`` transition (AC-80).

    Executes inside a savepoint with
    ``WHERE id = :id AND status = 'PROCESSING' AND active_attempt_id = :attempt_id``,
    rolling back and raising ``StaleAttemptError`` when ``rowcount == 0``.
    """
    validated_id = _validate_positive_int("batch_file_id", batch_file_id)
    if target_status not in _VALID_BATCH_FILE_FENCED_TARGETS:
        raise ValueError(f"Unsupported fenced batch_file target_status: {target_status!r}.")

    effective_now = _normalize_optional_now(now)
    is_terminal = target_status in (
        BatchFileStatus.COMPLETED.value,
        BatchFileStatus.SKIPPED.value,
        BatchFileStatus.FAILED.value,
    )

    if target_status == BatchFileStatus.COMPLETED.value:
        effective_category: str | None = None
        effective_reason: str | None = None
    elif target_status == BatchFileStatus.SKIPPED.value:
        effective_category = error_category or "SKIPPED"
        effective_reason = safe_reason or DEFAULT_BATCH_FILE_SKIPPED_MESSAGE
    elif target_status == BatchFileStatus.RETRY.value:
        effective_category = error_category or "TRANSIENT_ERROR"
        effective_reason = safe_reason or DEFAULT_BATCH_FILE_RETRY_MESSAGE
    else:  # FAILED
        effective_category = error_category or "TECHNICAL_EXHAUSTED"
        effective_reason = safe_reason or DEFAULT_BATCH_FILE_FAILED_MESSAGE

    savepoint = session.begin_nested()
    try:
        if pre_commit_work is not None:
            pre_commit_work(session)

        finished_expr = ":now" if effective_now is not None else "now()"
        finished_clause = (
            f"finished_at = {finished_expr}" if is_terminal else "finished_at = finished_at"
        )
        sql = f"""
            UPDATE batch_files
            SET status = :target_status,
                active_attempt_id = NULL,
                lease_expires_at = NULL,
                track_id = COALESCE(:track_id, track_id),
                error_category = :error_category,
                safe_reason = :safe_reason,
                {finished_clause}
            WHERE id = :batch_file_id
              AND status = 'PROCESSING'
              AND active_attempt_id = :attempt_id
            RETURNING attempt_count, finished_at
        """
        params: dict[str, Any] = {
            "batch_file_id": validated_id,
            "attempt_id": attempt_id,
            "target_status": target_status,
            "track_id": track_id,
            "error_category": effective_category,
            "safe_reason": effective_reason,
        }
        if effective_now is not None:
            params["now"] = effective_now

        row = session.execute(text(sql), params).mappings().first()
        if row is None:
            savepoint.rollback()
            raise StaleAttemptError(
                entity_type="batch_file",
                entity_id=validated_id,
                attempt_id=attempt_id,
                target_status=target_status,
            )

        savepoint.commit()
    except StaleAttemptError:
        raise
    except Exception:
        if savepoint.is_active:
            savepoint.rollback()
        raise

    attempt_count = int(row["attempt_count"])
    occurred_at = cast(datetime | None, row["finished_at"]) or effective_now or datetime.now(UTC)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)

    alert: TechnicalFailureAlert | None = None
    if target_status == BatchFileStatus.FAILED.value:
        alert = TechnicalFailureAlert(
            entity_type="batch_file",
            entity_id=str(validated_id),
            attempt_count=attempt_count,
            error_category=effective_category or "TECHNICAL_EXHAUSTED",
            safe_message=effective_reason or DEFAULT_BATCH_FILE_FAILED_MESSAGE,
            occurred_at=occurred_at,
            credit_preserved=False,
        )

    return FencedTransitionResult(
        entity_type="batch_file",
        entity_id=validated_id,
        attempt_id=attempt_id,
        target_status=target_status,
        attempt_count=attempt_count,
        error_category=effective_category,
        safe_message=effective_reason,
        alert=alert,
    )


def mark_batch_file_completed(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    *,
    track_id: str | None = None,
    now: datetime | None = None,
    pre_commit_work: Callable[[Session], None] | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> COMPLETED`` transition for a batch file."""
    return transition_batch_file_fenced(
        session,
        batch_file_id,
        attempt_id,
        "COMPLETED",
        track_id=track_id,
        now=now,
        pre_commit_work=pre_commit_work,
    )


def mark_batch_file_skipped(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    *,
    error_category: str = "SKIPPED",
    safe_reason: str = DEFAULT_BATCH_FILE_SKIPPED_MESSAGE,
    now: datetime | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> SKIPPED`` transition for a batch file."""
    return transition_batch_file_fenced(
        session,
        batch_file_id,
        attempt_id,
        "SKIPPED",
        error_category=error_category,
        safe_reason=safe_reason,
        now=now,
    )


def mark_batch_file_retry(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    *,
    error_category: str = "TRANSIENT_ERROR",
    safe_reason: str = DEFAULT_BATCH_FILE_RETRY_MESSAGE,
    now: datetime | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> RETRY`` transition for a batch file."""
    return transition_batch_file_fenced(
        session,
        batch_file_id,
        attempt_id,
        "RETRY",
        error_category=error_category,
        safe_reason=safe_reason,
        now=now,
    )


def mark_batch_file_failed(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    *,
    error_category: str = "TECHNICAL_EXHAUSTED",
    safe_reason: str = DEFAULT_BATCH_FILE_FAILED_MESSAGE,
    now: datetime | None = None,
) -> FencedTransitionResult:
    """Fenced ``PROCESSING -> FAILED`` transition for an exhausted batch file."""
    return transition_batch_file_fenced(
        session,
        batch_file_id,
        attempt_id,
        "FAILED",
        error_category=error_category,
        safe_reason=safe_reason,
        now=now,
    )


def record_batch_file_technical_failure(
    session: Session,
    batch_file_id: int,
    attempt_id: UUID,
    *,
    attempt_count: int,
    max_attempts: int | None = None,
    error_category: str = "TRANSIENT_ERROR",
    safe_reason: str | None = None,
    now: datetime | None = None,
) -> FencedTransitionResult:
    """Transition a batch file to ``RETRY`` or ``FAILED`` based on ``max_attempts``."""
    if should_exhaust_attempts(attempt_count, max_attempts=max_attempts):
        return mark_batch_file_failed(
            session,
            batch_file_id,
            attempt_id,
            error_category=error_category,
            safe_reason=safe_reason or DEFAULT_BATCH_FILE_FAILED_MESSAGE,
            now=now,
        )
    return mark_batch_file_retry(
        session,
        batch_file_id,
        attempt_id,
        error_category=error_category,
        safe_reason=safe_reason or DEFAULT_BATCH_FILE_RETRY_MESSAGE,
        now=now,
    )


__all__ = [
    "BatchFileClaimResult",
    "BatchFileTerminalOrRetryStatus",
    "DEFAULT_BATCH_FILE_FAILED_MESSAGE",
    "DEFAULT_BATCH_FILE_RETRY_MESSAGE",
    "DEFAULT_BATCH_FILE_SKIPPED_MESSAGE",
    "DEFAULT_UPLOAD_REJECTED_MESSAGE",
    "DEFAULT_UPLOAD_RETRY_MESSAGE",
    "DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE",
    "EntityType",
    "FencedTransitionResult",
    "LeaseHeartbeatThread",
    "MAX_BACKOFF_EXPONENT",
    "MAX_RETRY_BACKOFF_SECONDS",
    "OperationalAlertHook",
    "StaleAttemptError",
    "StructuredLogAlertHook",
    "TechnicalFailureAlert",
    "UploadClaimResult",
    "UploadTerminalOrRetryStatus",
    "claim_batch_file_attempt",
    "claim_upload_attempt",
    "compute_retry_backoff_seconds",
    "dispatch_technical_failure_alert",
    "mark_batch_file_completed",
    "mark_batch_file_failed",
    "mark_batch_file_retry",
    "mark_batch_file_skipped",
    "mark_upload_active",
    "mark_upload_rejected",
    "mark_upload_retry",
    "mark_upload_technical_failed",
    "record_batch_file_technical_failure",
    "record_upload_technical_failure",
    "renew_batch_file_lease",
    "renew_upload_lease",
    "should_exhaust_attempts",
    "transition_batch_file_fenced",
    "transition_upload_fenced",
]
