"""Production snapshot-isolated pgRouting graph queries for hybrid routing (T-016).

Implements ARCH §4.7 and SPEC AC-24..AC-30, AC-62, AC-78, AC-88, AC-93:
- Single short ``REPEATABLE READ READ ONLY`` transaction with ``set_local_statement_timeout``.
- Reads ``graph_metadata.revision``, entry KNN (``CLOSE`` -> ``FAR``), exit KNN
  (``CLOSE`` -> ``FAR``), and exact full-graph ``pgr_dijkstra(directed := false)``
  inside the same MVCC snapshot.
- Strictly locks ``pgr_dijkstra`` (NEVER ``pgr_bdDijkstra``, per T-007 lock).
- Zero geographic bounding-box pruning and zero difficulty predicates/weights in inner SQL.
- Outer-joins ``edges``, ``edge_difficulty`` view (``avg_difficulty``, ``display_level``),
  and ``nodes`` (``ns.ele``, ``nt.ele``) via ``orient_edge_points(..., already_reversed=True)``.
- Zero uploader or rating-author PII is ever queried or returned.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.core.rate_limit import set_local_statement_timeout
from app.integrations.routing.graph_router import find_nearest_node, orient_edge_points
from app.integrations.routing.models import (
    Coordinate,
    NearestNodeMatch,
    NetworkPathResult,
    RouteSegment,
    RoutingConfig,
    RoutingCostMode,
)

LOCKED_ROUTING_ALGORITHM: Literal["pgr_dijkstra"] = "pgr_dijkstra"

_INNER_EDGE_SQL: dict[RoutingCostMode, str] = {
    "distance": (
        "SELECT id::bigint AS id, source::bigint AS source, target::bigint AS target, "
        "length_m::double precision AS cost, length_m::double precision AS reverse_cost "
        "FROM edges"
    ),
    "hops": (
        "SELECT id::bigint AS id, source::bigint AS source, target::bigint AS target, "
        "1.0::double precision AS cost, 1.0::double precision AS reverse_cost "
        "FROM edges"
    ),
}


@dataclass(frozen=True, slots=True)
class GraphSnapshot:
    """Consistent committed graph snapshot returned before any external provider call."""

    graph_revision: int | None
    entry_node: NearestNodeMatch | None
    exit_node: NearestNodeMatch | None
    network_path: NetworkPathResult | None
    internal_query_ms: float


def _finite_float_or_none(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if math.isfinite(value) else None
    return None


def _derive_display_level(avg_difficulty: float) -> int:
    if avg_difficulty < 1.5:
        return 1
    if avg_difficulty < 2.5:
        return 2
    return 3


def build_production_shortest_path_sql(
    *,
    cost_mode: RoutingCostMode = "distance",
    algorithm: str = LOCKED_ROUTING_ALGORITHM,
) -> str:
    """Build exact full-graph ``pgr_dijkstra`` SQL outer-joining ``edge_difficulty`` & ``nodes``.

    Enforces T-007 exactness lock (``pgr_dijkstra`` only, ``directed := false``), zero
    bounding-box pruning (``AC-78``), and zero difficulty cost/filtering (``AC-30``).
    """
    if algorithm != LOCKED_ROUTING_ALGORITHM:
        raise ValueError(
            f"Unsupported routing algorithm {algorithm!r}: production routing is locked "
            f"to {LOCKED_ROUTING_ALGORITHM!r} per T-007."
        )
    if cost_mode not in _INNER_EDGE_SQL:
        raise ValueError(f"Unsupported cost_mode: {cost_mode!r}")

    inner_sql = _INNER_EDGE_SQL[cost_mode]
    return (
        "SELECT\n"
        "    p.seq,\n"
        "    p.node,\n"
        "    p.edge,\n"
        "    p.cost,\n"
        "    p.agg_cost,\n"
        "    e.source AS edge_source,\n"
        "    e.target AS edge_target,\n"
        "    e.initial_difficulty,\n"
        "    ed.avg_difficulty,\n"
        "    ed.display_level,\n"
        "    ns.ele AS source_ele,\n"
        "    nt.ele AS target_ele,\n"
        "    CASE\n"
        "        WHEN p.edge = -1 THEN NULL\n"
        "        WHEN p.node = e.target THEN ST_AsGeoJSON(ST_Reverse(e.geom))\n"
        "        ELSE ST_AsGeoJSON(e.geom)\n"
        "    END AS oriented_geojson\n"
        "FROM pgr_dijkstra(\n"
        f"    '{inner_sql}',\n"
        "    CAST(:start_node_id AS BIGINT),\n"
        "    CAST(:end_node_id AS BIGINT),\n"
        "    directed := false\n"
        ") AS p\n"
        "LEFT JOIN edges AS e ON e.id = p.edge\n"
        "LEFT JOIN edge_difficulty AS ed ON ed.edge_id = e.id\n"
        "LEFT JOIN nodes AS ns ON ns.id = e.source\n"
        "LEFT JOIN nodes AS nt ON nt.id = e.target\n"
        "ORDER BY p.seq ASC"
    )


def find_shortest_path_with_difficulty(
    conn: Connection,
    start_node_id: int,
    end_node_id: int,
    *,
    cost_mode: RoutingCostMode = "distance",
    algorithm: str = LOCKED_ROUTING_ALGORITHM,
) -> NetworkPathResult | None:
    """Run exact full-graph ``pgr_dijkstra`` and attach ``edge_difficulty`` + node elevations."""
    sql_text = build_production_shortest_path_sql(cost_mode=cost_mode, algorithm=algorithm)

    if start_node_id == end_node_id:
        return NetworkPathResult(
            segments=(),
            total_cost=0.0,
            algorithm=LOCKED_ROUTING_ALGORITHM,
            cost_mode=cost_mode,
            node_ids=(start_node_id,),
            edge_ids=(),
        )

    rows = (
        conn.execute(
            text(sql_text),
            {"start_node_id": start_node_id, "end_node_id": end_node_id},
        )
        .mappings()
        .all()
    )
    if not rows:
        return None

    node_ids: list[int] = []
    edge_ids: list[int] = []
    segments: list[RouteSegment] = []

    for row in rows:
        node_id = int(row["node"])
        edge_id = int(row["edge"])
        node_ids.append(node_id)
        if edge_id == -1:
            continue

        raw_geojson = row["oriented_geojson"]
        if not isinstance(raw_geojson, str):
            raise ValueError(f"Missing geometry for edge_id={edge_id}.")
        geom_obj = json.loads(raw_geojson)
        raw_coords = geom_obj.get("coordinates") if isinstance(geom_obj, dict) else None
        if not isinstance(raw_coords, list) or len(raw_coords) < 2:
            raise ValueError(f"Degenerate LineString geometry for edge_id={edge_id}.")

        edge_target = int(row["edge_target"])
        reversed_traversal = node_id == edge_target
        source_ele = _finite_float_or_none(row["source_ele"])
        target_ele = _finite_float_or_none(row["target_ele"])

        points = orient_edge_points(
            raw_coords,
            reversed_traversal=reversed_traversal,
            source_ele=source_ele,
            target_ele=target_ele,
            already_reversed=True,
        )

        initial_diff = int(row["initial_difficulty"])
        raw_avg = _finite_float_or_none(row["avg_difficulty"])
        avg_difficulty = raw_avg if raw_avg is not None else float(initial_diff)

        raw_display = row["display_level"]
        if raw_display is not None and not isinstance(raw_display, bool):
            display_level = int(raw_display)
        else:
            display_level = _derive_display_level(avg_difficulty)

        segments.append(
            RouteSegment(
                source="network",
                points=points,
                edge_id=edge_id,
                provider_profile=None,
                avg_difficulty=avg_difficulty,
                display_level=display_level,
            )
        )
        edge_ids.append(edge_id)

    total_cost = float(rows[-1]["agg_cost"])
    return NetworkPathResult(
        segments=tuple(segments),
        total_cost=total_cost,
        algorithm=LOCKED_ROUTING_ALGORITHM,
        cost_mode=cost_mode,
        node_ids=tuple(node_ids),
        edge_ids=tuple(edge_ids),
    )


def read_graph_snapshot(
    session_factory: Callable[[], Session],
    origin: Coordinate,
    destination: Coordinate,
    *,
    config: RoutingConfig,
    statement_timeout_ms: int | None = None,
) -> GraphSnapshot:
    """Execute all graph reads inside one short ``REPEATABLE READ READ ONLY`` transaction.

    The transaction and DB connection are completely closed before returning, ensuring
    zero database locks or open transactions persist into external routing provider calls.
    """
    if config.algorithm != LOCKED_ROUTING_ALGORITHM:
        raise ValueError(
            f"Unsupported routing algorithm {config.algorithm!r}: production routing is locked "
            f"to {LOCKED_ROUTING_ALGORITHM!r} per T-007."
        )

    started = time.perf_counter()
    graph_revision: int | None = None
    entry_node: NearestNodeMatch | None = None
    exit_node: NearestNodeMatch | None = None
    network_path: NetworkPathResult | None = None

    with session_factory() as session, session.begin():
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        set_local_statement_timeout(session, timeout_ms=statement_timeout_ms)
        conn = session.connection()

        rev_row = conn.execute(
            text("SELECT revision FROM graph_metadata WHERE id = 1")
        ).first()
        graph_revision = int(rev_row[0]) if rev_row is not None else None

        entry_node = find_nearest_node(
            conn,
            origin,
            close_radius_m=config.close_radius_m,
            far_radius_m=config.far_radius_m,
        )
        if entry_node is not None:
            exit_node = find_nearest_node(
                conn,
                destination,
                close_radius_m=config.close_radius_m,
                far_radius_m=config.far_radius_m,
            )
            if exit_node is not None:
                network_path = find_shortest_path_with_difficulty(
                    conn,
                    entry_node.node_id,
                    exit_node.node_id,
                    cost_mode=config.cost_mode,
                    algorithm=config.algorithm,
                )

    internal_query_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    return GraphSnapshot(
        graph_revision=graph_revision,
        entry_node=entry_node,
        exit_node=exit_node,
        network_path=network_path,
        internal_query_ms=internal_query_ms,
    )


__all__ = [
    "GraphSnapshot",
    "LOCKED_ROUTING_ALGORITHM",
    "build_production_shortest_path_sql",
    "find_shortest_path_with_difficulty",
    "read_graph_snapshot",
]
