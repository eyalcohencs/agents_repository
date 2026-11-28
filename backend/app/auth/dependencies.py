"""FastAPI authentication and RBAC dependencies with live per-request DB verification (T-010)."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.config import AuthSettings, get_auth_settings
from app.contracts.common import ErrorCode, UserRole
from app.core.db import get_db
from app.core.errors import AppError
from app.core.models import User, UserSession


def generate_session_token() -> str:
    """Generate a cryptographically random 256-bit URL-safe opaque session token."""
    return secrets.token_urlsafe(32)


def hash_session_token(raw_token: str) -> str:
    """Return the lowercase SHA-256 hex digest for an opaque session token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def as_utc(dt: datetime) -> datetime:
    """Normalize naive or offset-aware datetimes to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class AuthenticatedSession:
    """Verified live database session paired with its active user record."""

    user: User
    session: UserSession


def resolve_authenticated_session(
    db: Session,
    raw_token: str | None,
    *,
    now: datetime | None = None,
) -> AuthenticatedSession:
    """Verify an opaque session token against PostgreSQL on every request.

    Enforces exact T-010 / AC-8 / AC-9 / AC-10 / AC-70 status codes:
    - Missing or unknown token -> ``401 UNAUTHORIZED``
    - Revoked session -> ``401 SESSION_REVOKED``
    - Expired session -> ``401 SESSION_EXPIRED``
    - Inactive user account -> ``403 ACCOUNT_INACTIVE``
    """
    if not raw_token or not isinstance(raw_token, str):
        raise AppError(
            status_code=401,
            code=ErrorCode.UNAUTHORIZED.value,
            message="Authentication required.",
        )

    token_hash = hash_session_token(raw_token)
    stmt = (
        select(UserSession, User)
        .join(User, UserSession.user_id == User.id)
        .where(UserSession.token_hash == token_hash)
    )
    row = db.execute(stmt).first()
    if row is None:
        raise AppError(
            status_code=401,
            code=ErrorCode.UNAUTHORIZED.value,
            message="Authentication required.",
        )

    user_session: UserSession = row[0]
    user: User = row[1]

    if user_session.revoked_at is not None:
        raise AppError(
            status_code=401,
            code=ErrorCode.SESSION_REVOKED.value,
            message="Session has been revoked.",
        )

    current_time = as_utc(now) if now is not None else datetime.now(UTC)
    if as_utc(user_session.expires_at) <= current_time:
        raise AppError(
            status_code=401,
            code=ErrorCode.SESSION_EXPIRED.value,
            message="Session has expired.",
        )

    if user.user_type == UserRole.INACTIVE.value:
        raise AppError(
            status_code=403,
            code=ErrorCode.ACCOUNT_INACTIVE.value,
            message="Account is inactive.",
        )

    if user.user_type not in (UserRole.REGULAR.value, UserRole.SYSTEM.value):
        raise AppError(
            status_code=403,
            code=ErrorCode.FORBIDDEN.value,
            message="Access forbidden.",
        )

    return AuthenticatedSession(user=user, session=user_session)


def current_session(
    request: Request,
    db: Session = Depends(get_db),  # noqa: B008
    auth_settings: AuthSettings = Depends(get_auth_settings),  # noqa: B008
) -> AuthenticatedSession:
    """FastAPI dependency returning the live-verified ``AuthenticatedSession``."""
    raw_token = request.cookies.get(auth_settings.session_cookie_name)
    return resolve_authenticated_session(db, raw_token)


def current_user(
    auth: AuthenticatedSession = Depends(current_session),  # noqa: B008
) -> User:
    """FastAPI dependency returning the live-verified active ``User``."""
    return auth.user


def require_admin(
    user: User = Depends(current_user),  # noqa: B008
) -> User:
    """FastAPI dependency requiring an active ``system`` administrator user."""
    if user.user_type != UserRole.SYSTEM.value:
        raise AppError(
            status_code=403,
            code=ErrorCode.FORBIDDEN.value,
            message="Administrator privileges are required.",
        )
    return user


__all__ = [
    "AuthenticatedSession",
    "as_utc",
    "current_session",
    "current_user",
    "generate_session_token",
    "hash_session_token",
    "require_admin",
    "resolve_authenticated_session",
]
