"""Safe, race-free DB and durable-storage cleanup jobs (T-011, AC-92, AC-71).

Key safety invariants:
- Expired ``DRAFT`` cleanup uses ``SELECT ... FOR UPDATE SKIP LOCKED``, deletes DB
  rows and verifies zero remaining references across ``uploads.original_ref`` (any
  status) and ``batch_files.source_ref``, commits the DB transaction **first**, and
  unlinks unreferenced files from storage only after commit.
- Aged orphan cleanup removes only storage keys strictly older than
  ``ORPHAN_FILE_GRACE_MINUTES`` with zero references in ``uploads`` or ``batch_files``.
  If the DB reference lookup fails, zero files are deleted.
- Session cleanup deletes only expired rows (``expires_at <= now``), retaining
  revoked sessions until expiry for multi-tab ``AC-11`` logout retry safety.
- Route usage cleanup expires overdue ``RESERVED`` rows and nulls expired replay
  payloads, and **never deletes** ``CONSUMED`` rows (enforcing lifetime
  ``FREE_ROUTE_CREATIONS`` per ``AC-71``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, delete, select, tuple_, update
from sqlalchemy.orm import Session

from app.contracts.common import ReservationState, UploadStatus
from app.contracts.protocols import FileStorageAdapter
from app.core.models import BatchFile, IdempotencyRecord, RouteUsage, Upload, UserSession

logger = logging.getLogger(__name__)

_REFERENCE_QUERY_CHUNK_SIZE = 1000


@dataclass(frozen=True, slots=True)
class DraftCleanupResult:
    """Outcome of one batched expired-draft cleanup sweep."""

    deleted_draft_ids: tuple[UUID, ...]
    deleted_file_keys: tuple[str, ...]
    retained_file_keys: tuple[str, ...] = ()
    failed_file_keys: tuple[str, ...] = ()

    @property
    def deleted_count(self) -> int:
        """Return number of expired DRAFT rows removed from the database."""
        return len(self.deleted_draft_ids)


@dataclass(frozen=True, slots=True)
class OrphanCleanupResult:
    """Outcome of one aged unreferenced orphan file sweep."""

    scanned_count: int
    skipped_within_grace_count: int
    skipped_referenced_count: int
    deleted_file_keys: tuple[str, ...]
    failed_file_keys: tuple[str, ...] = ()

    @property
    def deleted_count(self) -> int:
        """Return number of aged orphan files removed from storage."""
        return len(self.deleted_file_keys)


@dataclass(frozen=True, slots=True)
class RouteUsageCleanupResult:
    """Outcome of one batched route-usage reservation/replay cleanup pass."""

    expired_reservations_count: int
    cleared_replays_count: int


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime.")
    return now.astimezone(UTC)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _validate_non_negative_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def _chunked(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _find_referenced_keys(session: Session, keys: Sequence[str]) -> set[str]:
    """Return subset of ``keys`` referenced by any ``uploads`` or ``batch_files`` row."""
    referenced: set[str] = set()
    if not keys:
        return referenced

    for chunk in _chunked(keys, _REFERENCE_QUERY_CHUNK_SIZE):
        upload_refs = session.scalars(
            select(Upload.original_ref).where(Upload.original_ref.in_(chunk))
        ).all()
        batch_refs = session.scalars(
            select(BatchFile.source_ref).where(BatchFile.source_ref.in_(chunk))
        ).all()
        referenced.update(upload_refs)
        referenced.update(batch_refs)
    return referenced


def cleanup_expired_drafts(
    session_factory: Callable[[], Session],
    storage: FileStorageAdapter,
    *,
    now: datetime | None = None,
    batch_size: int = 100,
) -> DraftCleanupResult:
    """Delete expired ``DRAFT`` uploads and post-commit unlink unreferenced files (AC-92).

    Locked ``DRAFT`` rows (e.g. currently being confirmed via ``SELECT ... FOR UPDATE``)
    are skipped via ``SKIP LOCKED``. Non-draft uploads and ``batch_files`` are never
    modified or unlinked.
    """
    effective_now = _normalize_now(now)
    validated_batch_size = _validate_positive_int("batch_size", batch_size)

    deleted_draft_ids: tuple[UUID, ...] = ()
    keys_to_delete: tuple[str, ...] = ()
    retained_keys: tuple[str, ...] = ()

    with session_factory() as session, session.begin():
        expired_rows = session.execute(
            select(Upload.id, Upload.original_ref)
            .where(
                Upload.status == UploadStatus.DRAFT.value,
                Upload.draft_expires_at.is_not(None),
                Upload.draft_expires_at <= effective_now,
            )
            .order_by(Upload.draft_expires_at.asc(), Upload.id.asc())
            .limit(validated_batch_size)
            .with_for_update(skip_locked=True)
        ).all()

        if not expired_rows:
            return DraftCleanupResult(deleted_draft_ids=(), deleted_file_keys=())

        deleted_draft_ids = tuple(row[0] for row in expired_rows)
        candidate_keys = tuple(dict.fromkeys(row[1] for row in expired_rows if row[1]))

        session.execute(
            delete(Upload).where(
                Upload.id.in_(deleted_draft_ids),
                Upload.status == UploadStatus.DRAFT.value,
            )
        )

        still_referenced = _find_referenced_keys(session, candidate_keys)
        keys_to_delete = tuple(key for key in candidate_keys if key not in still_referenced)
        retained_keys = tuple(key for key in candidate_keys if key in still_referenced)

    # DB transaction is now committed; safe to unlink unreferenced files from storage.
    deleted_files: list[str] = []
    failed_files: list[str] = []
    for key in keys_to_delete:
        try:
            if storage.delete_if_exists(key):
                deleted_files.append(key)
        except Exception:
            logger.warning("Post-commit storage deletion failed during draft cleanup")
            failed_files.append(key)

    return DraftCleanupResult(
        deleted_draft_ids=deleted_draft_ids,
        deleted_file_keys=tuple(deleted_files),
        retained_file_keys=retained_keys,
        failed_file_keys=tuple(failed_files),
    )


def cleanup_orphan_files(
    session_factory: Callable[[], Session],
    storage: FileStorageAdapter,
    *,
    now: datetime | None = None,
    grace_minutes: int = 30,
    prefix: str = "",
) -> OrphanCleanupResult:
    """Remove unreferenced storage files strictly older than ``grace_minutes`` (AC-92).

    Fresh in-flight files younger than ``grace_minutes`` are never touched. If the
    database reference query fails, the exception propagates and zero files are deleted.
    """
    effective_now = _normalize_now(now)
    validated_grace = _validate_non_negative_int("grace_minutes", grace_minutes)
    cutoff = effective_now - timedelta(minutes=validated_grace)

    stored_files = list(storage.list_keys(prefix=prefix))
    aged_files = [item for item in stored_files if _ensure_utc(item.modified_at) <= cutoff]
    skipped_within_grace = len(stored_files) - len(aged_files)

    if not aged_files:
        return OrphanCleanupResult(
            scanned_count=len(stored_files),
            skipped_within_grace_count=skipped_within_grace,
            skipped_referenced_count=0,
            deleted_file_keys=(),
        )

    aged_keys = [item.key for item in aged_files]
    with session_factory() as session:
        # Never swallow DB errors; aborting guarantees referenced files are never deleted.
        referenced_keys = _find_referenced_keys(session, aged_keys)

    deleted_files: list[str] = []
    failed_files: list[str] = []
    skipped_referenced = 0

    for item in aged_files:
        if item.key in referenced_keys:
            skipped_referenced += 1
            continue
        try:
            if storage.delete_if_exists(item.key):
                deleted_files.append(item.key)
        except Exception:
            logger.warning("Storage deletion failed during aged orphan sweep")
            failed_files.append(item.key)

    return OrphanCleanupResult(
        scanned_count=len(stored_files),
        skipped_within_grace_count=skipped_within_grace,
        skipped_referenced_count=skipped_referenced,
        deleted_file_keys=tuple(deleted_files),
        failed_file_keys=tuple(failed_files),
    )


def cleanup_expired_sessions(
    session_factory: Callable[[], Session],
    *,
    now: datetime | None = None,
    batch_size: int = 500,
) -> int:
    """Delete sessions whose ``expires_at <= now`` while preserving unexpired revoked rows."""
    effective_now = _normalize_now(now)
    validated_batch_size = _validate_positive_int("batch_size", batch_size)

    with session_factory() as session, session.begin():
        expired_hashes = session.scalars(
            select(UserSession.token_hash)
            .where(UserSession.expires_at <= effective_now)
            .order_by(UserSession.expires_at.asc())
            .limit(validated_batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        if not expired_hashes:
            return 0

        result = cast(
            CursorResult[Any],
            session.execute(
                delete(UserSession).where(
                    UserSession.token_hash.in_(expired_hashes),
                    UserSession.expires_at <= effective_now,
                )
            ),
        )
        return int(result.rowcount or 0)


def cleanup_route_usage(
    session_factory: Callable[[], Session],
    *,
    now: datetime | None = None,
    batch_size: int = 500,
) -> RouteUsageCleanupResult:
    """Expire overdue ``RESERVED`` rows and clear expired replay payloads.

    CRITICAL: ``CONSUMED`` rows are NEVER deleted because they enforce the
    lifetime ``FREE_ROUTE_CREATIONS`` allowance (AC-71).
    """
    effective_now = _normalize_now(now)
    validated_batch_size = _validate_positive_int("batch_size", batch_size)

    with session_factory() as session, session.begin():
        overdue_reservation_ids = session.scalars(
            select(RouteUsage.id)
            .where(
                RouteUsage.state == ReservationState.RESERVED.value,
                RouteUsage.expires_at.is_not(None),
                RouteUsage.expires_at <= effective_now,
            )
            .order_by(RouteUsage.expires_at.asc(), RouteUsage.id.asc())
            .limit(validated_batch_size)
            .with_for_update(skip_locked=True)
        ).all()

        expired_reservations_count = 0
        if overdue_reservation_ids:
            expire_result = cast(
                CursorResult[Any],
                session.execute(
                    update(RouteUsage)
                    .where(
                        RouteUsage.id.in_(overdue_reservation_ids),
                        RouteUsage.state == ReservationState.RESERVED.value,
                    )
                    .values(
                        state=ReservationState.EXPIRED.value,
                        settled_at=effective_now,
                    )
                ),
            )
            expired_reservations_count = int(expire_result.rowcount or 0)

        expired_replay_ids = session.scalars(
            select(RouteUsage.id)
            .where(
                RouteUsage.replay_expires_at.is_not(None),
                RouteUsage.replay_expires_at <= effective_now,
            )
            .order_by(RouteUsage.replay_expires_at.asc(), RouteUsage.id.asc())
            .limit(validated_batch_size)
            .with_for_update(skip_locked=True)
        ).all()

        cleared_replays_count = 0
        if expired_replay_ids:
            replay_result = cast(
                CursorResult[Any],
                session.execute(
                    update(RouteUsage)
                    .where(
                        RouteUsage.id.in_(expired_replay_ids),
                        RouteUsage.replay_expires_at.is_not(None),
                        RouteUsage.replay_expires_at <= effective_now,
                    )
                    .values(
                        response_json=None,
                        replay_expires_at=None,
                    )
                ),
            )
            cleared_replays_count = int(replay_result.rowcount or 0)

    return RouteUsageCleanupResult(
        expired_reservations_count=expired_reservations_count,
        cleared_replays_count=cleared_replays_count,
    )


def cleanup_expired_idempotency_records(
    session_factory: Callable[[], Session],
    *,
    now: datetime | None = None,
    batch_size: int = 500,
) -> int:
    """Delete batched expired ``idempotency_records`` rows where ``expires_at <= now``."""
    effective_now = _normalize_now(now)
    validated_batch_size = _validate_positive_int("batch_size", batch_size)

    with session_factory() as session, session.begin():
        expired_pks = session.execute(
            select(
                IdempotencyRecord.user_id,
                IdempotencyRecord.operation,
                IdempotencyRecord.key,
            )
            .where(IdempotencyRecord.expires_at <= effective_now)
            .order_by(IdempotencyRecord.expires_at.asc())
            .limit(validated_batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        if not expired_pks:
            return 0

        key_tuples = [(row[0], row[1], row[2]) for row in expired_pks]
        result = cast(
            CursorResult[Any],
            session.execute(
                delete(IdempotencyRecord).where(
                    tuple_(
                        IdempotencyRecord.user_id,
                        IdempotencyRecord.operation,
                        IdempotencyRecord.key,
                    ).in_(key_tuples),
                    IdempotencyRecord.expires_at <= effective_now,
                )
            ),
        )
        return int(result.rowcount or 0)


__all__ = [
    "DraftCleanupResult",
    "OrphanCleanupResult",
    "RouteUsageCleanupResult",
    "cleanup_expired_drafts",
    "cleanup_expired_idempotency_records",
    "cleanup_expired_sessions",
    "cleanup_orphan_files",
    "cleanup_route_usage",
]
