"""FastAPI router for authentication and multi-tab session lifecycle endpoints (T-010)."""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.auth.config import AuthSettings, get_auth_settings
from app.auth.dependencies import AuthenticatedSession, current_session
from app.auth.service import (
    authenticate_user,
    build_auth_me_response,
    logout_session,
    register_user,
)
from app.contracts.schemas import (
    AuthMeResponse,
    LoginRequest,
    LoginResponse,
    LogoutRequest,
    LogoutResponse,
    RegisterRequest,
    RegisterResponse,
)
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.errors import ErrorResponse

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post(
    "/register",
    operation_id="authRegister",
    status_code=status.HTTP_201_CREATED,
    response_model=RegisterResponse,
    responses={
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
)
def auth_register(
    payload: RegisterRequest,
    db: Session = Depends(get_db),  # noqa: B008
) -> RegisterResponse:
    """Register a new regular user account with Argon2id password hashing."""
    return register_user(db, payload)


@router.post(
    "/login",
    operation_id="authLogin",
    status_code=status.HTTP_200_OK,
    response_model=LoginResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
)
def auth_login(
    payload: LoginRequest,
    response: Response,
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
    auth_settings: AuthSettings = Depends(get_auth_settings),  # noqa: B008
) -> LoginResponse:
    """Authenticate a user, create a hashed opaque session, and set the HttpOnly cookie."""
    result = authenticate_user(db, payload, auth_settings)
    response.set_cookie(
        key=auth_settings.session_cookie_name,
        value=result.raw_token,
        max_age=int(auth_settings.session_ttl.total_seconds()),
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    return result.response


@router.post(
    "/logout",
    operation_id="authLogout",
    status_code=status.HTTP_200_OK,
    response_model=LogoutResponse,
    responses={
        401: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
def auth_logout(
    request: Request,
    response: Response,
    payload: LogoutRequest | None = Body(default=None),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
    auth_settings: AuthSettings = Depends(get_auth_settings),  # noqa: B008
) -> LogoutResponse:
    """Revoke the active cookie session unless superseded by a newer multi-tab session."""
    raw_token = request.cookies.get(auth_settings.session_cookie_name)
    expected_session_id = payload.expected_session_id if payload is not None else None
    result = logout_session(db, raw_token, expected_session_id=expected_session_id)
    if result.clear_cookie:
        response.delete_cookie(
            key=auth_settings.session_cookie_name,
            path="/",
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
        )
    return result.response


@router.get(
    "/me",
    operation_id="authMe",
    status_code=status.HTTP_200_OK,
    response_model=AuthMeResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
)
def auth_me(
    auth: AuthenticatedSession = Depends(current_session),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> AuthMeResponse:
    """Return live authenticated profile, session_id, language, and ACTIVE contribution level."""
    return build_auth_me_response(db, auth)


__all__ = ["router"]
