"""Admin directory and snapshot-consistent all-data GeoJSON services (T-018).

Implements ARCHITECTURE.md §4.13 and SPEC AC-39, AC-41..42, AC-86, AC-93:
- ``list_admin_users``: explicit non-sensitive column projection ordered by ``id ASC``
  (zero ``password_hash``, ``created_at``, or ``preferred_language`` exposure).
- ``fetch_admin_network_edges`` / ``fetch_admin_network_nodes``: single fresh
  ``REPEATABLE READ READ ONLY`` transaction reading ``graph_metadata.revision`` and
  ACTIVE trail geometry/difficulty inside ONE MVCC snapshot, paired with deterministic
  strong ETags, RFC 9110 ``If-None-Match`` revalidation, and bounded 600 s TTL caching.
- Zero uploader or rating-author PII is ever queried or serialized.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.admin.cache import (
    AdminNetworkCache,
    AdminNetworkCacheKey,
    AdminNetworkEndpoint,
    RepresentationParams,
    build_admin_network_etag,
    get_admin_network_cache,
    if_none_match_matches,
    normalize_representation_params,
)
from app.contracts.common import DifficultyLevel, ErrorCode, UserRole
from app.contracts.schemas import (
    AdminNetworkEdgeFeature,
    AdminNetworkEdgeProperties,
    AdminNetworkEdgesGeoJsonResponse,
    AdminNetworkNodeFeature,
    AdminNetworkNodeProperties,
    AdminNetworkNodesGeoJsonResponse,
    AdminUserSchema,
    AdminUsersResponse,
    GeoJsonLineStringGeometry,
    GeoJsonPointGeometry,
)
from app.core.errors import AppError
from app.core.models import User
from app.core.rate_limit import set_local_statement_timeout

_PG_QUERY_CANCELED_SQLSTATE = "57014"

_ADMIN_EDGES_SQL = text(
    """
    SELECT
        e.id AS edge_id,
        e.length_m AS length_m,
        e.initial_difficulty AS initial_difficulty,
        ed.avg_difficulty AS avg_difficulty,
        ed.display_level AS display_level,
        ed.report_count AS report_count,
        ST_AsGeoJSON(e.geom) AS geom_geojson
    FROM edges AS e
    LEFT JOIN edge_difficulty AS ed ON ed.edge_id = e.id
    ORDER BY e.id ASC
    """
)

_ADMIN_NODES_SQL = text(
    """
    SELECT
        n.id AS node_id,
        ST_X(n.geom) AS lng,
        ST_Y(n.geom) AS lat,
        n.ele AS ele
    FROM nodes AS n
    ORDER BY n.id ASC
    """
)


@dataclass(frozen=True, slots=True)
class AdminNetworkSnapshotResult:
    """Result of a single-snapshot admin network edges/nodes fetch."""

    not_modified: bool
    etag: str
    graph_revision: int
    body: bytes | None
    cache_hit: bool = False


def _extract_sqlstate(exc: BaseException) -> str | None:
    """Extract PostgreSQL SQLSTATE from a SQLAlchemy / psycopg exception."""
    for candidate in (exc, getattr(exc, "orig", None)):
        if candidate is None:
            continue
        state = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if isinstance(state, str) and state:
            return state
    return None


def _finite_float_or_none(raw: object) -> float | None:
    """Convert a numeric value to a finite float, or ``None`` if null/non-finite/bool."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if math.isfinite(value) else None
    return None


def _derive_display_level(avg_difficulty: float) -> DifficultyLevel:
    """Derive 1/2/3 display level matching the ``edge_difficulty`` SQL view (AC-34)."""
    if avg_difficulty < 1.5:
        return 1
    if avg_difficulty < 2.5:
        return 2
    return 3


def list_admin_users(db: Session) -> AdminUsersResponse:
    """Return read-only user directory explicitly projecting only AC-42 columns."""
    stmt = select(
        User.id,
        User.username,
        User.first_name,
        User.last_name,
        User.email,
        User.user_type,
    ).order_by(User.id.asc())
    rows = db.execute(stmt).all()

    users = [
        AdminUserSchema(
            id=int(row.id),
            username=str(row.username),
            first_name=str(row.first_name),
            last_name=str(row.last_name),
            email=str(row.email),
            user_type=UserRole(row.user_type),
        )
        for row in rows
    ]
    return AdminUsersResponse(users=users)


def _parse_linestring_coords(raw_geojson: object, *, edge_id: int) -> list[tuple[float, float]]:
    """Parse PostGIS ``ST_AsGeoJSON`` LineString into ``[(lng, lat), ...]`` tuples."""
    if not isinstance(raw_geojson, str):
        raise ValueError(f"Missing GeoJSON geometry for edge_id={edge_id}.")
    parsed = json.loads(raw_geojson)
    raw_coords = parsed.get("coordinates") if isinstance(parsed, dict) else None
    if not isinstance(raw_coords, list) or len(raw_coords) < 2:
        raise ValueError(f"Degenerate LineString geometry for edge_id={edge_id}.")
    coords: list[tuple[float, float]] = []
    for point in raw_coords:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            raise ValueError(f"Invalid coordinate entry in LineString for edge_id={edge_id}.")
        coords.append((float(point[0]), float(point[1])))
    return coords


def build_admin_edges_geojson_bytes(session: Session, graph_revision: int) -> bytes:
    """Query all ACTIVE edges inside the active snapshot and serialize GeoJSON UTF-8 bytes."""
    rows = session.execute(_ADMIN_EDGES_SQL).mappings().all()
    features: list[AdminNetworkEdgeFeature] = []

    for row in rows:
        edge_id = int(row["edge_id"])
        length_m = float(row["length_m"])
        initial_difficulty = int(row["initial_difficulty"])

        raw_avg = _finite_float_or_none(row["avg_difficulty"])
        avg_difficulty = raw_avg if raw_avg is not None else float(initial_difficulty)

        raw_reports = row["report_count"]
        report_count = (
            int(raw_reports)
            if raw_reports is not None and not isinstance(raw_reports, bool)
            else 0
        )

        raw_display = row["display_level"]
        if (
            raw_display is not None
            and not isinstance(raw_display, bool)
            and int(raw_display) in (1, 2, 3)
        ):
            display_level = cast(DifficultyLevel, int(raw_display))
        else:
            display_level = _derive_display_level(avg_difficulty)

        coords = _parse_linestring_coords(row["geom_geojson"], edge_id=edge_id)
        features.append(
            AdminNetworkEdgeFeature(
                id=edge_id,
                geometry=GeoJsonLineStringGeometry(coordinates=coords),
                properties=AdminNetworkEdgeProperties(
                    edge_id=edge_id,
                    length_m=length_m,
                    avg_difficulty=avg_difficulty,
                    display_level=display_level,
                    report_count=report_count,
                ),
            )
        )

    payload = AdminNetworkEdgesGeoJsonResponse(
        graph_revision=graph_revision,
        features=features,
    )
    return payload.model_dump_json().encode("utf-8")


def build_admin_nodes_geojson_bytes(session: Session, graph_revision: int) -> bytes:
    """Query all ACTIVE nodes inside the active snapshot and serialize GeoJSON UTF-8 bytes."""
    rows = session.execute(_ADMIN_NODES_SQL).mappings().all()
    features: list[AdminNetworkNodeFeature] = []

    for row in rows:
        node_id = int(row["node_id"])
        lng = float(row["lng"])
        lat = float(row["lat"])
        ele = _finite_float_or_none(row["ele"])
        coordinates: tuple[float, float] | tuple[float, float, float] = (
            (lng, lat, ele) if ele is not None else (lng, lat)
        )
        features.append(
            AdminNetworkNodeFeature(
                id=node_id,
                geometry=GeoJsonPointGeometry(coordinates=coordinates),
                properties=AdminNetworkNodeProperties(
                    node_id=node_id,
                    ele=ele,
                ),
            )
        )

    payload = AdminNetworkNodesGeoJsonResponse(
        graph_revision=graph_revision,
        features=features,
    )
    return payload.model_dump_json().encode("utf-8")


def _fetch_admin_network_snapshot(
    session_factory: Callable[[], Session],
    *,
    endpoint: AdminNetworkEndpoint,
    serializer: Callable[[Session, int], bytes],
    if_none_match: str | None = None,
    cache: AdminNetworkCache | None = None,
    statement_timeout_ms: int | None = None,
    representation_params: RepresentationParams = (),
) -> AdminNetworkSnapshotResult:
    """Read ``graph_metadata.revision`` and GeoJSON inside ONE ``REPEATABLE READ READ ONLY`` tx."""
    active_cache = cache if cache is not None else get_admin_network_cache()
    normalized_params = normalize_representation_params(representation_params)

    try:
        with session_factory() as session, session.begin():
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            set_local_statement_timeout(session, timeout_ms=statement_timeout_ms)

            rev_row = session.execute(
                text("SELECT revision FROM graph_metadata WHERE id = 1")
            ).first()
            graph_revision = int(rev_row[0]) if rev_row is not None else 0
            etag = build_admin_network_etag(endpoint, graph_revision, normalized_params)

            if if_none_match_matches(if_none_match, etag):
                return AdminNetworkSnapshotResult(
                    not_modified=True,
                    etag=etag,
                    graph_revision=graph_revision,
                    body=None,
                    cache_hit=False,
                )

            cache_key: AdminNetworkCacheKey = (graph_revision, endpoint, normalized_params)
            cached = active_cache.get(cache_key)
            if cached is not None:
                return AdminNetworkSnapshotResult(
                    not_modified=False,
                    etag=cached.etag,
                    graph_revision=graph_revision,
                    body=cached.body,
                    cache_hit=True,
                )

            body = serializer(session, graph_revision)
            active_cache.set(cache_key, etag=etag, body=body)
            return AdminNetworkSnapshotResult(
                not_modified=False,
                etag=etag,
                graph_revision=graph_revision,
                body=body,
                cache_hit=False,
            )
    except DBAPIError as exc:
        if _extract_sqlstate(exc) == _PG_QUERY_CANCELED_SQLSTATE:
            raise AppError(
                status_code=503,
                code=ErrorCode.SERVICE_UNAVAILABLE.value,
                message="Database query timed out. Please try again.",
            ) from exc
        raise


def fetch_admin_network_edges(
    session_factory: Callable[[], Session],
    *,
    if_none_match: str | None = None,
    cache: AdminNetworkCache | None = None,
    statement_timeout_ms: int | None = None,
    representation_params: RepresentationParams = (),
) -> AdminNetworkSnapshotResult:
    """Fetch snapshot-consistent ACTIVE edges GeoJSON with ETag revalidation and TTL cache."""
    return _fetch_admin_network_snapshot(
        session_factory,
        endpoint="edges",
        serializer=build_admin_edges_geojson_bytes,
        if_none_match=if_none_match,
        cache=cache,
        statement_timeout_ms=statement_timeout_ms,
        representation_params=representation_params,
    )


def fetch_admin_network_nodes(
    session_factory: Callable[[], Session],
    *,
    if_none_match: str | None = None,
    cache: AdminNetworkCache | None = None,
    statement_timeout_ms: int | None = None,
    representation_params: RepresentationParams = (),
) -> AdminNetworkSnapshotResult:
    """Fetch snapshot-consistent ACTIVE nodes GeoJSON with ETag revalidation and TTL cache."""
    return _fetch_admin_network_snapshot(
        session_factory,
        endpoint="nodes",
        serializer=build_admin_nodes_geojson_bytes,
        if_none_match=if_none_match,
        cache=cache,
        statement_timeout_ms=statement_timeout_ms,
        representation_params=representation_params,
    )


__all__ = [
    "AdminNetworkSnapshotResult",
    "build_admin_edges_geojson_bytes",
    "build_admin_nodes_geojson_bytes",
    "fetch_admin_network_edges",
    "fetch_admin_network_nodes",
    "list_admin_users",
]
