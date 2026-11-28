"""FastAPI router for authenticated user preference endpoints (T-010, FR-027, AC-111)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.auth.dependencies import current_user
from app.auth.service import update_user_preferences
from app.contracts.schemas import UserPreferencesPatchRequest, UserPreferencesResponse
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.core.models import User

router = APIRouter(prefix="/api/me", tags=["me"])


@router.patch(
    "/preferences",
    operation_id="patchMyPreferences",
    status_code=status.HTTP_200_OK,
    response_model=UserPreferencesResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
def patch_my_preferences(
    payload: UserPreferencesPatchRequest,
    user: User = Depends(current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> UserPreferencesResponse:
    """Update the authenticated active user's preferred UI language ('he' or 'en')."""
    return update_user_preferences(db, user, payload)


__all__ = ["router"]
