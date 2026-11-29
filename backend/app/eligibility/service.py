"""Route entitlement evaluation, rejection grace, and owned free-allowance state machine (T-015).

Implements ARCHITECTURE.md §4.10 & §4.19 and SPEC AC-66..AC-72, AC-81..AC-83, AC-100..AC-103:
- ``compute_coord_fingerprint``: canonical SHA-256 over 6-decimal normalized coordinates
  (``-0.0 -> 0.0``), binding every ``POST /api/routes`` ``request_id`` uniformly across all callers.
- ``evaluate_entitlement``: evaluates ``system`` admin exemption, credit-bearing upload count vs
  ``MIN_REQUIRED_TRACKS``, live session grace, lifetime ``FREE_ROUTE_CREATIONS`` (default ``0``),
  and strictly ``ACTIVE``-only community contribution level.
- ``apply_rejection_grace_in_session``: row-locked (``users FOR UPDATE``) bounded grace applied
  inside the rejection transaction only when losing contribution eligibility.
- ``reserve_free_allowance_in_session`` (Tx1) and ``settle_free_allowance_in_session`` /
  ``release_free_allowance_in_session`` (Tx2): owned reservation state machine with per-attempt
  ``attempt_id`` + ``expires_at > now`` fencing, live session re-verification, independent
  eligibility release, and sanitized replay payload persistence (``diagnostics=None``).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import CursorResult, and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.auth.dependencies import as_utc
from app.configuration.models import (
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    CONFIG_KEY_MIN_REQUIRED_TRACKS,
    CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.contracts.common import (
    CREDIT_BEARING_UPLOAD_STATUSES,
    EntitlementDenialReason,
    ErrorCode,
    ReservationState,
    UploadStatus,
    UserRole,
    derive_contribution_level,
)
from app.contracts.protocols import (
    AllowanceReservationResult,
    AllowanceSettlementResult,
    EligibilityDecision,
    GraceApplicationResult,
)
from app.contracts.schemas import EntitlementResponse
from app.core.errors import AppError
from app.core.models import RouteUsage, Upload, User, UserSession
from app.users.contribution import count_active_uploads

_CREDIT_BEARING_STATUS_VALUES: tuple[str, ...] = tuple(
    status.value for status in CREDIT_BEARING_UPLOAD_STATUSES
)
_ENTITLEMENT_CONFIG_KEYS: tuple[str, ...] = (
    CONFIG_KEY_MIN_REQUIRED_TRACKS,
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS,
)


@dataclass(frozen=True, slots=True)
class EntitlementConfigValues:
    """Resolved FR-022 entitlement thresholds from ``app_config`` with canonical defaults."""

    min_required_tracks: int
    free_route_creations: int
    rejected_track_grace_period_hours: float


def _normalize_now(now: datetime | None, clock: Callable[[], datetime] | None = None) -> datetime:
    if now is not None:
        return as_utc(now)
    if clock is not None:
        return as_utc(clock())
    return datetime.now(UTC)


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _validate_coord(name: str, value: float, *, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite numeric coordinate.")
    numeric = float(value)
    if not math.isfinite(numeric) or not (low <= numeric <= high):
        raise ValueError(f"{name} must be finite and within [{low}, {high}].")
    return numeric


def _format_coord_6dp(value: float) -> str:
    rounded = round(value, 6)
    if rounded == 0.0:
        rounded = 0.0
    return f"{rounded:.6f}"


def compute_coord_fingerprint(
    start_lat: float,
    start_lng: float,
    end_lat: float,
    end_lng: float,
) -> str:
    """Compute canonical SHA-256 fingerprint for route start/end coordinates at 6dp precision.

    Matches ``app.domain.geo.parser`` 6-decimal coordinate normalization (including ``-0.0 -> 0.0``)
    so identical logical route coordinates always produce the same fingerprint across retries.
    """
    s_lat = _validate_coord("start_lat", start_lat, low=-90.0, high=90.0)
    s_lng = _validate_coord("start_lng", start_lng, low=-180.0, high=180.0)
    e_lat = _validate_coord("end_lat", end_lat, low=-90.0, high=90.0)
    e_lng = _validate_coord("end_lng", end_lng, low=-180.0, high=180.0)
    canonical = (
        f"{_format_coord_6dp(s_lat)},{_format_coord_6dp(s_lng)}"
        f"->{_format_coord_6dp(e_lat)},{_format_coord_6dp(e_lng)}"
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _coerce_int_config(raw: Any, default: int, *, minimum: int) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw if raw >= minimum else default
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        coerced = int(raw)
        return coerced if coerced >= minimum else default
    return default


def _coerce_float_config(raw: Any, default: float, *, minimum: float) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        coerced = float(raw)
        if math.isfinite(coerced) and coerced >= minimum:
            return coerced
    return default


def load_entitlement_config(session: Session) -> EntitlementConfigValues:
    """Read FR-022 entitlement settings from ``app_config`` with ``DEFAULT_APP_CONFIG`` fallback."""
    rows = session.execute(
        select(AppConfig.key, AppConfig.value).where(AppConfig.key.in_(_ENTITLEMENT_CONFIG_KEYS))
    ).all()
    raw_map: dict[str, Any] = {str(row[0]): row[1] for row in rows}

    default_min_tracks = int(DEFAULT_APP_CONFIG[CONFIG_KEY_MIN_REQUIRED_TRACKS])
    default_free = int(DEFAULT_APP_CONFIG[CONFIG_KEY_FREE_ROUTE_CREATIONS])
    default_grace = float(DEFAULT_APP_CONFIG[CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS])

    return EntitlementConfigValues(
        min_required_tracks=_coerce_int_config(
            raw_map.get(CONFIG_KEY_MIN_REQUIRED_TRACKS),
            default_min_tracks,
            minimum=1,
        ),
        free_route_creations=_coerce_int_config(
            raw_map.get(CONFIG_KEY_FREE_ROUTE_CREATIONS),
            default_free,
            minimum=0,
        ),
        rejected_track_grace_period_hours=_coerce_float_config(
            raw_map.get(CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS),
            default_grace,
            minimum=0.0,
        ),
    )


def count_qualifying_uploads(session: Session, user_id: int) -> int:
    """Count uploads in credit-bearing statuses (``PENDING``, ``PROCESSING``, ``RETRY``,
    ``TECHNICAL_FAILED``, ``ACTIVE``) for ``user_id``."""
    stmt = (
        select(func.count())
        .select_from(Upload)
        .where(
            Upload.user_id == user_id,
            Upload.status.in_(_CREDIT_BEARING_STATUS_VALUES),
        )
    )
    return int(session.execute(stmt).scalar_one())


def _count_active_allowance_usage(
    session: Session,
    user_id: int,
    *,
    now: datetime,
) -> int:
    """Count lifetime ``CONSUMED`` plus live unexpired ``RESERVED`` slots for ``user_id``."""
    stmt = (
        select(func.count())
        .select_from(RouteUsage)
        .where(
            RouteUsage.user_id == user_id,
            or_(
                RouteUsage.state == ReservationState.CONSUMED.value,
                and_(
                    RouteUsage.state == ReservationState.RESERVED.value,
                    RouteUsage.expires_at.is_not(None),
                    RouteUsage.expires_at > now,
                ),
            ),
        )
    )
    return int(session.execute(stmt).scalar_one())


def _load_live_session(
    session: Session,
    user_id: int,
    session_id: UUID | None,
    *,
    now: datetime,
) -> UserSession | None:
    if session_id is None:
        return None
    user_session = session.scalar(
        select(UserSession).where(
            UserSession.session_id == session_id,
            UserSession.user_id == user_id,
        )
    )
    if user_session is None:
        return None
    if user_session.revoked_at is not None:
        return None
    if as_utc(user_session.expires_at) <= now:
        return None
    return user_session


def _extract_active_grace(
    user_session: UserSession | None,
    *,
    now: datetime,
) -> tuple[bool, datetime | None]:
    if user_session is None or user_session.grace_until is None:
        return False, None
    grace_until = as_utc(user_session.grace_until)
    if grace_until > now:
        return True, grace_until
    return False, None


def verify_live_session_in_session(
    session: Session,
    user_id: int,
    session_id: UUID,
    *,
    now: datetime | None = None,
) -> ErrorCode | None:
    """Re-verify that ``user_id`` and ``session_id`` are active and non-revoked.

    Returns ``None`` when valid, or the exact machine-readable ``ErrorCode``
    (``SESSION_REVOKED``, ``SESSION_EXPIRED``, ``ACCOUNT_INACTIVE``, ``UNAUTHORIZED``)
    when invalid.
    """
    effective_now = _normalize_now(now)
    row = session.execute(
        select(UserSession, User)
        .join(User, UserSession.user_id == User.id)
        .where(
            UserSession.session_id == session_id,
            UserSession.user_id == user_id,
        )
    ).first()
    if row is None:
        return ErrorCode.UNAUTHORIZED

    user_session: UserSession = row[0]
    user: User = row[1]

    if user_session.revoked_at is not None:
        return ErrorCode.SESSION_REVOKED
    if as_utc(user_session.expires_at) <= effective_now:
        return ErrorCode.SESSION_EXPIRED
    if user.user_type == UserRole.INACTIVE.value:
        return ErrorCode.ACCOUNT_INACTIVE
    if user.user_type not in (UserRole.REGULAR.value, UserRole.SYSTEM.value):
        return ErrorCode.FORBIDDEN
    return None


def _to_json_compatible(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    if isinstance(value, BaseModel):
        return _to_json_compatible(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(k): _to_json_compatible(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [_to_json_compatible(item) for item in value]
    return str(value)


def _sanitize_replay_payload(response_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return JSON-serializable replay payload with admin diagnostics stripped (RBAC)."""
    sanitized = cast(dict[str, Any], _to_json_compatible(dict(response_payload)))
    sanitized["diagnostics"] = None
    return sanitized


def decision_to_entitlement_response(decision: EligibilityDecision) -> EntitlementResponse:
    """Convert an ``EligibilityDecision`` dataclass to the frozen ``EntitlementResponse`` schema."""
    return EntitlementResponse(
        allowed=decision.allowed,
        reason=decision.reason,
        admin_exempt=decision.admin_exempt,
        contribution_eligible=decision.contribution_eligible,
        qualifying_count=decision.qualifying_count,
        min_required_tracks=decision.min_required_tracks,
        free_allowance_limit=decision.free_allowance_limit,
        free_allowance_remaining=decision.free_allowance_remaining,
        grace_until=decision.grace_until,
        contribution_level=decision.contribution_level,
    )


def evaluate_entitlement(
    session: Session,
    user_id: int,
    *,
    session_id: UUID | None = None,
    now: datetime | None = None,
) -> EligibilityDecision:
    """Evaluate route-creation entitlement, grace, allowance, and ACTIVE-only level."""
    effective_now = _normalize_now(now)
    user = session.get(User, user_id)
    if user is None:
        raise AppError(
            status_code=404,
            code=ErrorCode.NOT_FOUND.value,
            message="User account was not found.",
        )

    config = load_entitlement_config(session)
    qualifying_count = count_qualifying_uploads(session, user_id)
    active_count = count_active_uploads(session, user_id)
    contribution_level = derive_contribution_level(active_count)

    used_allowance = _count_active_allowance_usage(session, user_id, now=effective_now)
    free_allowance_remaining = max(0, config.free_route_creations - used_allowance)
    free_allowance_available = free_allowance_remaining > 0

    live_session = _load_live_session(session, user_id, session_id, now=effective_now)
    grace_valid, grace_until = _extract_active_grace(live_session, now=effective_now)

    contribution_eligible = qualifying_count >= config.min_required_tracks

    if user.user_type == UserRole.INACTIVE.value:
        return EligibilityDecision(
            allowed=False,
            reason=EntitlementDenialReason.ACCOUNT_INACTIVE,
            admin_exempt=False,
            contribution_eligible=contribution_eligible,
            qualifying_count=qualifying_count,
            min_required_tracks=config.min_required_tracks,
            active_count=active_count,
            free_allowance_limit=config.free_route_creations,
            free_allowance_remaining=free_allowance_remaining,
            grace_until=None,
            grace_valid=False,
            contribution_level=contribution_level,
        )

    admin_exempt = user.user_type == UserRole.SYSTEM.value
    allowed = admin_exempt or contribution_eligible or grace_valid or free_allowance_available

    if allowed:
        denial_reason: EntitlementDenialReason | None = None
    elif config.free_route_creations > 0:
        denial_reason = EntitlementDenialReason.ALLOWANCE_EXHAUSTED
    else:
        denial_reason = EntitlementDenialReason.BELOW_THRESHOLD

    return EligibilityDecision(
        allowed=allowed,
        reason=denial_reason,
        admin_exempt=admin_exempt,
        contribution_eligible=contribution_eligible,
        qualifying_count=qualifying_count,
        min_required_tracks=config.min_required_tracks,
        active_count=active_count,
        free_allowance_limit=config.free_route_creations,
        free_allowance_remaining=free_allowance_remaining,
        grace_until=grace_until,
        grace_valid=grace_valid,
        contribution_level=contribution_level,
    )


def apply_rejection_grace_in_session(
    session: Session,
    user_id: int,
    *,
    rejected_upload_id: UUID,
    now: datetime | None = None,
) -> GraceApplicationResult:
    """Apply bounded session grace inside the upload rejection transaction (ARCH §4.10, AC-69/70).

    Locks ``users`` (``FOR UPDATE``), computes ``count_before`` (including ``rejected_upload_id``)
    and ``count_after = count_before - 1`` against current ``MIN_REQUIRED_TRACKS``, and when
    ``count_before >= threshold`` and ``count_after < threshold`` and grace hours > 0, sets
    ``grace_until = LEAST(now + grace_hours, expires_at)`` on every active non-revoked session
    whose ``grace_until`` is null or already expired (never extending active grace).

    Safe whether invoked inside ``pre_commit_work`` immediately before ``UPDATE uploads SET
    status = 'REJECTED'`` (when ``rejected_upload_id`` is still ``PROCESSING``) or immediately
    after the upload row has transitioned to ``REJECTED`` in the same transaction.
    """
    effective_now = _normalize_now(now)

    # 1. Serialize per-user entitlement/grace state transitions.
    user = session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None or user.user_type == UserRole.INACTIVE.value:
        return GraceApplicationResult(grace_applied=False, sessions_updated=0, grace_until=None)

    upload = session.get(Upload, rejected_upload_id)
    if upload is None or upload.user_id != user_id:
        return GraceApplicationResult(grace_applied=False, sessions_updated=0, grace_until=None)

    # Draft uploads never held credit and cannot cause loss of eligibility.
    if upload.status not in _CREDIT_BEARING_STATUS_VALUES and (
        upload.status != UploadStatus.REJECTED.value
    ):
        return GraceApplicationResult(grace_applied=False, sessions_updated=0, grace_until=None)

    config = load_entitlement_config(session)
    if config.rejected_track_grace_period_hours <= 0.0:
        return GraceApplicationResult(grace_applied=False, sessions_updated=0, grace_until=None)

    other_credit_count = int(
        session.execute(
            select(func.count())
            .select_from(Upload)
            .where(
                Upload.user_id == user_id,
                Upload.id != rejected_upload_id,
                Upload.status.in_(_CREDIT_BEARING_STATUS_VALUES),
            )
        ).scalar_one()
    )
    count_before = other_credit_count + 1
    count_after = other_credit_count

    if not (
        count_before >= config.min_required_tracks and count_after < config.min_required_tracks
    ):
        return GraceApplicationResult(grace_applied=False, sessions_updated=0, grace_until=None)

    target_grace_until = effective_now + timedelta(hours=config.rejected_track_grace_period_hours)

    updated_grace_rows = session.scalars(
        update(UserSession)
        .where(
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > effective_now,
            or_(
                UserSession.grace_until.is_(None),
                UserSession.grace_until <= effective_now,
            ),
        )
        .values(grace_until=func.least(target_grace_until, UserSession.expires_at))
        .returning(UserSession.grace_until)
    ).all()

    normalized_graces = [as_utc(dt) for dt in updated_grace_rows if dt is not None]
    if not normalized_graces:
        return GraceApplicationResult(grace_applied=False, sessions_updated=0, grace_until=None)

    return GraceApplicationResult(
        grace_applied=True,
        sessions_updated=len(normalized_graces),
        grace_until=max(normalized_graces),
    )


def reserve_free_allowance_in_session(
    session: Session,
    user_id: int,
    request_id: UUID,
    coord_fingerprint: str,
    *,
    ttl_seconds: int,
    session_id: UUID | None = None,
    now: datetime | None = None,
) -> AllowanceReservationResult:
    """Execute Tx1: uniform request_id/coord binding, replay check, eligibility, and reservation."""
    validated_ttl = _validate_positive_int("ttl_seconds", ttl_seconds)
    if not isinstance(coord_fingerprint, str) or not coord_fingerprint.strip():
        raise ValueError("coord_fingerprint must be a non-empty string.")
    effective_now = _normalize_now(now)

    # Lock the user row to serialize concurrent allowance claims and replays for this user.
    user = session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise AppError(
            status_code=404,
            code=ErrorCode.NOT_FOUND.value,
            message="User account was not found.",
        )

    if user.user_type == UserRole.INACTIVE.value:
        return AllowanceReservationResult(
            outcome="denied",
            denial_reason=EntitlementDenialReason.ACCOUNT_INACTIVE,
        )

    existing = session.scalar(
        select(RouteUsage)
        .where(
            RouteUsage.user_id == user_id,
            RouteUsage.request_id == request_id,
        )
        .with_for_update()
    )

    if existing is not None:
        # Uniform payload binding for ALL callers including eligible/admin (AC-83).
        if existing.coord_fingerprint != coord_fingerprint:
            return AllowanceReservationResult(outcome="conflict")

        if existing.state == ReservationState.CONSUMED.value:
            if (
                existing.replay_expires_at is not None
                and as_utc(existing.replay_expires_at) > effective_now
                and existing.response_json is not None
            ):
                return AllowanceReservationResult(
                    outcome="replayed",
                    replayed_response=dict(existing.response_json),
                )
            return AllowanceReservationResult(outcome="expired")

        if existing.state == ReservationState.RESERVED.value:
            if existing.expires_at is not None and as_utc(existing.expires_at) > effective_now:
                return AllowanceReservationResult(outcome="in_flight")
            existing.state = ReservationState.EXPIRED.value
            existing.settled_at = effective_now

    config = load_entitlement_config(session)
    admin_exempt = user.user_type == UserRole.SYSTEM.value
    qualifying_count = count_qualifying_uploads(session, user_id)
    contribution_eligible = qualifying_count >= config.min_required_tracks
    live_session = _load_live_session(session, user_id, session_id, now=effective_now)
    grace_valid, _ = _extract_active_grace(live_session, now=effective_now)

    if admin_exempt or contribution_eligible or grace_valid:
        if existing is None:
            session.add(
                RouteUsage(
                    user_id=user_id,
                    request_id=request_id,
                    coord_fingerprint=coord_fingerprint,
                    attempt_id=uuid4(),
                    state=ReservationState.NON_ALLOWANCE.value,
                    expires_at=None,
                    response_json=None,
                    replay_expires_at=None,
                    settled_at=effective_now,
                )
            )
        elif existing.state != ReservationState.NON_ALLOWANCE.value:
            existing.attempt_id = uuid4()
            existing.state = ReservationState.NON_ALLOWANCE.value
            existing.expires_at = None
            existing.response_json = None
            existing.replay_expires_at = None
            existing.settled_at = effective_now
        session.flush()
        return AllowanceReservationResult(outcome="non_allowance")

    # Expire any overdue RESERVED rows for this user before evaluating remaining free allowance.
    session.execute(
        update(RouteUsage)
        .where(
            RouteUsage.user_id == user_id,
            RouteUsage.state == ReservationState.RESERVED.value,
            RouteUsage.expires_at.is_not(None),
            RouteUsage.expires_at <= effective_now,
        )
        .values(
            state=ReservationState.EXPIRED.value,
            settled_at=effective_now,
        )
    )

    used_count = _count_active_allowance_usage(session, user_id, now=effective_now)
    if used_count >= config.free_route_creations:
        denial_reason = (
            EntitlementDenialReason.ALLOWANCE_EXHAUSTED
            if config.free_route_creations > 0
            else EntitlementDenialReason.BELOW_THRESHOLD
        )
        return AllowanceReservationResult(outcome="denied", denial_reason=denial_reason)

    attempt_id = uuid4()
    expires_at = effective_now + timedelta(seconds=validated_ttl)
    if existing is None:
        session.add(
            RouteUsage(
                user_id=user_id,
                request_id=request_id,
                coord_fingerprint=coord_fingerprint,
                attempt_id=attempt_id,
                state=ReservationState.RESERVED.value,
                expires_at=expires_at,
                response_json=None,
                replay_expires_at=None,
                settled_at=None,
            )
        )
    else:
        existing.attempt_id = attempt_id
        existing.state = ReservationState.RESERVED.value
        existing.expires_at = expires_at
        existing.response_json = None
        existing.replay_expires_at = None
        existing.settled_at = None
    session.flush()

    return AllowanceReservationResult(
        outcome="reserved",
        attempt_id=attempt_id,
        expires_at=expires_at,
    )


def _release_reserved_attempt(
    session: Session,
    user_id: int,
    request_id: UUID,
    attempt_id: UUID,
    *,
    now: datetime,
) -> bool:
    result = cast(
        CursorResult[Any],
        session.execute(
            update(RouteUsage)
            .where(
                RouteUsage.user_id == user_id,
                RouteUsage.request_id == request_id,
                RouteUsage.attempt_id == attempt_id,
                RouteUsage.state == ReservationState.RESERVED.value,
            )
            .values(
                state=ReservationState.RELEASED.value,
                settled_at=now,
            )
        ),
    )
    return int(result.rowcount or 0) > 0


def settle_free_allowance_in_session(
    session: Session,
    user_id: int,
    request_id: UUID,
    attempt_id: UUID,
    response_payload: Mapping[str, Any],
    *,
    session_id: UUID,
    replay_window_seconds: int,
    now: datetime | None = None,
) -> AllowanceSettlementResult:
    """Execute Tx2: live session check, independent-eligibility release, and fenced settlement.

    Per ARCH §4.10 L327 & AC-72, lowering ``FREE_ROUTE_CREATIONS`` while a live owned reservation
    is already in flight does NOT retroactively invalidate that reservation; ``attempt_id`` +
    ``state = 'RESERVED'`` + ``expires_at > now`` governs atomic settlement.
    """
    validated_window = _validate_positive_int("replay_window_seconds", replay_window_seconds)
    effective_now = _normalize_now(now)

    # Lock the user row before checking live session, independent eligibility, and settling.
    user = session.scalar(select(User).where(User.id == user_id).with_for_update())
    live_session = _load_live_session(session, user_id, session_id, now=effective_now)
    if (
        user is None
        or live_session is None
        or user.user_type not in (UserRole.REGULAR.value, UserRole.SYSTEM.value)
    ):
        _release_reserved_attempt(session, user_id, request_id, attempt_id, now=effective_now)
        return AllowanceSettlementResult(outcome="session_invalid", consumed=False)

    # Reevaluate independent eligibility (AC-71d): release reservation unconsumed if now eligible.
    config = load_entitlement_config(session)
    admin_exempt = user.user_type == UserRole.SYSTEM.value
    qualifying_count = count_qualifying_uploads(session, user_id)
    contribution_eligible = qualifying_count >= config.min_required_tracks
    grace_valid, _ = _extract_active_grace(live_session, now=effective_now)

    if admin_exempt or contribution_eligible or grace_valid:
        _release_reserved_attempt(session, user_id, request_id, attempt_id, now=effective_now)
        return AllowanceSettlementResult(
            outcome="released_independent_eligibility",
            consumed=False,
        )

    # Atomic ownership-verified settlement with replay payload (diagnostics stripped).
    sanitized_payload = _sanitize_replay_payload(response_payload)
    replay_expires_at = effective_now + timedelta(seconds=validated_window)

    result = cast(
        CursorResult[Any],
        session.execute(
            update(RouteUsage)
            .where(
                RouteUsage.user_id == user_id,
                RouteUsage.request_id == request_id,
                RouteUsage.attempt_id == attempt_id,
                RouteUsage.state == ReservationState.RESERVED.value,
                RouteUsage.expires_at.is_not(None),
                RouteUsage.expires_at > effective_now,
            )
            .values(
                state=ReservationState.CONSUMED.value,
                response_json=sanitized_payload,
                replay_expires_at=replay_expires_at,
                settled_at=effective_now,
            )
        ),
    )

    if int(result.rowcount or 0) == 1:
        return AllowanceSettlementResult(
            outcome="consumed",
            consumed=True,
            replay_expires_at=replay_expires_at,
        )

    return AllowanceSettlementResult(outcome="reservation_expired", consumed=False)


def release_free_allowance_in_session(
    session: Session,
    user_id: int,
    request_id: UUID,
    attempt_id: UUID,
    *,
    now: datetime | None = None,
) -> bool:
    """Release an owned ``RESERVED`` allowance slot after route failure or cancellation."""
    effective_now = _normalize_now(now)
    return _release_reserved_attempt(session, user_id, request_id, attempt_id, now=effective_now)


class RouteEntitlementService:
    """Production ``EligibilityService`` implementation backed by SQLAlchemy sessions."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock

    def evaluate(
        self,
        user_id: int,
        *,
        session_id: UUID | None = None,
        now: datetime | None = None,
    ) -> EligibilityDecision:
        """Evaluate current route-creation eligibility and contribution level."""
        effective_now = _normalize_now(now, self._clock)
        with self._session_factory() as session:
            return evaluate_entitlement(
                session,
                user_id,
                session_id=session_id,
                now=effective_now,
            )

    def reserve_free_allowance(
        self,
        user_id: int,
        request_id: UUID,
        coord_fingerprint: str,
        *,
        ttl_seconds: int,
        session_id: UUID | None = None,
        now: datetime | None = None,
    ) -> AllowanceReservationResult:
        """Execute Tx1 replay/eligibility check and owned reservation claim if needed."""
        effective_now = _normalize_now(now, self._clock)
        with self._session_factory() as session, session.begin():
            return reserve_free_allowance_in_session(
                session,
                user_id,
                request_id,
                coord_fingerprint,
                ttl_seconds=ttl_seconds,
                session_id=session_id,
                now=effective_now,
            )

    def settle_free_allowance(
        self,
        user_id: int,
        request_id: UUID,
        attempt_id: UUID,
        response_payload: Mapping[str, Any],
        *,
        session_id: UUID,
        replay_window_seconds: int,
        now: datetime | None = None,
    ) -> AllowanceSettlementResult:
        """Execute Tx2 in-flight reevaluation and ownership-verified settlement."""
        effective_now = _normalize_now(now, self._clock)
        with self._session_factory() as session, session.begin():
            return settle_free_allowance_in_session(
                session,
                user_id,
                request_id,
                attempt_id,
                response_payload,
                session_id=session_id,
                replay_window_seconds=replay_window_seconds,
                now=effective_now,
            )

    def release_free_allowance(
        self,
        user_id: int,
        request_id: UUID,
        attempt_id: UUID,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Release an owned RESERVED allowance slot after route calculation failure."""
        effective_now = _normalize_now(now, self._clock)
        with self._session_factory() as session, session.begin():
            return release_free_allowance_in_session(
                session,
                user_id,
                request_id,
                attempt_id,
                now=effective_now,
            )

    def apply_rejection_grace(
        self,
        user_id: int,
        *,
        rejected_upload_id: UUID,
        now: datetime | None = None,
    ) -> GraceApplicationResult:
        """Grant bounded grace to currently eligible active sessions on business rejection."""
        effective_now = _normalize_now(now, self._clock)
        with self._session_factory() as session, session.begin():
            return apply_rejection_grace_in_session(
                session,
                user_id,
                rejected_upload_id=rejected_upload_id,
                now=effective_now,
            )

    def verify_live_session(
        self,
        user_id: int,
        session_id: UUID,
        *,
        now: datetime | None = None,
    ) -> ErrorCode | None:
        """Verify live session status for non-allowance routes before transmitting HTTP 200."""
        effective_now = _normalize_now(now, self._clock)
        with self._session_factory() as session:
            return verify_live_session_in_session(
                session,
                user_id,
                session_id,
                now=effective_now,
            )


__all__ = [
    "EntitlementConfigValues",
    "RouteEntitlementService",
    "apply_rejection_grace_in_session",
    "compute_coord_fingerprint",
    "count_qualifying_uploads",
    "decision_to_entitlement_response",
    "evaluate_entitlement",
    "load_entitlement_config",
    "release_free_allowance_in_session",
    "reserve_free_allowance_in_session",
    "settle_free_allowance_in_session",
    "verify_live_session_in_session",
]
