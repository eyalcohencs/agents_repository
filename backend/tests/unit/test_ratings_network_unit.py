"""Pure-Python unit tests for T-017 (Ratings & Validated Viewport Network APIs).

Covers without requiring Docker:
- ``EdgeRatingService`` protocol compliance, AC-34 half-up rounding, strict SQL lock order
  (``edges FOR UPDATE`` -> ``edge_ratings`` -> aggregate -> ``graph_metadata`` strictly last),
  PG ``40P01``/``40001`` retries on fresh sessions, ``404 NOT_FOUND``, ``57014`` -> ``503``,
  and zero PII table references.
- ``NetworkSettings`` validation, ``parse_and_validate_bbox`` (including forged-zoom
  ``VIEWPORT_TOO_LARGE`` independent of zoom), ``zoom < min_zoom`` short-circuit without
  scanning ``edges``, ``REPEATABLE READ READ ONLY`` + ``set_local_statement_timeout``,
  ``LIMIT + 1`` truncation, coordinate axis/elevation mapping, and ``57014`` -> ``503``.
- Router rate/concurrency limiting (``429`` + ``Retry-After``), auth DB session closure,
  and OpenAPI parity against ``create_contract_openapi_app()``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Generator
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.auth.dependencies import current_user
from app.contracts.common import DifficultyLevel, ErrorCode
from app.contracts.openapi_app import create_contract_openapi_app
from app.contracts.protocols import EdgeRatingSummary, RatingService
from app.contracts.schemas import NetworkEdgesViewportResponse
from app.core.db import get_db
from app.core.errors import AppError, register_error_handlers
from app.core.rate_limit import (
    RateLimitSettings,
    get_rate_limit_settings,
    register_rate_limit_exception_handler,
)
from app.network.config import NetworkSettings, get_network_settings
from app.network.router import (
    get_network_service,
    reset_network_limiters,
)
from app.network.router import (
    router as network_router,
)
from app.network.service import (
    SQL_SELECT_VIEWPORT_EDGES,
    NetworkViewportService,
    parse_and_validate_bbox,
)
from app.ratings.router import (
    get_rating_service,
    reset_ratings_limiters,
)
from app.ratings.router import (
    router as ratings_router,
)
from app.ratings.service import (
    SQL_BUMP_GRAPH_REVISION,
    SQL_LOCK_EDGE_FOR_UPDATE,
    SQL_RECOMPUTE_EDGE_AGGREGATE,
    SQL_SELECT_CALLER_RATING,
    SQL_SELECT_EDGE_DIFFICULTY,
    SQL_UPSERT_EDGE_RATING,
    EdgeRatingService,
    derive_display_level,
)


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self._rows = rows or []

    def mappings(self) -> _FakeResult:
        return self

    def first(self) -> Any:
        if not self._rows:
            return None
        row = self._rows[0]
        return row

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeTupleResult:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row

    def first(self) -> tuple[Any, ...] | None:
        return self._row


class _FakePgError(Exception):
    def __init__(self, sqlstate: str, message: str = "pg error") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class _RecordingSession:
    """Minimal synchronous SQLAlchemy-Session-like context manager for pure unit tests."""

    def __init__(self, responder: Any) -> None:
        self._responder = responder
        self.executed: list[tuple[str, dict[str, Any] | None]] = []

    def __enter__(self) -> _RecordingSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def begin(self) -> _RecordingSession:
        return self

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        self.executed.append((sql, params))
        return self._responder(sql, params)


@pytest.fixture(autouse=True)
def _reset_state() -> Generator[None, None, None]:
    get_network_settings.cache_clear()
    reset_network_limiters()
    reset_ratings_limiters()
    yield
    get_network_settings.cache_clear()
    reset_network_limiters()
    reset_ratings_limiters()


# ---------------------------------------------------------------------------
# Ratings unit tests
# ---------------------------------------------------------------------------


def test_rating_service_satisfies_protocol_and_display_level_ac34() -> None:
    svc = EdgeRatingService(session_factory=MagicMock())
    assert isinstance(svc, RatingService)

    # AC-34 exact arithmetic means & half-up display rounding
    assert derive_display_level(sum([1, 3]) / 2) == 2  # 2.0 -> 2
    assert derive_display_level(sum([1, 2, 2]) / 3) == 2  # 1.666... -> 2
    assert derive_display_level(sum([1, 1, 2]) / 3) == 1  # 1.333... -> 1
    assert derive_display_level(sum([1, 2]) / 2) == 2  # 1.5 -> 2 (half-up)
    assert derive_display_level(sum([2, 3]) / 2) == 3  # 2.5 -> 3 (half-up)
    assert derive_display_level(1.0) == 1
    assert derive_display_level(3.0) == 3

    for bad in (math.nan, math.inf, -math.inf, True):
        with pytest.raises(ValueError):
            derive_display_level(bad)


def test_ratings_sql_has_zero_pii_tables() -> None:
    all_sql = "\n".join(
        [
            SQL_LOCK_EDGE_FOR_UPDATE,
            SQL_UPSERT_EDGE_RATING,
            SQL_RECOMPUTE_EDGE_AGGREGATE,
            SQL_BUMP_GRAPH_REVISION,
            SQL_SELECT_EDGE_DIFFICULTY,
            SQL_SELECT_CALLER_RATING,
        ]
    ).lower()
    for forbidden in ("users", "uploads", "ingestion_runs", "edge_contributions"):
        assert forbidden not in all_sql


def test_upsert_edge_rating_enforces_strict_lock_order_and_returns_committed_summary() -> None:
    sessions: list[_RecordingSession] = []

    def _responder(sql: str, params: dict[str, Any] | None) -> Any:
        if "set_config('statement_timeout'" in sql:
            return _FakeTupleResult((None,))
        if "FOR UPDATE" in sql:
            return _FakeResult([{"id": 42, "initial_difficulty": 1}])
        if "INSERT INTO edge_ratings" in sql:
            return _FakeResult()
        if "AVG(r.difficulty)" in sql:
            return _FakeResult([{"avg_difficulty": 2.5, "report_count": 2, "display_level": 3}])
        if "UPDATE graph_metadata" in sql:
            return _FakeTupleResult((19,))
        raise AssertionError(f"Unexpected SQL: {sql}")

    def _factory() -> Any:
        sess = _RecordingSession(_responder)
        sessions.append(sess)
        return sess

    svc = EdgeRatingService(session_factory=_factory, statement_timeout_ms=5000)
    summary = svc.upsert_edge_rating(42, 7, 3)

    assert summary == EdgeRatingSummary(
        edge_id=42,
        avg_difficulty=2.5,
        display_level=3,
        report_count=2,
        user_rating=3,
        graph_revision=19,
    )
    assert len(sessions) == 1
    sqls = [sql for sql, _ in sessions[0].executed]
    assert len(sqls) == 5
    assert "set_config('statement_timeout'" in sqls[0]
    assert "FOR UPDATE" in sqls[1]
    assert "INSERT INTO edge_ratings" in sqls[2]
    assert "AVG(r.difficulty)" in sqls[3]
    assert "UPDATE graph_metadata" in sqls[4]


def test_upsert_edge_rating_retries_pg_40p01_and_40001_on_fresh_sessions() -> None:
    attempts = 0
    sleeps: list[float] = []

    def _responder(sql: str, params: dict[str, Any] | None) -> Any:
        nonlocal attempts
        if "FOR UPDATE" in sql:
            attempts += 1
            if attempts == 1:
                raise _FakePgError("40P01", "deadlock detected")
            if attempts == 2:
                raise _FakePgError("40001", "could not serialize access")
            return _FakeResult([{"id": 10, "initial_difficulty": 2}])
        if "INSERT INTO edge_ratings" in sql:
            return _FakeResult()
        if "AVG(r.difficulty)" in sql:
            return _FakeResult([{"avg_difficulty": 1.5, "report_count": 2, "display_level": 2}])
        if "UPDATE graph_metadata" in sql:
            return _FakeTupleResult((8,))
        raise AssertionError(f"Unexpected SQL: {sql}")

    svc = EdgeRatingService(
        session_factory=lambda: _RecordingSession(_responder),  # type: ignore[arg-type,return-value]
        max_retry_attempts=4,
        retry_base_backoff_s=0.01,
        sleep_fn=sleeps.append,
    )
    summary = svc.upsert_edge_rating(10, 5, 1)
    assert attempts == 3
    assert sleeps == [0.01, 0.02]
    assert summary.graph_revision == 8
    assert summary.display_level == 2


def test_upsert_edge_rating_missing_edge_404_no_retry_and_57014_maps_503() -> None:
    calls = 0

    def _missing_responder(sql: str, params: dict[str, Any] | None) -> Any:
        nonlocal calls
        calls += 1
        return _FakeResult([])

    svc_missing = EdgeRatingService(
        session_factory=lambda: _RecordingSession(_missing_responder),  # type: ignore[arg-type,return-value]
        max_retry_attempts=3,
    )
    with pytest.raises(AppError) as exc_404:
        svc_missing.upsert_edge_rating(999, 1, 2)
    assert exc_404.value.status_code == 404
    assert exc_404.value.code == ErrorCode.NOT_FOUND.value
    assert calls == 1

    def _timeout_responder(sql: str, params: dict[str, Any] | None) -> Any:
        raise _FakePgError(
            "57014", "canceling statement due to statement timeout: SELECT * FROM edges"
        )

    svc_timeout = EdgeRatingService(
        session_factory=lambda: _RecordingSession(_timeout_responder),  # type: ignore[arg-type,return-value]
    )
    with pytest.raises(AppError) as exc_503:
        svc_timeout.upsert_edge_rating(1, 1, 2)
    assert exc_503.value.status_code == 503
    assert exc_503.value.code == ErrorCode.SERVICE_UNAVAILABLE.value
    assert "SELECT" not in exc_503.value.message


def test_get_edge_rating_uses_repeatable_read_and_caller_only_rating() -> None:
    sessions: list[_RecordingSession] = []

    def _responder(sql: str, params: dict[str, Any] | None) -> Any:
        if "REPEATABLE READ READ ONLY" in sql:
            return _FakeResult()
        if "FROM edges e" in sql:
            return _FakeResult(
                [{"edge_id": 5, "avg_difficulty": 2.0, "report_count": 3, "display_level": 2}]
            )
        if "FROM edge_ratings" in sql:
            assert params == {"edge_id": 5, "user_id": 11}
            return _FakeTupleResult((3,))
        if "FROM graph_metadata" in sql:
            return _FakeTupleResult((14,))
        raise AssertionError(f"Unexpected SQL: {sql}")

    def _factory() -> Any:
        sess = _RecordingSession(_responder)
        sessions.append(sess)
        return sess

    svc = EdgeRatingService(session_factory=_factory)
    summary = svc.get_edge_rating(5, user_id=11)
    assert summary == EdgeRatingSummary(
        edge_id=5,
        avg_difficulty=2.0,
        display_level=2,
        report_count=3,
        user_rating=3,
        graph_revision=14,
    )
    assert "REPEATABLE READ READ ONLY" in sessions[0].executed[0][0]

    summary_anon = svc.get_edge_rating(5, user_id=None)
    assert summary_anon.user_rating is None
    assert not any("FROM edge_ratings" in sql for sql, _ in sessions[1].executed)


# ---------------------------------------------------------------------------
# Network viewport unit tests
# ---------------------------------------------------------------------------


def test_network_settings_defaults_and_validation() -> None:
    ns = NetworkSettings(_env_file=None)
    assert ns.network_layer_max_bbox_span_deg == 0.5
    assert ns.network_layer_max_bbox_area_deg2 == 0.25
    assert ns.network_layer_max_edges == 2000
    assert ns.network_query_statement_timeout_ms == 5000

    for bad in (
        {"network_layer_max_bbox_span_deg": True},
        {"network_layer_max_bbox_span_deg": 0.0},
        {"network_layer_max_bbox_span_deg": math.nan},
        {"network_layer_max_bbox_area_deg2": -0.1},
        {"network_layer_max_edges": False},
        {"network_layer_max_edges": 0},
        {"network_query_statement_timeout_ms": 50},
    ):
        with pytest.raises(ValidationError):
            NetworkSettings(_env_file=None, **bad)


def test_parse_and_validate_bbox_coordinates_and_extent() -> None:
    # Exact 0.5 deg span with IEEE-754 float drift (34.9 - 34.4 == 0.5000000000000071)
    box = parse_and_validate_bbox("34.4,32.0,34.9,32.5", max_span_deg=0.5, max_area_deg2=0.25)
    assert box.min_lng == 34.4
    assert box.max_lat == 32.5

    # Malformed / out-of-range / non-finite / inverted -> 422 VALIDATION_ERROR
    for invalid_bbox in (
        "",
        "34.5,32.0,34.6",
        "34.5,32.0,34.6,32.1,0",
        "abc,32.0,34.6,32.1",
        "nan,32.0,34.6,32.1",
        "34.5,32.0,inf,32.1",
        "-181,32.0,34.6,32.1",
        "34.5,-91.0,34.6,32.1",
        "34.6,32.0,34.5,32.1",  # inverted lng
        "34.5,32.1,34.6,32.1",  # zero height
    ):
        with pytest.raises(AppError) as exc_info:
            parse_and_validate_bbox(invalid_bbox, max_span_deg=0.5, max_area_deg2=0.25)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == ErrorCode.VALIDATION_ERROR.value

    # Oversized span or area -> 422 VIEWPORT_TOO_LARGE
    for large_bbox in (
        "34.0,29.5,35.9,33.4",  # country-wide Israel bbox
        "34.0,32.0,34.6,32.1",  # lng_span 0.6 > 0.5 (even though area 0.06 <= 0.25)
        "34.0,32.0,34.1,32.6",  # lat_span 0.6 > 0.5
    ):
        with pytest.raises(AppError) as exc_info:
            parse_and_validate_bbox(large_bbox, max_span_deg=0.5, max_area_deg2=0.25)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == ErrorCode.VIEWPORT_TOO_LARGE.value

    # Area cap exceeded while spans are within max_span_deg
    with pytest.raises(AppError) as area_exc:
        parse_and_validate_bbox("34.0,32.0,34.4,32.4", max_span_deg=0.5, max_area_deg2=0.10)
    assert area_exc.value.status_code == 422
    assert area_exc.value.code == ErrorCode.VIEWPORT_TOO_LARGE.value


def test_viewport_service_forged_zoom_low_zoom_truncation_and_timeout() -> None:
    db_opened = False

    def _never_open() -> Any:
        nonlocal db_opened
        db_opened = True
        raise AssertionError("DB should not be touched for oversized viewport")

    ns = NetworkSettings(
        _env_file=None,
        network_layer_max_edges=2,
        network_query_statement_timeout_ms=3000,
    )
    svc_fail = NetworkViewportService(session_factory=_never_open, min_zoom=12, network_settings=ns)
    with pytest.raises(AppError) as forged:
        svc_fail.get_edges_in_viewport(raw_bbox="34.0,29.5,35.9,33.4", zoom=15)
    assert forged.value.status_code == 422
    assert forged.value.code == ErrorCode.VIEWPORT_TOO_LARGE.value
    assert not db_opened

    # Low zoom (< min_zoom) returns empty without scanning edges
    low_zoom_sessions: list[_RecordingSession] = []

    def _low_zoom_responder(sql: str, params: dict[str, Any] | None) -> Any:
        if "REPEATABLE READ READ ONLY" in sql or "set_config('statement_timeout'" in sql:
            return _FakeTupleResult((None,))
        if "FROM graph_metadata" in sql:
            return _FakeTupleResult((21,))
        raise AssertionError(f"Should not scan edges at low zoom, got: {sql}")

    def _low_zoom_factory() -> Any:
        sess = _RecordingSession(_low_zoom_responder)
        low_zoom_sessions.append(sess)
        return sess

    svc_low = NetworkViewportService(
        session_factory=_low_zoom_factory,
        min_zoom=12,
        network_settings=ns,
    )
    empty_resp = svc_low.get_edges_in_viewport(raw_bbox="34.8,32.0,35.0,32.2", zoom=11)
    assert empty_resp == NetworkEdgesViewportResponse(edges=[], truncated=False, graph_revision=21)
    assert len(low_zoom_sessions) == 1

    # Valid zoom >= 12 with LIMIT + 1 truncation (3 rows for max_edges=2 -> truncated=True, 2 edges)
    rows = [
        {
            "edge_id": idx,
            "length_m": 120.5 + idx,
            "avg_difficulty": 1.5,
            "display_level": 2,
            "report_count": 2,
            "source_ele": 450.0,
            "target_ele": None,
            "geom_geojson": json.dumps(
                {"type": "LineString", "coordinates": [[34.85, 32.05], [34.86, 32.06]]}
            ),
        }
        for idx in (10, 20, 30)
    ]

    def _full_responder(sql: str, params: dict[str, Any] | None) -> Any:
        if "REPEATABLE READ READ ONLY" in sql or "set_config('statement_timeout'" in sql:
            return _FakeTupleResult((None,))
        if "FROM graph_metadata" in sql:
            return _FakeTupleResult((22,))
        if "ST_Intersects" in sql:
            assert params is not None and params["limit_plus_one"] == 3
            return _FakeResult(rows)
        raise AssertionError(f"Unexpected SQL: {sql}")

    svc_full = NetworkViewportService(
        session_factory=lambda: _RecordingSession(_full_responder),  # type: ignore[arg-type,return-value]
        min_zoom=12,
        network_settings=ns,
    )
    resp = svc_full.get_edges_in_viewport(raw_bbox="34.8,32.0,35.0,32.2", zoom=13)
    assert resp.truncated is True
    assert resp.graph_revision == 22
    assert [e.edge_id for e in resp.edges] == [10, 20]
    assert resp.edges[0].points[0].lat == 32.05
    assert resp.edges[0].points[0].lng == 34.85
    assert resp.edges[0].points[0].ele == 450.0
    assert resp.edges[0].points[1].ele is None

    # Verify SQL uses GiST operator && + ST_Intersects + ORDER BY e.id ASC and zero PII tables
    sql_lower = SQL_SELECT_VIEWPORT_EDGES.lower()
    assert "e.geom && st_makeenvelope(" in sql_lower
    assert "st_intersects(" in sql_lower
    assert "order by e.id asc" in sql_lower
    for forbidden in ("users", "uploads", "ingestion_runs", "edge_contributions", "edge_ratings"):
        assert forbidden not in sql_lower

    # PG 57014 timeout maps to 503 SERVICE_UNAVAILABLE without leaking SQL
    def _timeout_responder(sql: str, params: dict[str, Any] | None) -> Any:
        if "ST_Intersects" in sql:
            raise _FakePgError("57014", "canceling statement due to statement timeout: FROM edges")
        if "FROM graph_metadata" in sql:
            return _FakeTupleResult((1,))
        return _FakeTupleResult((None,))

    svc_to = NetworkViewportService(
        session_factory=lambda: _RecordingSession(_timeout_responder),  # type: ignore[arg-type,return-value]
        min_zoom=12,
        network_settings=ns,
    )
    with pytest.raises(AppError) as exc_503:
        svc_to.get_edges_in_viewport(raw_bbox="34.8,32.0,35.0,32.2", zoom=13)
    assert exc_503.value.status_code == 503
    assert exc_503.value.code == ErrorCode.SERVICE_UNAVAILABLE.value
    assert "FROM edges" not in exc_503.value.message


# ---------------------------------------------------------------------------
# Router rate limits, session closure & OpenAPI parity tests
# ---------------------------------------------------------------------------


def test_routers_rate_limit_and_close_auth_db_session() -> None:
    app = FastAPI()
    register_error_handlers(app)
    register_rate_limit_exception_handler(app)
    app.include_router(network_router)
    app.include_router(ratings_router)

    fake_user = MagicMock(id=77, user_type="regular")
    closed_count = 0

    def _fake_db() -> Generator[Any, None, None]:
        nonlocal closed_count
        db_mock = MagicMock()

        def _on_close() -> None:
            nonlocal closed_count
            closed_count += 1

        db_mock.close.side_effect = _on_close
        yield db_mock

    class _StubRatingService:
        def get_edge_rating(
            self, edge_id: int, *, user_id: int | None = None
        ) -> EdgeRatingSummary:
            return EdgeRatingSummary(
                edge_id=edge_id,
                avg_difficulty=2.0,
                display_level=2,
                report_count=1,
                user_rating=2,
                graph_revision=5,
            )

        def upsert_edge_rating(
            self, edge_id: int, user_id: int, difficulty: DifficultyLevel
        ) -> EdgeRatingSummary:
            return EdgeRatingSummary(
                edge_id=edge_id,
                avg_difficulty=float(difficulty),
                display_level=difficulty,
                report_count=1,
                user_rating=difficulty,
                graph_revision=6,
            )

    class _StubNetworkService:
        def get_edges_in_viewport(
            self, *, raw_bbox: str, zoom: int
        ) -> NetworkEdgesViewportResponse:
            return NetworkEdgesViewportResponse(edges=[], truncated=False, graph_revision=5)

    tight_rl = RateLimitSettings(
        _env_file=None,
        rate_limit_enabled=True,
        rate_limit_network_edges_max_requests=2,
        rate_limit_edge_rating_max_requests=2,
    )

    app.dependency_overrides[current_user] = lambda: fake_user
    app.dependency_overrides[get_db] = _fake_db
    app.dependency_overrides[get_rate_limit_settings] = lambda: tight_rl
    app.dependency_overrides[get_rating_service] = lambda: _StubRatingService()
    app.dependency_overrides[get_network_service] = lambda: _StubNetworkService()

    client = TestClient(app)

    # PUT /api/network/edges/{id}/rating rate limit (2 allowed, 3rd -> 429 + Retry-After)
    assert client.put("/api/network/edges/1/rating", json={"difficulty": 3}).status_code == 200
    assert client.put("/api/network/edges/1/rating", json={"difficulty": 2}).status_code == 200
    r3 = client.put("/api/network/edges/1/rating", json={"difficulty": 1})
    assert r3.status_code == 429
    assert r3.json()["code"] == ErrorCode.RATE_LIMITED.value
    assert int(r3.headers["Retry-After"]) >= 1

    # Reset clears limiter
    reset_ratings_limiters()
    assert client.put("/api/network/edges/1/rating", json={"difficulty": 1}).status_code == 200

    # GET /api/network/edges rate limit (2 allowed, 3rd -> 429 + Retry-After)
    assert client.get("/api/network/edges?bbox=34.8,32.0,35.0,32.2&zoom=13").status_code == 200
    assert client.get("/api/network/edges?bbox=34.8,32.0,35.0,32.2&zoom=13").status_code == 200
    n3 = client.get("/api/network/edges?bbox=34.8,32.0,35.0,32.2&zoom=13")
    assert n3.status_code == 429
    assert n3.json()["code"] == ErrorCode.RATE_LIMITED.value
    assert int(n3.headers["Retry-After"]) >= 1

    reset_network_limiters()
    assert client.get("/api/network/edges?bbox=34.8,32.0,35.0,32.2&zoom=13").status_code == 200

    # GET rating works and closes auth db session
    assert client.get("/api/network/edges/1/rating").status_code == 200
    assert closed_count == 9


def test_openapi_parity_with_frozen_contract() -> None:
    contract_paths = create_contract_openapi_app().openapi()["paths"]

    live_app = FastAPI()
    live_app.include_router(network_router)
    live_app.include_router(ratings_router)
    live_paths = live_app.openapi()["paths"]

    for path, methods in (
        ("/api/network/edges", ("get",)),
        ("/api/network/edges/{id}/rating", ("get", "put")),
    ):
        assert path in live_paths
        for method in methods:
            contract_op = contract_paths[path][method]
            live_op = live_paths[path][method]
            assert live_op["operationId"] == contract_op["operationId"]
            assert live_op["tags"] == contract_op["tags"]
            assert set(live_op["responses"].keys()) == set(contract_op["responses"].keys())
            assert [p["name"] for p in live_op.get("parameters", [])] == [
                p["name"] for p in contract_op.get("parameters", [])
            ]
            assert ("requestBody" in live_op) == ("requestBody" in contract_op)
