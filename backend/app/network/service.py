"""Validated viewport trail network query service (T-017, ARCH §4.12).

Implements SPEC AC-74, AC-87, AC-88, AC-93:
- Validates ``bbox`` format, finite coordinate ranges, ordering, and max span/area
  (``422 VIEWPORT_TOO_LARGE``) strictly **independently of client ``zoom``**.
- When ``zoom < core_settings.network_layer_min_zoom``, returns an empty edge list
  (``truncated=False``) with the current ``graph_revision`` without scanning ``edges``.
- Executes viewport queries inside a fresh ``REPEATABLE READ READ ONLY`` transaction with
  ``set_local_statement_timeout`` using the indexed ``ix_edges_geom`` GiST filter
  (``&&`` + ``ST_Intersects``), deterministic ``ORDER BY e.id ASC LIMIT max_edges + 1``,
  and safe ``57014`` -> ``503 SERVICE_UNAVAILABLE`` error mapping.
- Queries zero uploader or rating-author PII.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.contracts.common import CoordinateSchema, DifficultyLevel, ErrorCode
from app.contracts.schemas import NetworkEdgeSchema, NetworkEdgesViewportResponse
from app.core.errors import AppError
from app.core.rate_limit import set_local_statement_timeout
from app.ingestion.sql import extract_pg_sqlstate
from app.network.config import NetworkSettings, get_network_settings

PG_SQLSTATE_QUERY_CANCELED = "57014"
_FLOAT_EPSILON = 1e-9

SQL_SELECT_GRAPH_REVISION = """
SELECT revision
FROM graph_metadata
WHERE id = 1
"""

SQL_SELECT_VIEWPORT_EDGES = """
SELECT
    e.id AS edge_id,
    e.length_m,
    ed.avg_difficulty,
    ed.display_level,
    ed.report_count,
    ns.ele AS source_ele,
    nt.ele AS target_ele,
    ST_AsGeoJSON(e.geom) AS geom_geojson
FROM edges e
JOIN edge_difficulty ed ON ed.edge_id = e.id
JOIN nodes ns ON ns.id = e.source
JOIN nodes nt ON nt.id = e.target
WHERE e.geom && ST_MakeEnvelope(:min_lng, :min_lat, :max_lng, :max_lat, 4326)
  AND ST_Intersects(
      e.geom,
      ST_MakeEnvelope(:min_lng, :min_lat, :max_lng, :max_lat, 4326)
  )
ORDER BY e.id ASC
LIMIT :limit_plus_one
"""


@dataclass(frozen=True, slots=True)
class BoundingBox:
    """Validated WGS84 geographic bounding box ``(min_lng, min_lat, max_lng, max_lat)``."""

    min_lng: float
    min_lat: float
    max_lng: float
    max_lat: float

    @property
    def lng_span(self) -> float:
        return self.max_lng - self.min_lng

    @property
    def lat_span(self) -> float:
        return self.max_lat - self.min_lat

    @property
    def area_deg2(self) -> float:
        return self.lng_span * self.lat_span


def parse_and_validate_bbox(
    raw_bbox: str,
    *,
    max_span_deg: float,
    max_area_deg2: float,
) -> BoundingBox:
    """Parse ``min_lng,min_lat,max_lng,max_lat`` and enforce coordinate & size limits.

    Validation order (independent of client ``zoom``):
    1. Exact 4 finite numeric coordinates within ``[-180, 180]`` / ``[-90, 90]`` with
       ``min_lng < max_lng`` and ``min_lat < max_lat`` -> ``422 VALIDATION_ERROR``.
    2. ``lng_span <= max_span_deg``, ``lat_span <= max_span_deg``, and
       ``lng_span * lat_span <= max_area_deg2`` -> ``422 VIEWPORT_TOO_LARGE``.
    """
    if not isinstance(raw_bbox, str):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="bbox must be formatted as min_lng,min_lat,max_lng,max_lat.",
        )

    parts = [part.strip() for part in raw_bbox.split(",")]
    if len(parts) != 4 or any(not part for part in parts):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="bbox must contain exactly four comma-separated numbers: "
            "min_lng,min_lat,max_lng,max_lat.",
        )

    try:
        min_lng, min_lat, max_lng, max_lat = (float(part) for part in parts)
    except ValueError as exc:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="bbox coordinates must be valid finite numbers.",
        ) from exc

    if not all(math.isfinite(val) for val in (min_lng, min_lat, max_lng, max_lat)):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="bbox coordinates must be finite numbers.",
        )

    if not (-180.0 <= min_lng <= 180.0 and -180.0 <= max_lng <= 180.0):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="bbox longitudes must be within [-180, 180].",
        )

    if not (-90.0 <= min_lat <= 90.0 and -90.0 <= max_lat <= 90.0):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="bbox latitudes must be within [-90, 90].",
        )

    if min_lng >= max_lng or min_lat >= max_lat:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="bbox must satisfy min_lng < max_lng and min_lat < max_lat.",
        )

    bbox = BoundingBox(
        min_lng=min_lng,
        min_lat=min_lat,
        max_lng=max_lng,
        max_lat=max_lat,
    )

    if (
        bbox.lng_span > max_span_deg + _FLOAT_EPSILON
        or bbox.lat_span > max_span_deg + _FLOAT_EPSILON
        or bbox.area_deg2 > max_area_deg2 + _FLOAT_EPSILON
    ):
        raise AppError(
            status_code=422,
            code=ErrorCode.VIEWPORT_TOO_LARGE.value,
            message="Requested map viewport is too large. Please zoom in.",
            details={
                "max_bbox_span_deg": max_span_deg,
                "max_bbox_area_deg2": max_area_deg2,
            },
        )

    return bbox


def _finite_float_or_none(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if math.isfinite(value) else None
    return None


def _derive_display_level(avg_difficulty: float) -> DifficultyLevel:
    if avg_difficulty < 1.5:
        return 1
    if avg_difficulty < 2.5:
        return 2
    return 3


def _parse_edge_points(
    raw_geojson: object,
    *,
    edge_id: int,
    source_ele: float | None,
    target_ele: float | None,
) -> list[CoordinateSchema]:
    if not isinstance(raw_geojson, str):
        raise RuntimeError(f"Missing geometry for edge_id={edge_id}.")
    geom_obj = json.loads(raw_geojson)
    raw_coords = geom_obj.get("coordinates") if isinstance(geom_obj, dict) else None
    if not isinstance(raw_coords, list) or len(raw_coords) < 2:
        raise RuntimeError(f"Degenerate LineString geometry for edge_id={edge_id}.")

    last_idx = len(raw_coords) - 1
    points: list[CoordinateSchema] = []
    for idx, coord in enumerate(raw_coords):
        if not isinstance(coord, (list, tuple)) or len(coord) < 2:
            raise RuntimeError(f"Malformed coordinate in geometry for edge_id={edge_id}.")
        lng = float(coord[0])
        lat = float(coord[1])
        if idx == 0:
            ele = source_ele
        elif idx == last_idx:
            ele = target_ele
        elif len(coord) >= 3:
            ele = _finite_float_or_none(coord[2])
        else:
            ele = None
        points.append(CoordinateSchema(lat=lat, lng=lng, ele=ele))
    return points


class NetworkViewportService:
    """Service serving validated, snapshot-consistent viewport network edges."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        min_zoom: int = 12,
        network_settings: NetworkSettings | None = None,
    ) -> None:
        if isinstance(min_zoom, bool) or not isinstance(min_zoom, int) or not (1 <= min_zoom <= 22):
            raise ValueError("min_zoom must be an integer between 1 and 22.")
        self._session_factory = session_factory
        self._min_zoom = min_zoom
        self._network_settings = (
            network_settings if network_settings is not None else get_network_settings()
        )

    def get_edges_in_viewport(
        self,
        *,
        raw_bbox: str,
        zoom: int,
    ) -> NetworkEdgesViewportResponse:
        """Validate viewport bbox/zoom and return ACTIVE selectable edges in one snapshot."""
        if isinstance(zoom, bool) or not isinstance(zoom, int) or not (1 <= zoom <= 22):
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message="zoom must be an integer between 1 and 22.",
            )

        # Always validate bbox coordinates and max span/area BEFORE checking zoom (AC-87).
        bbox = parse_and_validate_bbox(
            raw_bbox,
            max_span_deg=self._network_settings.network_layer_max_bbox_span_deg,
            max_area_deg2=self._network_settings.network_layer_max_bbox_area_deg2,
        )
        max_edges = self._network_settings.network_layer_max_edges

        try:
            with self._session_factory() as session, session.begin():
                session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                )
                set_local_statement_timeout(
                    session,
                    timeout_ms=self._network_settings.network_query_statement_timeout_ms,
                )

                rev_row = session.execute(text(SQL_SELECT_GRAPH_REVISION)).first()
                if rev_row is None:
                    raise RuntimeError("graph_metadata row (id=1) is missing.")
                graph_revision = int(rev_row[0])

                if zoom < self._min_zoom:
                    return NetworkEdgesViewportResponse(
                        edges=[],
                        truncated=False,
                        graph_revision=graph_revision,
                    )

                rows = (
                    session.execute(
                        text(SQL_SELECT_VIEWPORT_EDGES),
                        {
                            "min_lng": bbox.min_lng,
                            "min_lat": bbox.min_lat,
                            "max_lng": bbox.max_lng,
                            "max_lat": bbox.max_lat,
                            "limit_plus_one": max_edges + 1,
                        },
                    )
                    .mappings()
                    .all()
                )
        except AppError:
            raise
        except Exception as exc:
            if extract_pg_sqlstate(exc) == PG_SQLSTATE_QUERY_CANCELED:
                raise AppError(
                    status_code=503,
                    code=ErrorCode.SERVICE_UNAVAILABLE.value,
                    message="Network viewport query timed out. Please zoom in and try again.",
                ) from exc
            raise

        truncated = len(rows) > max_edges
        selected_rows = rows[:max_edges]

        edges: list[NetworkEdgeSchema] = []
        for row in selected_rows:
            edge_id = int(row["edge_id"])
            avg_difficulty = float(row["avg_difficulty"])
            raw_display = row["display_level"]
            if (
                not isinstance(raw_display, bool)
                and isinstance(raw_display, int)
                and raw_display in (1, 2, 3)
            ):
                display_level = cast(DifficultyLevel, raw_display)
            else:
                display_level = _derive_display_level(avg_difficulty)

            points = _parse_edge_points(
                row["geom_geojson"],
                edge_id=edge_id,
                source_ele=_finite_float_or_none(row["source_ele"]),
                target_ele=_finite_float_or_none(row["target_ele"]),
            )
            edges.append(
                NetworkEdgeSchema(
                    edge_id=edge_id,
                    points=points,
                    length_m=float(row["length_m"]),
                    avg_difficulty=avg_difficulty,
                    display_level=display_level,
                    report_count=int(row["report_count"]),
                )
            )

        return NetworkEdgesViewportResponse(
            edges=edges,
            truncated=truncated,
            graph_revision=graph_revision,
        )


__all__ = [
    "BoundingBox",
    "NetworkViewportService",
    "PG_SQLSTATE_QUERY_CANCELED",
    "SQL_SELECT_GRAPH_REVISION",
    "SQL_SELECT_VIEWPORT_EDGES",
    "parse_and_validate_bbox",
]
