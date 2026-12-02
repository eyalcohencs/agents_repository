"""FastAPI router for administrator FR-022 runtime configuration (T-018, AC-46..47, AC-77)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.auth.dependencies import require_admin
from app.configuration.service import get_admin_config as load_admin_config
from app.configuration.service import update_admin_config as persist_admin_config
from app.contracts.schemas import AdminConfigResponse, AdminConfigUpdateRequest
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.core.models import User

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get(
    "/config",
    operation_id="getAdminConfig",
    status_code=status.HTTP_200_OK,
    response_model=AdminConfigResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
    summary="Fetch editable FR-022 application settings (system role only)",
)
def get_admin_config(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> AdminConfigResponse:
    """Return the five editable FR-022 settings with zero secret exposure."""
    return load_admin_config(db)


@router.put(
    "/config",
    operation_id="updateAdminConfig",
    status_code=status.HTTP_200_OK,
    response_model=AdminConfigResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
    summary="Atomically update FR-022 application settings (system role only)",
)
def update_admin_config(
    payload: AdminConfigUpdateRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> AdminConfigResponse:
    """Atomically validate and update all five editable FR-022 settings."""
    try:
        response = persist_admin_config(
            db,
            payload,
            updated_by=int(admin.id),
        )
        db.commit()
        return response
    except Exception:
        db.rollback()
        raise


__all__ = [
    "get_admin_config",
    "router",
    "update_admin_config",
]
