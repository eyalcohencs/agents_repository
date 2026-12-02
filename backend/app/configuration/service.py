"""FR-022 runtime configuration read/update service (T-018, AC-46..47, AC-77).

Persists the five canonical ``app_config`` keys as raw JSONB scalar numbers
(``int`` / ``float``) matching ``0002_production_schema.py`` and both downstream
loaders (``app.eligibility.service.load_entitlement_config`` and
``app.ingestion.config.load_snapping_config_from_db``).

Invariants:
- Queries strictly ``WHERE key IN CANONICAL_APP_CONFIG_KEYS`` (zero secrets ever read).
- Atomic all-or-nothing upsert of all five keys in deterministic sorted key order.
- Never mutates existing ``sessions.grace_until``, ``route_usage``, graph tables
  (``edges`` / ``nodes``), or persisted ``uploads.ingestion_config_snapshot``.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.auth.dependencies import as_utc
from app.configuration.models import (
    CANONICAL_APP_CONFIG_KEYS,
    CONFIG_KEY_FREE_ROUTE_CREATIONS,
    CONFIG_KEY_MIN_REQUIRED_TRACKS,
    CONFIG_KEY_NODE_SNAP_RADIUS_M,
    CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
    CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS,
    DEFAULT_APP_CONFIG,
    AppConfig,
)
from app.contracts.schemas import AdminConfigResponse, AdminConfigUpdateRequest

_SORTED_CANONICAL_KEYS: tuple[str, ...] = tuple(sorted(CANONICAL_APP_CONFIG_KEYS))


def _coerce_int_value(raw: Any, default: int, *, minimum: int) -> int:
    """Coerce a raw JSONB scalar to a bounded integer, falling back to ``default``."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw if raw >= minimum else default
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        coerced = int(raw)
        return coerced if coerced >= minimum else default
    return default


def _coerce_float_value(
    raw: Any,
    default: float,
    *,
    minimum: float,
    strictly_greater: bool = False,
) -> float:
    """Coerce a raw JSONB scalar to a bounded finite float, falling back to ``default``."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        coerced = float(raw)
        if math.isfinite(coerced) and (
            coerced > minimum if strictly_greater else coerced >= minimum
        ):
            return coerced
    return default


def get_admin_config(db: Session) -> AdminConfigResponse:
    """Return the five editable FR-022 runtime settings with canonical defaults.

    Queries strictly ``CANONICAL_APP_CONFIG_KEYS`` from ``app_config`` so no
    non-canonical keys or environment secrets can ever be exposed.
    """
    rows = (
        db.execute(select(AppConfig).where(AppConfig.key.in_(_SORTED_CANONICAL_KEYS)))
        .scalars()
        .all()
    )
    rows_by_key: dict[str, AppConfig] = {row.key: row for row in rows}

    default_min_tracks = int(DEFAULT_APP_CONFIG[CONFIG_KEY_MIN_REQUIRED_TRACKS])
    default_free = int(DEFAULT_APP_CONFIG[CONFIG_KEY_FREE_ROUTE_CREATIONS])
    default_grace = float(DEFAULT_APP_CONFIG[CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS])
    default_simplification = float(
        DEFAULT_APP_CONFIG[CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M]
    )
    default_snap = float(DEFAULT_APP_CONFIG[CONFIG_KEY_NODE_SNAP_RADIUS_M])

    min_required_tracks = _coerce_int_value(
        rows_by_key[CONFIG_KEY_MIN_REQUIRED_TRACKS].value
        if CONFIG_KEY_MIN_REQUIRED_TRACKS in rows_by_key
        else None,
        default_min_tracks,
        minimum=1,
    )
    free_route_creations = _coerce_int_value(
        rows_by_key[CONFIG_KEY_FREE_ROUTE_CREATIONS].value
        if CONFIG_KEY_FREE_ROUTE_CREATIONS in rows_by_key
        else None,
        default_free,
        minimum=0,
    )
    rejected_track_grace_period_hours = _coerce_float_value(
        rows_by_key[CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS].value
        if CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS in rows_by_key
        else None,
        default_grace,
        minimum=0.0,
        strictly_greater=False,
    )
    point_simplification_distance_m = _coerce_float_value(
        rows_by_key[CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M].value
        if CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M in rows_by_key
        else None,
        default_simplification,
        minimum=0.0,
        strictly_greater=True,
    )
    node_snap_radius_m = _coerce_float_value(
        rows_by_key[CONFIG_KEY_NODE_SNAP_RADIUS_M].value
        if CONFIG_KEY_NODE_SNAP_RADIUS_M in rows_by_key
        else None,
        default_snap,
        minimum=0.0,
        strictly_greater=True,
    )

    updated_at: datetime | None = None
    updated_by: int | None = None
    if rows:
        latest = max(rows, key=lambda row: (as_utc(row.updated_at), row.key))
        updated_at = as_utc(latest.updated_at)
        updated_by = int(latest.updated_by) if latest.updated_by is not None else None

    return AdminConfigResponse(
        min_required_tracks=min_required_tracks,
        point_simplification_distance_m=point_simplification_distance_m,
        node_snap_radius_m=node_snap_radius_m,
        free_route_creations=free_route_creations,
        rejected_track_grace_period_hours=rejected_track_grace_period_hours,
        updated_at=updated_at,
        updated_by=updated_by,
    )


def update_admin_config(
    db: Session,
    payload: AdminConfigUpdateRequest,
    *,
    updated_by: int,
    now: datetime | None = None,
) -> AdminConfigResponse:
    """Atomically upsert all five canonical FR-022 settings inside the active transaction.

    Writes raw JSONB scalar numbers in deterministic sorted key order to prevent
    deadlocks under concurrent admin updates. Callers own transaction commit/rollback
    (rolling back all five writes if any error occurs).
    """
    effective_now = as_utc(now) if now is not None else datetime.now(UTC)

    # Raw JSONB scalar numbers matching 0002_production_schema.py and downstream loaders.
    scalar_values: dict[str, int | float] = {
        CONFIG_KEY_FREE_ROUTE_CREATIONS: int(payload.free_route_creations),
        CONFIG_KEY_MIN_REQUIRED_TRACKS: int(payload.min_required_tracks),
        CONFIG_KEY_NODE_SNAP_RADIUS_M: float(payload.node_snap_radius_m),
        CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M: float(payload.point_simplification_distance_m),
        CONFIG_KEY_REJECTED_TRACK_GRACE_PERIOD_HOURS: float(
            payload.rejected_track_grace_period_hours
        ),
    }

    for key in _SORTED_CANONICAL_KEYS:
        stmt = pg_insert(AppConfig).values(
            key=key,
            value=scalar_values[key],
            updated_by=int(updated_by),
            updated_at=effective_now,
        )
        upsert_stmt = stmt.on_conflict_do_update(
            index_elements=[AppConfig.key],
            set_={
                "value": stmt.excluded.value,
                "updated_by": stmt.excluded.updated_by,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        db.execute(upsert_stmt)

    db.flush()

    return AdminConfigResponse(
        min_required_tracks=int(payload.min_required_tracks),
        point_simplification_distance_m=float(payload.point_simplification_distance_m),
        node_snap_radius_m=float(payload.node_snap_radius_m),
        free_route_creations=int(payload.free_route_creations),
        rejected_track_grace_period_hours=float(payload.rejected_track_grace_period_hours),
        updated_at=effective_now,
        updated_by=int(updated_by),
    )


__all__ = [
    "get_admin_config",
    "update_admin_config",
]
