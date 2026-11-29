"""Production PostGIS ingestion SQL with separated provenance and strict lock order (T-014).

Implements ARCH §4.8, ARCH-17, AC-57, AC-64, AC-80, AC-85, and AC-99:
1. ``pg_advisory_xact_lock(GRAPH_WRITER_ADVISORY_LOCK_KEY)`` (reused from T-003)
2. Read ``graph_revision_before`` from ``graph_metadata`` (SELECT only)
3. ``nodes`` snapping (ST_DWithin geography, ORDER BY distance ASC, id ASC, finite ``ele`` capture)
4. ``edges`` unordered upsert (2-pt straight LINESTRING, geodesic length_m, never overwrite ratings)
5. ``tracks`` canonical upsert (``ON CONFLICT (id) DO NOTHING``)
6. ``ingestion_runs`` (idempotent on partial unique upload_id/batch_file_id) +
   ``edge_contributions(edge_id, ingestion_run_id, track_id)`` (``ON CONFLICT DO NOTHING``)
7. Fenced ``uploads`` / ``batch_files`` status update verifying ``active_attempt_id``
8. ``UPDATE graph_metadata SET revision = revision + 1 WHERE id = 1`` STRICTLY LAST before commit

Wrapped in bounded retry handling for PostgreSQL deadlocks (``40P01``) and
serialization failures (``40001``).
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.geo.geodesy import reduce_track
from app.domain.geo.models import (
    ERROR_CODE_DEGENERATE_GEOMETRY,
    GeoParseError,
    IngestionResult,
    ParsedTrack,
    ReducedTrack,
    SnappedEdgeRef,
    SnappingConfig,
)
from app.domain.geo.snapping import (
    GRAPH_WRITER_ADVISORY_LOCK_KEY,
    build_normalized_multilinestring_wkt,
)
from app.ingestion.config import snapping_config_to_snapshot
from app.workers.lease import StaleAttemptError

logger = logging.getLogger(__name__)

# Distinct 64-bit advisory lock key for serializing POST /api/admin/imports duplicate checks
# ("ONTRBIMP" in ASCII hex — strictly distinct from GRAPH_WRITER_ADVISORY_LOCK_KEY).
BATCH_IMPORT_START_ADVISORY_LOCK_KEY: int = 0x4F4E545242494D50

RETRYABLE_PG_SQLSTATES: frozenset[str] = frozenset({"40P01", "40001"})

T = TypeVar("T")

_SETUP_TEMP_TABLES_SQL = """
CREATE TEMP TABLE IF NOT EXISTS _prod_snap_cfg (
    snap_radius_m DOUBLE PRECISION NOT NULL,
    difficulty SMALLINT NOT NULL
) ON COMMIT DROP;

CREATE TEMP TABLE IF NOT EXISTS _prod_snap_pts (
    ord INTEGER PRIMARY KEY,
    seg_idx INTEGER NOT NULL,
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    ele REAL NULL
) ON COMMIT DROP;

CREATE TEMP TABLE IF NOT EXISTS _prod_snap_node_out (
    ord INTEGER PRIMARY KEY,
    seg_idx INTEGER NOT NULL,
    node_id BIGINT NOT NULL,
    created BOOLEAN NOT NULL
) ON COMMIT DROP;

CREATE TEMP TABLE IF NOT EXISTS _prod_snap_edge_out (
    ord INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    edge_id BIGINT NULL,
    source_node_id BIGINT NULL,
    target_node_id BIGINT NULL,
    length_m REAL NULL,
    created BOOLEAN NOT NULL
) ON COMMIT DROP;

DELETE FROM _prod_snap_cfg;
DELETE FROM _prod_snap_pts;
DELETE FROM _prod_snap_node_out;
DELETE FROM _prod_snap_edge_out;
"""

_SNAP_AND_UPSERT_PLPGSQL = """
DO $$
DECLARE
    v_radius DOUBLE PRECISION;
    v_difficulty SMALLINT;
    rec RECORD;
    v_pt_geom geometry(Point, 4326);
    v_pt_geog geography;
    v_node_id BIGINT;
    v_created BOOLEAN;
    v_prev_seg INTEGER := NULL;
    v_prev_node BIGINT := NULL;
    v_edge_ord INTEGER := 0;
    v_line geometry(LineString, 4326);
    v_len_m DOUBLE PRECISION;
    v_edge_id BIGINT;
    v_e_src BIGINT;
    v_e_tgt BIGINT;
    v_e_len REAL;
    v_edge_created BOOLEAN;
BEGIN
    SELECT snap_radius_m, difficulty
    INTO v_radius, v_difficulty
    FROM _prod_snap_cfg
    LIMIT 1;

    -- Lock/write `nodes` in deterministic input order (seeing same-tx inserts)
    FOR rec IN
        SELECT ord, seg_idx, lat, lon, ele
        FROM _prod_snap_pts
        ORDER BY ord ASC
    LOOP
        v_pt_geom := ST_SetSRID(ST_MakePoint(rec.lon, rec.lat), 4326);
        v_pt_geog := v_pt_geom::geography;
        v_node_id := NULL;

        SELECT n.id
        INTO v_node_id
        FROM nodes n
        WHERE ST_DWithin(n.geom::geography, v_pt_geog, v_radius)
        ORDER BY ST_Distance(n.geom::geography, v_pt_geog) ASC, n.id ASC
        LIMIT 1;

        IF v_node_id IS NULL THEN
            INSERT INTO nodes (geom, ele)
            VALUES (v_pt_geom, rec.ele)
            RETURNING id INTO v_node_id;
            v_created := TRUE;
        ELSE
            v_created := FALSE;
        END IF;

        INSERT INTO _prod_snap_node_out (ord, seg_idx, node_id, created)
        VALUES (rec.ord, rec.seg_idx, v_node_id, v_created);
    END LOOP;

    -- Lock/write `edges` per segment without bridging across segments
    FOR rec IN
        SELECT ord, seg_idx, node_id
        FROM _prod_snap_node_out
        ORDER BY ord ASC
    LOOP
        IF v_prev_seg IS NOT NULL AND rec.seg_idx = v_prev_seg THEN
            v_edge_ord := v_edge_ord + 1;

            IF v_prev_node = rec.node_id THEN
                INSERT INTO _prod_snap_edge_out (
                    ord, status, edge_id, source_node_id, target_node_id, length_m, created
                )
                VALUES (v_edge_ord, 'self_loop', NULL, v_prev_node, rec.node_id, NULL, FALSE);
            ELSE
                SELECT ST_MakeLine(s.geom, t.geom),
                       ST_Length(ST_MakeLine(s.geom, t.geom)::geography)
                INTO v_line, v_len_m
                FROM nodes s, nodes t
                WHERE s.id = v_prev_node AND t.id = rec.node_id;

                IF v_len_m IS NULL OR (v_len_m::real) <= 0 THEN
                    INSERT INTO _prod_snap_edge_out (
                        ord, status, edge_id, source_node_id, target_node_id, length_m, created
                    )
                    VALUES (v_edge_ord, 'zero_length', NULL, v_prev_node, rec.node_id, 0.0, FALSE);
                ELSE
                    v_edge_id := NULL;
                    INSERT INTO edges (source, target, geom, length_m, initial_difficulty)
                    VALUES (v_prev_node, rec.node_id, v_line, v_len_m::real, v_difficulty)
                    ON CONFLICT (LEAST(source, target), GREATEST(source, target)) DO NOTHING
                    RETURNING id, source, target, length_m
                    INTO v_edge_id, v_e_src, v_e_tgt, v_e_len;

                    IF v_edge_id IS NOT NULL THEN
                        v_edge_created := TRUE;
                    ELSE
                        SELECT e.id, e.source, e.target, e.length_m
                        INTO v_edge_id, v_e_src, v_e_tgt, v_e_len
                        FROM edges e
                        WHERE LEAST(e.source, e.target) = LEAST(v_prev_node, rec.node_id)
                          AND GREATEST(e.source, e.target) = GREATEST(v_prev_node, rec.node_id);
                        v_edge_created := FALSE;
                    END IF;

                    INSERT INTO _prod_snap_edge_out (
                        ord, status, edge_id, source_node_id, target_node_id, length_m, created
                    )
                    VALUES (
                        v_edge_ord, 'ok', v_edge_id, v_e_src, v_e_tgt, v_e_len, v_edge_created
                    );
                END IF;
            END IF;
        END IF;

        v_prev_seg := rec.seg_idx;
        v_prev_node := rec.node_id;
    END LOOP;
END $$;
"""


@dataclass(frozen=True, slots=True)
class PreparedTrackGeometry:
    """CPU-side reduced segments and normalized WKT precomputed before acquiring DB locks."""

    parsed_track: ParsedTrack
    reduced_track: ReducedTrack
    normalized_wkt: str
    ords: tuple[int, ...]
    seg_idxs: tuple[int, ...]
    lats: tuple[float, ...]
    lons: tuple[float, ...]
    eles: tuple[float | None, ...]


@dataclass(frozen=True, slots=True)
class ProvenanceIngestionOutcome:
    """Complete result of one production ingestion transaction including run provenance."""

    ingestion_result: IngestionResult
    ingestion_run_id: UUID
    graph_revision_before: int


def extract_pg_sqlstate(exc: BaseException) -> str | None:
    """Extract the PostgreSQL 5-character SQLSTATE from a SQLAlchemy or psycopg exception."""
    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        for attr in ("sqlstate", "pgcode"):
            code = getattr(current, attr, None)
            if isinstance(code, str) and code:
                return code
        orig = getattr(current, "orig", None)
        if isinstance(orig, BaseException):
            current = orig
            continue
        current = current.__cause__
    return None


def is_retryable_pg_concurrency_error(exc: BaseException) -> bool:
    """Return ``True`` for PostgreSQL deadlock (``40P01``) or serialization (``40001``) errors."""
    sqlstate = extract_pg_sqlstate(exc)
    return sqlstate in RETRYABLE_PG_SQLSTATES


def run_with_pg_retry(
    session_factory: Callable[[], Session],
    fn: Callable[[Session], T],
    *,
    max_attempts: int = 3,
    base_backoff_s: float = 0.05,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Execute ``fn(session)`` inside a fresh transaction, retrying on PG ``40P01``/``40001``."""
    if isinstance(max_attempts, bool) or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer.")
    if isinstance(base_backoff_s, bool) or not math.isfinite(base_backoff_s) or base_backoff_s < 0:
        raise ValueError("base_backoff_s must be a finite non-negative float.")

    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            with session_factory() as session, session.begin():
                return fn(session)
        except Exception as exc:
            if not is_retryable_pg_concurrency_error(exc) or attempt >= max_attempts:
                raise
            last_exc = exc
            sqlstate = extract_pg_sqlstate(exc)
            delay_s = base_backoff_s * float(2 ** (attempt - 1))
            logger.warning(
                "Retrying ingestion transaction after PostgreSQL SQLSTATE %s (attempt %d/%d)",
                sqlstate,
                attempt,
                max_attempts,
            )
            if delay_s > 0.0:
                sleep_fn(delay_s)

    assert last_exc is not None
    raise last_exc


def prepare_track_geometry(
    track: ParsedTrack,
    config: SnappingConfig,
) -> PreparedTrackGeometry:
    """Run geodesic point reduction and WKT serialization outside the DB write lock."""
    reduced = reduce_track(track, config.point_simplification_distance_m)
    wkt = build_normalized_multilinestring_wkt(track.segments)

    ords: list[int] = []
    seg_idxs: list[int] = []
    lats: list[float] = []
    lons: list[float] = []
    eles: list[float | None] = []

    ord_counter = 0
    for seg in reduced.segments:
        for pt in seg.points:
            ord_counter += 1
            ords.append(ord_counter)
            seg_idxs.append(seg.index)
            lats.append(pt.lat)
            lons.append(pt.lon)
            eles.append(pt.ele if (pt.ele is not None and math.isfinite(pt.ele)) else None)

    return PreparedTrackGeometry(
        parsed_track=track,
        reduced_track=reduced,
        normalized_wkt=wkt,
        ords=tuple(ords),
        seg_idxs=tuple(seg_idxs),
        lats=tuple(lats),
        lons=tuple(lons),
        eles=tuple(eles),
    )


def execute_production_ingestion_in_session(
    session: Session,
    *,
    source_type: Literal["upload", "batch_file"],
    entity_id: UUID | int,
    attempt_id: UUID,
    prepared: PreparedTrackGeometry,
    config: SnappingConfig,
    difficulty: int,
    config_snapshot_payload: Mapping[str, Any] | None = None,
    file_sha256: str | None = None,
    now: datetime | None = None,
) -> ProvenanceIngestionOutcome:
    """Execute one atomic production ingestion transaction obeying strict ARCH §4.8 lock order.

    Strict lock and write order:
    1. ``pg_advisory_xact_lock(GRAPH_WRITER_ADVISORY_LOCK_KEY)``
    2. Read ``graph_revision_before`` (SELECT only)
    3. ``nodes`` (ST_DWithin geography, finite ``ele`` capture on newly created nodes)
    4. ``edges`` (2-pt straight LINESTRING, geodesic ``length_m``, ``ON CONFLICT DO NOTHING``)
    5. ``tracks`` (``ON CONFLICT (id) DO NOTHING``)
    6. ``ingestion_runs`` (idempotent on partial unique index) + ``edge_contributions``
    7. Fenced ``uploads`` / ``batch_files`` status update verifying ``active_attempt_id``
    8. ``UPDATE graph_metadata SET revision = revision + 1 WHERE id = 1`` STRICTLY LAST
    """
    if difficulty not in (1, 2, 3):
        raise ValueError("difficulty must be 1, 2, or 3.")
    if source_type == "upload" and not isinstance(entity_id, UUID):
        raise ValueError("upload entity_id must be a UUID.")
    if source_type == "batch_file" and (
        isinstance(entity_id, bool) or not isinstance(entity_id, int) or entity_id <= 0
    ):
        raise ValueError("batch_file entity_id must be a positive integer.")

    start_time = time.perf_counter()
    effective_now = (
        now.astimezone(UTC) if (now is not None and now.tzinfo is not None) else datetime.now(UTC)
    )
    snapshot_dict = (
        dict(config_snapshot_payload)
        if config_snapshot_payload is not None
        else snapping_config_to_snapshot(config)
    )
    snapshot_json = json.dumps(snapshot_dict, sort_keys=True)
    track = prepared.parsed_track
    reduced = prepared.reduced_track
    db_queries = 0

    # 1. Acquire transaction-scoped graph-writer advisory lock FIRST.
    session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": GRAPH_WRITER_ADVISORY_LOCK_KEY},
    )
    db_queries += 1

    # 2. Read graph_revision_before (read-only SELECT; graph_metadata is updated STRICTLY LAST).
    rev_before_row = session.execute(
        text("SELECT revision FROM graph_metadata WHERE id = 1")
    ).fetchone()
    db_queries += 1
    if rev_before_row is None:
        raise RuntimeError("graph_metadata row (id=1) is missing.")
    graph_revision_before = int(rev_before_row[0])

    # Wrap mutations in a savepoint so DEGENERATE_GEOMETRY or StaleAttemptError leaves zero writes.
    with session.begin_nested():
        conn = session.connection()
        conn.exec_driver_sql(_SETUP_TEMP_TABLES_SQL)
        db_queries += 1

        session.execute(
            text(
                "INSERT INTO _prod_snap_cfg (snap_radius_m, difficulty) "
                "VALUES (:radius, :difficulty)"
            ),
            {"radius": float(config.node_snap_radius_m), "difficulty": int(difficulty)},
        )
        db_queries += 1

        session.execute(
            text(
                """
                INSERT INTO _prod_snap_pts (ord, seg_idx, lat, lon, ele)
                SELECT * FROM unnest(
                    CAST(:ords AS integer[]),
                    CAST(:seg_idxs AS integer[]),
                    CAST(:lats AS double precision[]),
                    CAST(:lons AS double precision[]),
                    CAST(:eles AS real[])
                )
                """
            ),
            {
                "ords": list(prepared.ords),
                "seg_idxs": list(prepared.seg_idxs),
                "lats": list(prepared.lats),
                "lons": list(prepared.lons),
                "eles": list(prepared.eles),
            },
        )
        db_queries += 1

        # 3 & 4. Batched PostGIS node snapping and unordered edge upsert.
        conn.exec_driver_sql(_SNAP_AND_UPSERT_PLPGSQL)
        db_queries += 1

        node_rows = session.execute(
            text("SELECT seg_idx, node_id, created FROM _prod_snap_node_out ORDER BY ord ASC")
        ).fetchall()
        db_queries += 1

        edge_rows = session.execute(
            text(
                """
                SELECT status, edge_id, source_node_id, target_node_id, length_m, created
                FROM _prod_snap_edge_out
                ORDER BY ord ASC
                """
            )
        ).fetchall()
        db_queries += 1

        nodes_created = 0
        nodes_reused = 0
        seg_node_map: dict[int, list[int]] = {}
        for row in node_rows:
            seg_idx = int(row[0])
            node_id = int(row[1])
            if bool(row[2]):
                nodes_created += 1
            else:
                nodes_reused += 1
            seg_node_map.setdefault(seg_idx, []).append(node_id)

        edges_created = 0
        edges_reused = 0
        self_loops_skipped = 0
        zero_length_edges_skipped = 0
        edge_refs: list[SnappedEdgeRef] = []

        for row in edge_rows:
            edge_status = str(row[0])
            if edge_status == "self_loop":
                self_loops_skipped += 1
                continue
            if edge_status == "zero_length":
                zero_length_edges_skipped += 1
                continue
            edge_id = int(row[1])
            src_id = int(row[2])
            tgt_id = int(row[3])
            length_m = float(row[4])
            created = bool(row[5])
            if created:
                edges_created += 1
            else:
                edges_reused += 1
            edge_refs.append(
                SnappedEdgeRef(
                    edge_id=edge_id,
                    source_node_id=src_id,
                    target_node_id=tgt_id,
                    length_m=length_m,
                    created=created,
                )
            )

        if not edge_refs:
            raise GeoParseError(
                ERROR_CODE_DEGENERATE_GEOMETRY,
                "No usable edges remain after point reduction and node snapping.",
            )

        # 5. Upsert canonical track record (ON CONFLICT DO NOTHING).
        session.execute(
            text(
                """
                INSERT INTO tracks (id, normalized_geom)
                VALUES (:track_id, ST_GeomFromText(:wkt, 4326))
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"track_id": track.normalized_fingerprint, "wkt": prepared.normalized_wkt},
        )
        db_queries += 1

        # 6a. Idempotent per-submission ingestion_runs record (ARCH-17).
        candidate_run_id = uuid4()
        if source_type == "upload":
            run_row = session.execute(
                text(
                    """
                    INSERT INTO ingestion_runs (
                        id, source_type, upload_id, batch_file_id, track_id,
                        config_snapshot, graph_revision_before, completed_at
                    )
                    VALUES (
                        :run_id, 'upload', :upload_id, NULL, :track_id,
                        CAST(:config_snapshot AS jsonb), :graph_revision_before, :completed_at
                    )
                    ON CONFLICT (upload_id) WHERE upload_id IS NOT NULL
                    DO UPDATE SET
                        track_id = EXCLUDED.track_id,
                        config_snapshot = EXCLUDED.config_snapshot,
                        graph_revision_before = EXCLUDED.graph_revision_before,
                        completed_at = EXCLUDED.completed_at
                    RETURNING id
                    """
                ),
                {
                    "run_id": candidate_run_id,
                    "upload_id": entity_id,
                    "track_id": track.normalized_fingerprint,
                    "config_snapshot": snapshot_json,
                    "graph_revision_before": graph_revision_before,
                    "completed_at": effective_now,
                },
            ).fetchone()
        else:
            run_row = session.execute(
                text(
                    """
                    INSERT INTO ingestion_runs (
                        id, source_type, upload_id, batch_file_id, track_id,
                        config_snapshot, graph_revision_before, completed_at
                    )
                    VALUES (
                        :run_id, 'batch_file', NULL, :batch_file_id, :track_id,
                        CAST(:config_snapshot AS jsonb), :graph_revision_before, :completed_at
                    )
                    ON CONFLICT (batch_file_id) WHERE batch_file_id IS NOT NULL
                    DO UPDATE SET
                        track_id = EXCLUDED.track_id,
                        config_snapshot = EXCLUDED.config_snapshot,
                        graph_revision_before = EXCLUDED.graph_revision_before,
                        completed_at = EXCLUDED.completed_at
                    RETURNING id
                    """
                ),
                {
                    "run_id": candidate_run_id,
                    "batch_file_id": entity_id,
                    "track_id": track.normalized_fingerprint,
                    "config_snapshot": snapshot_json,
                    "graph_revision_before": graph_revision_before,
                    "completed_at": effective_now,
                },
            ).fetchone()
        db_queries += 1
        if run_row is None:
            raise RuntimeError("Failed to persist ingestion_runs provenance row.")
        ingestion_run_id = UUID(str(run_row[0]))

        # 6b. Record per-run edge provenance (PRIMARY KEY (edge_id, ingestion_run_id)).
        distinct_edge_ids = list(dict.fromkeys(ref.edge_id for ref in edge_refs))
        session.execute(
            text(
                """
                INSERT INTO edge_contributions (edge_id, ingestion_run_id, track_id)
                SELECT DISTINCT edge_id, :ingestion_run_id, :track_id
                FROM unnest(CAST(:edge_ids AS bigint[])) AS edge_id
                ON CONFLICT (edge_id, ingestion_run_id) DO NOTHING
                """
            ),
            {
                "edge_ids": distinct_edge_ids,
                "ingestion_run_id": ingestion_run_id,
                "track_id": track.normalized_fingerprint,
            },
        )
        db_queries += 1

        # 7. Fenced uploads / batch_files terminal status update verifying active_attempt_id.
        if source_type == "upload":
            fenced_row = session.execute(
                text(
                    """
                    UPDATE uploads
                    SET status = 'ACTIVE',
                        active_attempt_id = NULL,
                        lease_expires_at = NULL,
                        track_id = :track_id,
                        ingestion_config_snapshot = COALESCE(
                            ingestion_config_snapshot,
                            CAST(:config_snapshot AS jsonb)
                        ),
                        rejection_code = NULL,
                        error_category = NULL,
                        safe_error_message = NULL,
                        processed_at = :now
                    WHERE id = :upload_id
                      AND status = 'PROCESSING'
                      AND active_attempt_id = :attempt_id
                    RETURNING id
                    """
                ),
                {
                    "upload_id": entity_id,
                    "attempt_id": attempt_id,
                    "track_id": track.normalized_fingerprint,
                    "config_snapshot": snapshot_json,
                    "now": effective_now,
                },
            ).fetchone()
            db_queries += 1
            if fenced_row is None:
                raise StaleAttemptError(
                    entity_type="upload",
                    entity_id=entity_id,
                    attempt_id=attempt_id,
                    target_status="ACTIVE",
                )
        else:
            fenced_row = session.execute(
                text(
                    """
                    UPDATE batch_files
                    SET status = 'COMPLETED',
                        active_attempt_id = NULL,
                        lease_expires_at = NULL,
                        track_id = :track_id,
                        file_sha256 = COALESCE(:file_sha256, file_sha256),
                        ingestion_config_snapshot = COALESCE(
                            ingestion_config_snapshot,
                            CAST(:config_snapshot AS jsonb)
                        ),
                        error_category = NULL,
                        safe_reason = NULL,
                        finished_at = :now
                    WHERE id = :batch_file_id
                      AND status = 'PROCESSING'
                      AND active_attempt_id = :attempt_id
                    RETURNING id
                    """
                ),
                {
                    "batch_file_id": entity_id,
                    "attempt_id": attempt_id,
                    "track_id": track.normalized_fingerprint,
                    "file_sha256": file_sha256 or track.file_sha256,
                    "config_snapshot": snapshot_json,
                    "now": effective_now,
                },
            ).fetchone()
            db_queries += 1
            if fenced_row is None:
                raise StaleAttemptError(
                    entity_type="batch_file",
                    entity_id=entity_id,
                    attempt_id=attempt_id,
                    target_status="COMPLETED",
                )

        # 8. Update graph_metadata(revision) STRICTLY LAST before commit (ARCH §4.8).
        rev_after_row = session.execute(
            text(
                """
                UPDATE graph_metadata
                SET revision = revision + 1
                WHERE id = 1
                RETURNING revision
                """
            )
        ).fetchone()
        db_queries += 1
        if rev_after_row is None:
            raise RuntimeError("graph_metadata row (id=1) is missing.")
        graph_revision_after = int(rev_after_row[0])

    snapped_segments = tuple(
        tuple(seg_node_map.get(seg.index, ())) for seg in reduced.segments
    )
    elapsed_ms = (time.perf_counter() - start_time) * 1000.0

    result = IngestionResult(
        track_id=track.normalized_fingerprint,
        graph_revision=graph_revision_after,
        raw_point_count=track.raw_point_count,
        reduced_point_count=reduced.reduced_point_count,
        nodes_created=nodes_created,
        nodes_reused=nodes_reused,
        edges_created=edges_created,
        edges_reused=edges_reused,
        self_loops_skipped=self_loops_skipped,
        zero_length_edges_skipped=zero_length_edges_skipped,
        snapped_segments=snapped_segments,
        edges=tuple(edge_refs),
        elapsed_ms=elapsed_ms,
        db_queries_count=db_queries,
    )
    return ProvenanceIngestionOutcome(
        ingestion_result=result,
        ingestion_run_id=ingestion_run_id,
        graph_revision_before=graph_revision_before,
    )


__all__ = [
    "BATCH_IMPORT_START_ADVISORY_LOCK_KEY",
    "GRAPH_WRITER_ADVISORY_LOCK_KEY",
    "PreparedTrackGeometry",
    "ProvenanceIngestionOutcome",
    "RETRYABLE_PG_SQLSTATES",
    "execute_production_ingestion_in_session",
    "extract_pg_sqlstate",
    "is_retryable_pg_concurrency_error",
    "prepare_track_geometry",
    "run_with_pg_retry",
]
