"""Concurrent edge difficulty ratings service implementing RatingService protocol (T-017).

Implements ARCHITECTURE.md §4.8 and SPEC AC-33..AC-34, AC-74..AC-76, AC-84..AC-85, AC-93:
- Strict lock order in ``upsert_edge_rating``:
  1. ``SELECT id, initial_difficulty FROM edges WHERE id = :edge_id FOR UPDATE``
  2. ``INSERT INTO edge_ratings ... ON CONFLICT (edge_id, user_id) DO UPDATE ...``
  3. Recompute exact committed ``avg_difficulty``, ``report_count``, and ``display_level``
     inside the same transaction (matching ``edge_difficulty`` SQL view; ``initial_difficulty``
     is excluded once any explicit report exists).
  4. ``UPDATE graph_metadata SET revision = revision + 1 WHERE id = 1 RETURNING revision``
     STRICTLY LAST before commit.
- Wraps rating writes in bounded PostgreSQL deadlock (``40P01``) and serialization
  (``40001``) retries via ``run_with_pg_retry`` on fresh sessions.
- Consistent ``REPEATABLE READ READ ONLY`` snapshot reads in ``get_edge_rating``.
- Unweighted arithmetic mean ignoring ``contribution_level``; zero upload credit; zero
  other-user PII queried or returned.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import cast

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.contracts.common import DifficultyLevel, ErrorCode
from app.contracts.protocols import EdgeRatingSummary
from app.core.errors import AppError
from app.core.rate_limit import set_local_statement_timeout
from app.ingestion.sql import extract_pg_sqlstate, run_with_pg_retry

PG_SQLSTATE_QUERY_CANCELED = "57014"

SQL_LOCK_EDGE_FOR_UPDATE = """
SELECT id, initial_difficulty
FROM edges
WHERE id = :edge_id
FOR UPDATE
"""

SQL_UPSERT_EDGE_RATING = """
INSERT INTO edge_ratings (edge_id, user_id, difficulty, updated_at)
VALUES (:edge_id, :user_id, :difficulty, now())
ON CONFLICT (edge_id, user_id)
DO UPDATE SET
    difficulty = EXCLUDED.difficulty,
    updated_at = now()
"""

SQL_RECOMPUTE_EDGE_AGGREGATE = """
SELECT
    COALESCE(
        AVG(r.difficulty)::double precision,
        CAST(:initial_difficulty AS double precision)
    ) AS avg_difficulty,
    COUNT(r.edge_id)::bigint AS report_count,
    (
        CASE
            WHEN COALESCE(
                AVG(r.difficulty)::double precision,
                CAST(:initial_difficulty AS double precision)
            ) < 1.5 THEN 1
            WHEN COALESCE(
                AVG(r.difficulty)::double precision,
                CAST(:initial_difficulty AS double precision)
            ) < 2.5 THEN 2
            ELSE 3
        END
    )::smallint AS display_level
FROM edge_ratings r
WHERE r.edge_id = :edge_id
"""

SQL_BUMP_GRAPH_REVISION = """
UPDATE graph_metadata
SET revision = revision + 1
WHERE id = 1
RETURNING revision
"""

SQL_SELECT_EDGE_DIFFICULTY = """
SELECT
    e.id AS edge_id,
    ed.avg_difficulty,
    ed.report_count,
    ed.display_level
FROM edges e
JOIN edge_difficulty ed ON ed.edge_id = e.id
WHERE e.id = :edge_id
"""

SQL_SELECT_CALLER_RATING = """
SELECT difficulty
FROM edge_ratings
WHERE edge_id = :edge_id
  AND user_id = :user_id
"""

SQL_SELECT_GRAPH_REVISION = """
SELECT revision
FROM graph_metadata
WHERE id = 1
"""


def derive_display_level(avg_difficulty: float) -> DifficultyLevel:
    """Derive rounded half-up display level (1, 2, or 3) matching ``edge_difficulty`` view.

    Thresholds (SPEC AC-34, ``0002_production_schema.py``):
    - ``avg < 1.5`` -> ``1``
    - ``1.5 <= avg < 2.5`` -> ``2``
    - ``avg >= 2.5`` -> ``3``
    """
    if isinstance(avg_difficulty, bool) or not math.isfinite(avg_difficulty):
        raise ValueError(f"avg_difficulty must be a finite float, got {avg_difficulty!r}.")
    if avg_difficulty < 1.5:
        return 1
    if avg_difficulty < 2.5:
        return 2
    return 3


def _validate_positive_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message=f"{field_name} must be a positive integer.",
        )
    return value


def _validate_difficulty(value: object) -> DifficultyLevel:
    if isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2, 3):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Difficulty must be an integer between 1 and 3.",
        )
    return cast(DifficultyLevel, value)


def _coerce_display_level(raw: object, avg_difficulty: float) -> DifficultyLevel:
    if not isinstance(raw, bool) and isinstance(raw, int) and raw in (1, 2, 3):
        return cast(DifficultyLevel, raw)
    return derive_display_level(avg_difficulty)


def _coerce_optional_difficulty(raw: object) -> DifficultyLevel | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in (1, 2, 3):
        raise RuntimeError(f"Unexpected stored rating difficulty value: {raw!r}.")
    return cast(DifficultyLevel, raw)


def _map_pg_timeout(exc: BaseException) -> AppError | None:
    if extract_pg_sqlstate(exc) == PG_SQLSTATE_QUERY_CANCELED:
        return AppError(
            status_code=503,
            code=ErrorCode.SERVICE_UNAVAILABLE.value,
            message="Rating request timed out. Please try again.",
        )
    return None


class EdgeRatingService:
    """Production ``RatingService`` implementation with strict per-edge locking and retry."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        max_retry_attempts: int = 5,
        retry_base_backoff_s: float = 0.02,
        sleep_fn: Callable[[float], None] = time.sleep,
        statement_timeout_ms: int | None = None,
    ) -> None:
        if isinstance(max_retry_attempts, bool) or max_retry_attempts < 1:
            raise ValueError("max_retry_attempts must be a positive integer.")
        if (
            isinstance(retry_base_backoff_s, bool)
            or not math.isfinite(retry_base_backoff_s)
            or retry_base_backoff_s < 0.0
        ):
            raise ValueError("retry_base_backoff_s must be a finite non-negative float.")
        self._session_factory = session_factory
        self._max_retry_attempts = max_retry_attempts
        self._retry_base_backoff_s = retry_base_backoff_s
        self._sleep_fn = sleep_fn
        self._statement_timeout_ms = statement_timeout_ms

    def get_edge_rating(
        self,
        edge_id: int,
        *,
        user_id: int | None = None,
    ) -> EdgeRatingSummary:
        """Read effective difficulty, report count, optional caller rating, and graph revision."""
        validated_edge_id = _validate_positive_int(edge_id, "edge_id")
        validated_user_id = (
            _validate_positive_int(user_id, "user_id") if user_id is not None else None
        )

        try:
            with self._session_factory() as session, session.begin():
                session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                )
                if self._statement_timeout_ms is not None:
                    set_local_statement_timeout(session, timeout_ms=self._statement_timeout_ms)

                edge_row = (
                    session.execute(
                        text(SQL_SELECT_EDGE_DIFFICULTY),
                        {"edge_id": validated_edge_id},
                    )
                    .mappings()
                    .first()
                )
                if edge_row is None:
                    raise AppError(
                        status_code=404,
                        code=ErrorCode.NOT_FOUND.value,
                        message=f"Trail edge {validated_edge_id} was not found.",
                    )

                caller_rating: DifficultyLevel | None = None
                if validated_user_id is not None:
                    rating_row = session.execute(
                        text(SQL_SELECT_CALLER_RATING),
                        {"edge_id": validated_edge_id, "user_id": validated_user_id},
                    ).first()
                    if rating_row is not None:
                        caller_rating = _coerce_optional_difficulty(rating_row[0])

                rev_row = session.execute(text(SQL_SELECT_GRAPH_REVISION)).first()
                if rev_row is None:
                    raise RuntimeError("graph_metadata row (id=1) is missing.")

                avg_difficulty = float(edge_row["avg_difficulty"])
                report_count = int(edge_row["report_count"])
                display_level = _coerce_display_level(edge_row["display_level"], avg_difficulty)
                graph_revision = int(rev_row[0])

                return EdgeRatingSummary(
                    edge_id=validated_edge_id,
                    avg_difficulty=avg_difficulty,
                    display_level=display_level,
                    report_count=report_count,
                    user_rating=caller_rating,
                    graph_revision=graph_revision,
                )
        except AppError:
            raise
        except Exception as exc:
            mapped = _map_pg_timeout(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    def upsert_edge_rating(
        self,
        edge_id: int,
        user_id: int,
        difficulty: DifficultyLevel,
    ) -> EdgeRatingSummary:
        """Atomically lock edge, upsert caller's report, recompute mean, and bump revision."""
        validated_edge_id = _validate_positive_int(edge_id, "edge_id")
        validated_user_id = _validate_positive_int(user_id, "user_id")
        validated_difficulty = _validate_difficulty(difficulty)

        def _execute_upsert(session: Session) -> EdgeRatingSummary:
            if self._statement_timeout_ms is not None:
                set_local_statement_timeout(session, timeout_ms=self._statement_timeout_ms)

            # 1. Lock target edge row FIRST to serialize concurrent ratings on this edge.
            edge_row = (
                session.execute(
                    text(SQL_LOCK_EDGE_FOR_UPDATE),
                    {"edge_id": validated_edge_id},
                )
                .mappings()
                .first()
            )
            if edge_row is None:
                raise AppError(
                    status_code=404,
                    code=ErrorCode.NOT_FOUND.value,
                    message=f"Trail edge {validated_edge_id} was not found.",
                )
            initial_difficulty = int(edge_row["initial_difficulty"])

            # 2. Upsert caller's single explicit rating under PK (edge_id, user_id).
            session.execute(
                text(SQL_UPSERT_EDGE_RATING),
                {
                    "edge_id": validated_edge_id,
                    "user_id": validated_user_id,
                    "difficulty": int(validated_difficulty),
                },
            )

            # 3. Recompute exact committed avg_difficulty, report_count, and display_level.
            agg_row = (
                session.execute(
                    text(SQL_RECOMPUTE_EDGE_AGGREGATE),
                    {
                        "edge_id": validated_edge_id,
                        "initial_difficulty": initial_difficulty,
                    },
                )
                .mappings()
                .first()
            )
            if agg_row is None:
                raise RuntimeError(
                    f"Failed to recompute rating aggregate for edge_id={validated_edge_id}."
                )

            avg_difficulty = float(agg_row["avg_difficulty"])
            report_count = int(agg_row["report_count"])
            display_level = _coerce_display_level(agg_row["display_level"], avg_difficulty)

            # 4. Increment graph_metadata.revision STRICTLY LAST before commit (ARCH §4.8).
            rev_row = session.execute(text(SQL_BUMP_GRAPH_REVISION)).first()
            if rev_row is None:
                raise RuntimeError("graph_metadata row (id=1) is missing.")
            graph_revision = int(rev_row[0])

            return EdgeRatingSummary(
                edge_id=validated_edge_id,
                avg_difficulty=avg_difficulty,
                display_level=display_level,
                report_count=report_count,
                user_rating=validated_difficulty,
                graph_revision=graph_revision,
            )

        try:
            return run_with_pg_retry(
                self._session_factory,
                _execute_upsert,
                max_attempts=self._max_retry_attempts,
                base_backoff_s=self._retry_base_backoff_s,
                sleep_fn=self._sleep_fn,
            )
        except AppError:
            raise
        except Exception as exc:
            mapped = _map_pg_timeout(exc)
            if mapped is not None:
                raise mapped from exc
            raise


__all__ = [
    "EdgeRatingService",
    "PG_SQLSTATE_QUERY_CANCELED",
    "SQL_BUMP_GRAPH_REVISION",
    "SQL_LOCK_EDGE_FOR_UPDATE",
    "SQL_RECOMPUTE_EDGE_AGGREGATE",
    "SQL_SELECT_CALLER_RATING",
    "SQL_SELECT_EDGE_DIFFICULTY",
    "SQL_SELECT_GRAPH_REVISION",
    "SQL_UPSERT_EDGE_RATING",
    "derive_display_level",
]
