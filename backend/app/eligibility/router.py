"""FastAPI router for authenticated route-entitlement inspection (GET /api/me/entitlement)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.auth.dependencies import AuthenticatedSession, current_session
from app.contracts.schemas import EntitlementResponse
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.eligibility.service import decision_to_entitlement_response, evaluate_entitlement

router = APIRouter(prefix="/api/me", tags=["me"])


@router.get(
    "/entitlement",
    operation_id="getMyEntitlement",
    status_code=status.HTTP_200_OK,
    response_model=EntitlementResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
    summary="Fetch route-creation entitlement, grace, allowance, and contribution level",
)
def get_my_entitlement(
    auth: Annotated[AuthenticatedSession, Depends(current_session)],
    db: Annotated[Session, Depends(get_db)],
) -> EntitlementResponse:
    """Return current route-creation entitlement, session grace, allowance, and ACTIVE level."""
    decision = evaluate_entitlement(
        db,
        auth.user.id,
        session_id=auth.session.session_id,
    )
    return decision_to_entitlement_response(decision)


__all__ = [
    "get_my_entitlement",
    "router",
]
