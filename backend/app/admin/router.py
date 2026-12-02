"""FastAPI router for administrator directory and all-data network endpoints (T-018).

Implements:
- ``GET /api/admin/users`` (``operation_id="getAdminUsers"``, AC-42)
- ``GET /api/admin/network/edges`` (``operation_id="getAdminNetworkEdges"``, AC-39, AC-41, AC-86)
- ``GET /api/admin/network/nodes`` (``operation_id="getAdminNetworkNodes"``, AC-39, AC-41, AC-86)

All endpoints enforce ``Depends(require_admin)`` strictly BEFORE inspecting
``If-None-Match`` or the process TTL cache. Network endpoints immediately close the
auth DB session and open a fresh ``REPEATABLE READ READ ONLY`` snapshot transaction
from ``request.app.state.session_factory``.
"""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import APIRouter, Depends, Header, Request, Response, status
from sqlalchemy.orm import Session, sessionmaker

from app.admin.cache import (
    ADMIN_NETWORK_CACHE_CONTROL,
    AdminNetworkCache,
    get_admin_network_cache,
    reset_admin_network_cache,
)
from app.admin.service import (
    AdminNetworkSnapshotResult,
    fetch_admin_network_edges,
    fetch_admin_network_nodes,
    list_admin_users,
)
from app.auth.dependencies import require_admin
from app.contracts.schemas import (
    AdminNetworkEdgesGeoJsonResponse,
    AdminNetworkNodesGeoJsonResponse,
    AdminUsersResponse,
)
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.core.models import User

router = APIRouter(prefix="/api/admin", tags=["admin"])


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """Resolve the application SQLAlchemy session factory from ``app.state``."""
    return cast(sessionmaker[Session], request.app.state.session_factory)


def _build_network_response(result: AdminNetworkSnapshotResult) -> Response:
    """Convert a snapshot fetch result into a 304 Not Modified or 200 GeoJSON response."""
    headers = {
        "ETag": result.etag,
        "Cache-Control": ADMIN_NETWORK_CACHE_CONTROL,
    }
    if result.not_modified:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers=headers,
        )
    return Response(
        content=result.body or b"{}",
        status_code=status.HTTP_200_OK,
        media_type="application/json",
        headers=headers,
    )


@router.get(
    "/users",
    operation_id="getAdminUsers",
    status_code=status.HTTP_200_OK,
    response_model=AdminUsersResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
    summary="List read-only user directory (system role only)",
)
def get_admin_users(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> AdminUsersResponse:
    """List read-only user directory without exposing password hashes or timestamps."""
    return list_admin_users(db)


@router.get(
    "/network/edges",
    operation_id="getAdminNetworkEdges",
    status_code=status.HTTP_200_OK,
    response_model=AdminNetworkEdgesGeoJsonResponse,
    responses={
        304: {"description": "Not Modified (matching single-snapshot ETag)"},
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
    summary="Fetch all ACTIVE trail network edges as GeoJSON with single-snapshot ETag",
)
def get_admin_network_edges(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    core_settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AdminNetworkCache, Depends(get_admin_network_cache)],
    if_none_match: Annotated[
        str | None,
        Header(
            alias="If-None-Match",
            description="Optional ETag for conditional 304 validation (auth checked first)",
        ),
    ] = None,
) -> Response:
    """Fetch all ACTIVE trail network edges as GeoJSON with single-snapshot ETag."""
    # Release the auth transaction/connection before opening a fresh REPEATABLE READ READ ONLY
    # snapshot session (PostgreSQL forbids SET TRANSACTION after queries have already run).
    db.close()

    result = fetch_admin_network_edges(
        session_factory,
        if_none_match=if_none_match,
        cache=cache,
        statement_timeout_ms=core_settings.db_statement_timeout_ms,
    )
    return _build_network_response(result)


@router.get(
    "/network/nodes",
    operation_id="getAdminNetworkNodes",
    status_code=status.HTTP_200_OK,
    response_model=AdminNetworkNodesGeoJsonResponse,
    responses={
        304: {"description": "Not Modified (matching single-snapshot ETag)"},
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
    summary="Fetch all ACTIVE trail network nodes as GeoJSON with single-snapshot ETag",
)
def get_admin_network_nodes(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    core_settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AdminNetworkCache, Depends(get_admin_network_cache)],
    if_none_match: Annotated[
        str | None,
        Header(
            alias="If-None-Match",
            description="Optional ETag for conditional 304 validation (auth checked first)",
        ),
    ] = None,
) -> Response:
    """Fetch all ACTIVE trail network nodes as GeoJSON with single-snapshot ETag."""
    # Release the auth transaction/connection before opening a fresh REPEATABLE READ READ ONLY
    # snapshot session (PostgreSQL forbids SET TRANSACTION after queries have already run).
    db.close()

    result = fetch_admin_network_nodes(
        session_factory,
        if_none_match=if_none_match,
        cache=cache,
        statement_timeout_ms=core_settings.db_statement_timeout_ms,
    )
    return _build_network_response(result)


__all__ = [
    "get_admin_network_edges",
    "get_admin_network_nodes",
    "get_admin_users",
    "get_session_factory",
    "reset_admin_network_cache",
    "router",
]
