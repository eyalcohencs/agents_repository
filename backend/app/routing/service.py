"""Hybrid routing service orchestrating entitlement, snapshot graph reads, and providers (T-016).

Implements ARCHITECTURE.md §4.7, §4.10, §4.18 and SPEC AC-24..AC-30, AC-62, AC-71..AC-72,
AC-78, AC-81..AC-83, AC-93:
- Structured around the reusable two-point ``calculate_leg(origin, destination)`` helper
  (anticipating future multi-waypoint composition without adding multi-waypoint or
  difficulty-weighted routing in the MVP).
- Executes Tx1 (``reserve_free_allowance``) -> short ``REPEATABLE READ READ ONLY`` snapshot ->
  external ``RoutingProvider`` calls with **zero open DB transaction** -> continuity
  verification -> Tx2 (``settle_free_allowance`` / ``release_free_allowance`` or live-session
  verification via ``verify_live_session_in_session`` for ``non_allowance``).
- Enforces strict admin-only RBAC on ``diagnostics`` and strips ``diagnostics=None`` from
  all stored/replayed ``response_json`` payloads.
- Returns zero partial routes on any failure and zero uploader/author PII in responses.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy.orm import Session

from app.contracts.common import (
    CoordinateSchema,
    DifficultyLevel,
    EntitlementDenialReason,
    ErrorCode,
    UserRole,
)
from app.contracts.protocols import EligibilityService
from app.contracts.schemas import (
    RouteCreateRequest,
    RouteCreateResponse,
    RouteDiagnosticsSchema,
    RouteSegmentSchema,
)
from app.core.errors import AppError
from app.eligibility.config import EligibilitySettings, get_eligibility_settings
from app.eligibility.service import (
    RouteEntitlementService,
    compute_coord_fingerprint,
    verify_live_session_in_session,
)
from app.integrations.routing.graph_router import verify_route_continuity
from app.integrations.routing.models import (
    Coordinate,
    ExternalRouteResult,
    HybridRouteResult,
    RouteBranch,
    RouteContinuityError,
    RouteSegment,
    RoutingConfig,
    RoutingProviderError,
    geodesic_distance_m,
)
from app.integrations.routing.protocol import RoutingProvider
from app.routing.graph import (
    LOCKED_ROUTING_ALGORITHM,
    GraphSnapshot,
    read_graph_snapshot,
)

logger = logging.getLogger(__name__)

_DEFAULT_ROUTING_CONFIG = RoutingConfig(algorithm=LOCKED_ROUTING_ALGORITHM)


def _external_result_to_segment(
    result: ExternalRouteResult,
    *,
    section_name: str,
) -> RouteSegment:
    if len(result.points) < 2:
        raise RoutingProviderError(
            code="EMPTY_GEOMETRY",
            status_code=None,
            retryable=False,
            message=(
                f"External routing provider {result.provider!r} returned fewer than 2 points "
                f"for {section_name} section."
            ),
            provider=result.provider,
        )
    return RouteSegment(
        source="external",
        points=result.points,
        edge_id=None,
        provider_profile=result.profile,
        avg_difficulty=None,
        display_level=None,
    )


def _call_provider_section(
    provider: RoutingProvider,
    origin: Coordinate,
    destination: Coordinate,
    *,
    profile: str,
    section_name: str,
) -> tuple[RouteSegment, float]:
    started = time.perf_counter()
    result = provider.route(origin, destination, profile=profile)
    wall_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    reported_ms = result.latency_ms
    latency_ms = (
        float(reported_ms)
        if math.isfinite(reported_ms) and reported_ms >= 0.0
        else wall_ms
    )
    segment = _external_result_to_segment(result, section_name=section_name)
    return segment, latency_ms


def _assemble_leg_from_snapshot(
    snapshot: GraphSnapshot,
    provider: RoutingProvider,
    origin: Coordinate,
    destination: Coordinate,
    *,
    config: RoutingConfig,
) -> HybridRouteResult:
    """Assemble and continuity-verify one two-point hybrid leg with zero open DB tx."""
    entry_node = snapshot.entry_node
    exit_node = snapshot.exit_node
    network_path = snapshot.network_path

    labeled_segments: list[tuple[str, RouteSegment]] = []
    external_latency_ms = 0.0
    branch: RouteBranch

    if entry_node is None:
        branch = "no_entry_fallback"
        fallback_seg, elapsed_ms = _call_provider_section(
            provider,
            origin,
            destination,
            profile=config.fallback_profile,
            section_name="fallback",
        )
        external_latency_ms += elapsed_ms
        labeled_segments.append(("fallback", fallback_seg))
    elif exit_node is None:
        branch = "entry_no_exit_fallback"
        access_seg, access_ms = _call_provider_section(
            provider,
            origin,
            entry_node.coord,
            profile=config.access_profile,
            section_name="access",
        )
        external_latency_ms += access_ms
        fallback_seg, fallback_ms = _call_provider_section(
            provider,
            entry_node.coord,
            destination,
            profile=config.fallback_profile,
            section_name="fallback",
        )
        external_latency_ms += fallback_ms
        labeled_segments.append(("access", access_seg))
        labeled_segments.append(("fallback", fallback_seg))
    elif entry_node.node_id == exit_node.node_id:
        branch = "entry_equals_exit"
        access_seg, access_ms = _call_provider_section(
            provider,
            origin,
            entry_node.coord,
            profile=config.access_profile,
            section_name="access",
        )
        external_latency_ms += access_ms
        exit_seg, exit_ms = _call_provider_section(
            provider,
            exit_node.coord,
            destination,
            profile=config.access_profile,
            section_name="exit",
        )
        external_latency_ms += exit_ms
        labeled_segments.append(("access", access_seg))
        labeled_segments.append(("exit", exit_seg))
    elif network_path is None or not network_path.segments:
        branch = "disconnected"
        access_seg, access_ms = _call_provider_section(
            provider,
            origin,
            entry_node.coord,
            profile=config.access_profile,
            section_name="access",
        )
        external_latency_ms += access_ms
        connector_seg, connector_ms = _call_provider_section(
            provider,
            entry_node.coord,
            exit_node.coord,
            profile=config.access_profile,
            section_name="connector",
        )
        external_latency_ms += connector_ms
        exit_seg, exit_ms = _call_provider_section(
            provider,
            exit_node.coord,
            destination,
            profile=config.access_profile,
            section_name="exit",
        )
        external_latency_ms += exit_ms
        labeled_segments.append(("access", access_seg))
        labeled_segments.append(("connector", connector_seg))
        labeled_segments.append(("exit", exit_seg))
    else:
        branch = "connected"
        access_seg, access_ms = _call_provider_section(
            provider,
            origin,
            entry_node.coord,
            profile=config.access_profile,
            section_name="access",
        )
        external_latency_ms += access_ms
        exit_seg, exit_ms = _call_provider_section(
            provider,
            exit_node.coord,
            destination,
            profile=config.access_profile,
            section_name="exit",
        )
        external_latency_ms += exit_ms
        labeled_segments.append(("access", access_seg))
        for idx, net_seg in enumerate(network_path.segments):
            labeled_segments.append((f"network[{idx}]", net_seg))
        labeled_segments.append(("exit", exit_seg))

    continuity_gaps_m = verify_route_continuity(
        labeled_segments,
        tolerance_m=config.continuity_tolerance_m,
    )
    segments = tuple(seg for _, seg in labeled_segments)
    endpoint_snap_gaps_m = (
        geodesic_distance_m(origin, segments[0].points[0]),
        geodesic_distance_m(destination, segments[-1].points[-1]),
    )

    return HybridRouteResult(
        origin=origin,
        destination=destination,
        branch=branch,
        segments=segments,
        entry_node=entry_node,
        exit_node=exit_node,
        cost_mode=config.cost_mode,
        algorithm=LOCKED_ROUTING_ALGORITHM,
        graph_revision=snapshot.graph_revision,
        internal_query_ms=snapshot.internal_query_ms,
        external_latency_ms=external_latency_ms,
        continuity_gaps_m=continuity_gaps_m,
        endpoint_snap_gaps_m=endpoint_snap_gaps_m,
    )


def calculate_leg(
    origin: Coordinate,
    destination: Coordinate,
    *,
    session_factory: Callable[[], Session],
    provider: RoutingProvider,
    config: RoutingConfig = _DEFAULT_ROUTING_CONFIG,
    statement_timeout_ms: int | None = None,
) -> HybridRouteResult:
    """Reusable two-point hybrid leg calculator (ARCH §4.7).

    Reads the trail graph in a single short ``REPEATABLE READ READ ONLY`` snapshot,
    closes the DB transaction/connection completely, calls ``provider`` for external
    sections across all 5 hybrid branches, and verifies full route continuity.
    """
    snapshot = read_graph_snapshot(
        session_factory,
        origin,
        destination,
        config=config,
        statement_timeout_ms=statement_timeout_ms,
    )
    return _assemble_leg_from_snapshot(
        snapshot,
        provider,
        origin,
        destination,
        config=config,
    )


def _map_routing_provider_error(exc: RoutingProviderError) -> AppError:
    """Map external routing provider errors to safe API error envelopes (AC-29)."""
    if exc.status_code == 429 or exc.code == "RATE_LIMITED":
        return AppError(
            status_code=429,
            code=ErrorCode.ROUTING_PROVIDER_QUOTA.value,
            message="External routing service quota exceeded. Please try again later.",
        )
    return AppError(
        status_code=503,
        code=ErrorCode.ROUTING_PROVIDER_ERROR.value,
        message="External routing service is temporarily unavailable. Please try again later.",
    )


def _map_session_error(error_code: ErrorCode | None) -> AppError:
    """Map mid-calculation live-session failures to exact auth error codes (AC-70/71)."""
    if error_code == ErrorCode.SESSION_REVOKED:
        return AppError(
            status_code=401,
            code=ErrorCode.SESSION_REVOKED.value,
            message="Session has been revoked.",
        )
    if error_code == ErrorCode.SESSION_EXPIRED:
        return AppError(
            status_code=401,
            code=ErrorCode.SESSION_EXPIRED.value,
            message="Session has expired.",
        )
    if error_code == ErrorCode.ACCOUNT_INACTIVE:
        return AppError(
            status_code=403,
            code=ErrorCode.ACCOUNT_INACTIVE.value,
            message="Account is inactive.",
        )
    if error_code == ErrorCode.FORBIDDEN:
        return AppError(
            status_code=403,
            code=ErrorCode.FORBIDDEN.value,
            message="Access forbidden.",
        )
    return AppError(
        status_code=401,
        code=ErrorCode.UNAUTHORIZED.value,
        message="Authentication required.",
    )


def _segment_to_schema(segment: RouteSegment) -> RouteSegmentSchema:
    display_level: DifficultyLevel | None = (
        cast(DifficultyLevel, segment.display_level)
        if segment.display_level is not None
        else None
    )
    return RouteSegmentSchema(
        source=segment.source,
        points=[CoordinateSchema.from_coordinate(pt) for pt in segment.points],
        edge_id=segment.edge_id,
        provider_profile=segment.provider_profile,
        avg_difficulty=segment.avg_difficulty,
        display_level=display_level,
    )


def _build_diagnostics(leg_result: HybridRouteResult) -> RouteDiagnosticsSchema:
    return RouteDiagnosticsSchema(
        branch=leg_result.branch,
        algorithm=leg_result.algorithm,
        cost_mode=leg_result.cost_mode,
        entry_node_id=leg_result.entry_node.node_id if leg_result.entry_node is not None else None,
        exit_node_id=leg_result.exit_node.node_id if leg_result.exit_node is not None else None,
        entry_distance_m=(
            leg_result.entry_node.distance_m if leg_result.entry_node is not None else None
        ),
        exit_distance_m=(
            leg_result.exit_node.distance_m if leg_result.exit_node is not None else None
        ),
        graph_revision=leg_result.graph_revision,
        internal_query_ms=leg_result.internal_query_ms,
        external_latency_ms=leg_result.external_latency_ms,
    )


def _build_replayed_response(
    request_id: UUID,
    replayed_payload: Mapping[str, Any] | None,
) -> RouteCreateResponse:
    if replayed_payload is None:
        raise AppError(
            status_code=409,
            code=ErrorCode.REQUEST_ID_EXPIRED.value,
            message=(
                "Previous route request replay payload is no longer available. "
                "Please start a new route calculation."
            ),
        )
    sanitized = dict(replayed_payload)
    sanitized["request_id"] = request_id
    sanitized["replayed"] = True
    sanitized["diagnostics"] = None
    return RouteCreateResponse.model_validate(sanitized)


class HybridRoutingService:
    """Production hybrid routing service backing ``POST /api/routes`` (T-016)."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        provider: RoutingProvider,
        *,
        eligibility_service: EligibilityService | None = None,
        config: RoutingConfig | None = None,
        eligibility_settings: EligibilitySettings | None = None,
        statement_timeout_ms: int | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        resolved_config = config if config is not None else _DEFAULT_ROUTING_CONFIG
        if resolved_config.algorithm != LOCKED_ROUTING_ALGORITHM:
            raise ValueError(
                f"Unsupported routing algorithm {resolved_config.algorithm!r}: "
                f"production routing is locked to {LOCKED_ROUTING_ALGORITHM!r} per T-007."
            )
        self._session_factory = session_factory
        self._provider = provider
        self._config = resolved_config
        self._eligibility_settings = (
            eligibility_settings
            if eligibility_settings is not None
            else get_eligibility_settings()
        )
        self._statement_timeout_ms = statement_timeout_ms
        self._clock = clock
        self._eligibility_service: EligibilityService = (
            eligibility_service
            if eligibility_service is not None
            else RouteEntitlementService(session_factory, clock=clock)
        )

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(UTC)

    def calculate_leg(
        self,
        origin: Coordinate,
        destination: Coordinate,
    ) -> HybridRouteResult:
        """Calculate one continuity-verified two-point hybrid leg."""
        return calculate_leg(
            origin,
            destination,
            session_factory=self._session_factory,
            provider=self._provider,
            config=self._config,
            statement_timeout_ms=self._statement_timeout_ms,
        )

    def _safe_release_reservation(
        self,
        user_id: int,
        request_id: UUID,
        attempt_id: UUID | None,
    ) -> None:
        if attempt_id is None:
            return
        try:
            self._eligibility_service.release_free_allowance(
                user_id,
                request_id,
                attempt_id,
            )
        except Exception:
            logger.exception(
                "Failed to release free-allowance reservation after routing error",
                extra={
                    "user_id": user_id,
                    "request_id": str(request_id),
                    "attempt_id": str(attempt_id),
                },
            )

    def _verify_live_session(self, user_id: int, session_id: UUID) -> ErrorCode | None:
        if not isinstance(self._eligibility_service, RouteEntitlementService):
            custom_verifier = getattr(self._eligibility_service, "verify_live_session", None)
            if callable(custom_verifier):
                return cast(ErrorCode | None, custom_verifier(user_id, session_id))
        with self._session_factory() as session:
            return verify_live_session_in_session(
                session,
                user_id,
                session_id,
                now=self._now(),
            )

    def create_route(
        self,
        *,
        user_id: int,
        user_role: str,
        session_id: UUID,
        request: RouteCreateRequest,
    ) -> RouteCreateResponse:
        """Orchestrate Tx1 entitlement/reservation, hybrid routing, and Tx2 settlement."""
        coord_fingerprint = compute_coord_fingerprint(
            request.start_lat,
            request.start_lng,
            request.end_lat,
            request.end_lng,
        )

        # Enforce server-side system-role RBAC before honoring include_diagnostics=True.
        want_diagnostics = bool(
            request.include_diagnostics and user_role == UserRole.SYSTEM.value
        )

        # Tx1: Uniform request_id conflict check, replay check, eligibility, or reservation.
        reservation = self._eligibility_service.reserve_free_allowance(
            user_id,
            request.request_id,
            coord_fingerprint,
            ttl_seconds=self._eligibility_settings.route_reservation_ttl_s,
            session_id=session_id,
        )

        if reservation.outcome == "conflict":
            raise AppError(
                status_code=422,
                code=ErrorCode.REQUEST_ID_CONFLICT.value,
                message="Request ID was already used with different route coordinates.",
            )

        if reservation.outcome == "replayed":
            return _build_replayed_response(request.request_id, reservation.replayed_response)

        if reservation.outcome == "expired":
            raise AppError(
                status_code=409,
                code=ErrorCode.REQUEST_ID_EXPIRED.value,
                message=(
                    "Previous route request replay window has expired. "
                    "Please start a new route calculation."
                ),
            )

        if reservation.outcome == "in_flight":
            raise AppError(
                status_code=409,
                code=ErrorCode.REQUEST_IN_FLIGHT.value,
                message="A route calculation with this request ID is already in progress.",
            )

        if reservation.outcome == "denied":
            if reservation.denial_reason == EntitlementDenialReason.ACCOUNT_INACTIVE:
                raise AppError(
                    status_code=403,
                    code=ErrorCode.ACCOUNT_INACTIVE.value,
                    message="Account is inactive.",
                )
            reason = reservation.denial_reason or EntitlementDenialReason.BELOW_THRESHOLD
            raise AppError(
                status_code=403,
                code=ErrorCode.ROUTE_NOT_ALLOWED.value,
                message="Route creation is not currently permitted for this account.",
                details={"reason": reason.value},
            )

        reserved_attempt_id: UUID | None = None
        if reservation.outcome == "reserved":
            if reservation.attempt_id is None:
                raise AppError(
                    status_code=500,
                    code=ErrorCode.INTERNAL_ERROR.value,
                    message="An unexpected internal error occurred.",
                )
            reserved_attempt_id = reservation.attempt_id
        elif reservation.outcome != "non_allowance":
            raise AppError(
                status_code=500,
                code=ErrorCode.INTERNAL_ERROR.value,
                message="An unexpected internal error occurred.",
            )

        # Snapshot read (short REPEATABLE READ READ ONLY) + external calls (zero open DB tx).
        origin = Coordinate(lat=request.start_lat, lng=request.start_lng)
        destination = Coordinate(lat=request.end_lat, lng=request.end_lng)
        try:
            leg_result = self.calculate_leg(origin, destination)
        except RoutingProviderError as exc:
            self._safe_release_reservation(user_id, request.request_id, reserved_attempt_id)
            raise _map_routing_provider_error(exc) from None
        except RouteContinuityError:
            self._safe_release_reservation(user_id, request.request_id, reserved_attempt_id)
            raise AppError(
                status_code=503,
                code=ErrorCode.ROUTE_CONTINUITY_FAILED.value,
                message="Could not assemble a continuous route between the selected points.",
            ) from None
        except Exception:
            self._safe_release_reservation(user_id, request.request_id, reserved_attempt_id)
            raise

        segment_schemas = [_segment_to_schema(seg) for seg in leg_result.segments]
        diagnostics = _build_diagnostics(leg_result) if want_diagnostics else None

        # Always persist diagnostics=None in temporary technical replay payloads (RBAC).
        replay_response = RouteCreateResponse(
            request_id=request.request_id,
            segments=segment_schemas,
            replayed=False,
            diagnostics=None,
        )
        replay_payload = replay_response.model_dump(mode="json")

        response = RouteCreateResponse(
            request_id=request.request_id,
            segments=segment_schemas,
            replayed=False,
            diagnostics=diagnostics,
        )

        # Tx2: Ownership-verified settlement for reserved free allowance, or live session check.
        if reserved_attempt_id is not None:
            settlement = self._eligibility_service.settle_free_allowance(
                user_id,
                request.request_id,
                reserved_attempt_id,
                replay_payload,
                session_id=session_id,
                replay_window_seconds=self._eligibility_settings.route_replay_window_s,
            )
            if settlement.outcome in ("consumed", "released_independent_eligibility"):
                return response
            if settlement.outcome == "session_invalid":
                session_error = self._verify_live_session(user_id=user_id, session_id=session_id)
                raise _map_session_error(session_error)
            if settlement.outcome == "reservation_expired":
                raise AppError(
                    status_code=409,
                    code=ErrorCode.RESERVATION_EXPIRED.value,
                    message=(
                        "Free route reservation expired before completion. "
                        "Please start a new route calculation."
                    ),
                )
            raise AppError(
                status_code=500,
                code=ErrorCode.INTERNAL_ERROR.value,
                message="An unexpected internal error occurred.",
            )

        # Non-allowance path: verify session was not revoked/expired/deactivated mid-calculation.
        session_error = self._verify_live_session(user_id=user_id, session_id=session_id)
        if session_error is not None:
            raise _map_session_error(session_error)

        return response


__all__ = [
    "HybridRoutingService",
    "calculate_leg",
]
