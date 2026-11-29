"""FastAPI admin batch-import router (`POST /api/admin/imports`, T-014, AC-43..45, AC-89)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.auth.dependencies import require_admin
from app.contracts.common import BatchImportSource
from app.contracts.protocols import TrackSource
from app.contracts.schemas import BatchImportStartRequest, BatchImportStatusResponse
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.core.models import User
from app.ingestion.config import IngestionSettings, get_ingestion_settings
from app.ingestion.service import start_batch_import
from app.ingestion.sources import create_track_source

TrackSourceFactory = Callable[[BatchImportSource], TrackSource]

router = APIRouter(prefix="/api/admin", tags=["admin"])


def get_track_source_factory(
    settings: Annotated[IngestionSettings, Depends(get_ingestion_settings)],
) -> TrackSourceFactory:
    """Return a factory resolving ``TrackSource`` adapters for ``'server'`` or ``'cloud'``."""

    def _factory(source: BatchImportSource) -> TrackSource:
        return create_track_source(source, ingestion_settings=settings)

    return _factory


@router.post(
    "/imports",
    operation_id="startAdminBatchImport",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=BatchImportStatusResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
    summary="Start an asynchronous administrator batch track import (system role only)",
)
def start_admin_batch_import(
    payload: BatchImportStartRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    track_source_factory: Annotated[TrackSourceFactory, Depends(get_track_source_factory)],
) -> BatchImportStatusResponse:
    """Start a durable admin batch track import (`cloud` or `server`) returning 202 Accepted."""
    try:
        response = start_batch_import(
            db,
            initiated_by=int(admin.id),
            source=payload.source,
            track_source_or_factory=lambda: track_source_factory(payload.source),
        )
        db.commit()
        return response
    except Exception:
        db.rollback()
        raise


__all__ = [
    "TrackSourceFactory",
    "get_track_source_factory",
    "router",
    "start_admin_batch_import",
]
