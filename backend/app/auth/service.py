"""Authentication, multi-tab session lifecycle, and user preference services (T-010)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NoReturn, cast
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.config import AuthSettings
from app.auth.dependencies import (
    AuthenticatedSession,
    as_utc,
    generate_session_token,
    hash_session_token,
)
from app.auth.passwords import (
    hash_password,
    needs_rehash,
    verify_dummy_password,
    verify_password_constant_time,
)
from app.contracts.common import ErrorCode, PreferredLanguage, UserRole
from app.contracts.schemas import (
    AuthenticatedUserSchema,
    AuthMeResponse,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    RegisterRequest,
    RegisterResponse,
    UserPreferencesPatchRequest,
    UserPreferencesResponse,
)
from app.core.errors import AppError
from app.core.models import User, UserSession
from app.users.contribution import get_user_contribution_level

_INVALID_CREDENTIALS_MESSAGE = "Invalid username or password."
_EMAIL_CONSTRAINTS = frozenset({"uq_users_email_lower"})
_USERNAME_CONSTRAINTS = frozenset({"users_username_key", "uq_users_username"})


@dataclass(frozen=True, slots=True)
class LoginResult:
    """Internal login outcome pairing the public API response with the opaque cookie value."""

    response: LoginResponse
    raw_token: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class LogoutResult:
    """Internal logout outcome indicating whether the browser cookie should be cleared."""

    response: LogoutResponse
    clear_cookie: bool


def _to_preferred_language(value: str) -> PreferredLanguage:
    if value == "en":
        return "en"
    return "he"


def _to_authenticated_user_schema(user: User) -> AuthenticatedUserSchema:
    return AuthenticatedUserSchema(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        user_type=UserRole(user.user_type),
        preferred_language=_to_preferred_language(user.preferred_language),
    )


def _raise_registration_conflict(
    db: Session,
    payload: RegisterRequest,
    exc: IntegrityError,
) -> NoReturn:
    """Translate PostgreSQL unique violations into USERNAME_TAKEN vs EMAIL_TAKEN safely."""
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    if sqlstate is not None and sqlstate != "23505":
        raise exc

    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None)
    constraint_lower = constraint_name.lower() if isinstance(constraint_name, str) else ""
    msg_lower = str(orig if orig is not None else exc).lower()

    if (
        constraint_lower in _EMAIL_CONSTRAINTS
        or "uq_users_email_lower" in msg_lower
        or "lower(email)" in msg_lower
        or "users.email" in msg_lower
    ):
        raise AppError(
            status_code=409,
            code=ErrorCode.EMAIL_TAKEN.value,
            message="Email address is already registered.",
        ) from exc

    if (
        constraint_lower in _USERNAME_CONSTRAINTS
        or "users_username_key" in msg_lower
        or "uq_users_username" in msg_lower
        or "users.username" in msg_lower
    ):
        raise AppError(
            status_code=409,
            code=ErrorCode.USERNAME_TAKEN.value,
            message="Username is already taken.",
        ) from exc

    # Defensive fallback if the DB driver omitted the constraint name.
    existing_username = db.execute(
        select(User.id).where(User.username == payload.username).limit(1)
    ).scalar_one_or_none()
    if existing_username is not None:
        raise AppError(
            status_code=409,
            code=ErrorCode.USERNAME_TAKEN.value,
            message="Username is already taken.",
        ) from exc

    existing_email = db.execute(
        select(User.id).where(func.lower(User.email) == payload.email.lower()).limit(1)
    ).scalar_one_or_none()
    if existing_email is not None:
        raise AppError(
            status_code=409,
            code=ErrorCode.EMAIL_TAKEN.value,
            message="Email address is already registered.",
        ) from exc

    raise AppError(
        status_code=409,
        code=ErrorCode.CONFLICT.value,
        message="An account with these credentials already exists.",
    ) from exc


def register_user(db: Session, payload: RegisterRequest) -> RegisterResponse:
    """Register a new regular account with Argon2id hashing and race-safe uniqueness checks."""
    password_hash = hash_password(payload.password)
    user = User(
        username=payload.username,
        email=payload.email,
        first_name=payload.first_name,
        last_name=payload.last_name,
        password_hash=password_hash,
        user_type=UserRole.REGULAR.value,
        preferred_language=payload.preferred_language,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        _raise_registration_conflict(db, payload, exc)

    db.refresh(user)
    return RegisterResponse(
        status="succeed",
        user_id=user.id,
        username=user.username,
        user_type=UserRole.REGULAR,
        preferred_language=_to_preferred_language(user.preferred_language),
    )


def authenticate_user(
    db: Session,
    payload: LoginRequest,
    auth_settings: AuthSettings,
    *,
    now: datetime | None = None,
) -> LoginResult:
    """Authenticate credentials with constant-time Argon2id verification and create a session.

    Unknown username, wrong password, and ``inactive`` accounts all incur full Argon2id
    verification work and return the exact same ``401 INVALID_CREDENTIALS`` error (AC-8).
    """
    user = db.execute(
        select(User).where(User.username == payload.username)
    ).scalar_one_or_none()

    if user is None:
        verify_dummy_password(payload.password)
        raise AppError(
            status_code=401,
            code=ErrorCode.INVALID_CREDENTIALS.value,
            message=_INVALID_CREDENTIALS_MESSAGE,
        )

    password_valid = verify_password_constant_time(user.password_hash, payload.password)
    if (
        not password_valid
        or user.user_type == UserRole.INACTIVE.value
        or user.user_type not in (UserRole.REGULAR.value, UserRole.SYSTEM.value)
    ):
        raise AppError(
            status_code=401,
            code=ErrorCode.INVALID_CREDENTIALS.value,
            message=_INVALID_CREDENTIALS_MESSAGE,
        )

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(payload.password)

    current_time = as_utc(now) if now is not None else datetime.now(UTC)
    expires_at = current_time + auth_settings.session_ttl
    raw_token = generate_session_token()
    token_hash = hash_session_token(raw_token)
    session_id = uuid.uuid4()

    session_row = UserSession(
        token_hash=token_hash,
        session_id=session_id,
        user_id=user.id,
        created_at=current_time,
        expires_at=expires_at,
        revoked_at=None,
        grace_until=None,
    )
    db.add(session_row)
    db.commit()

    contribution_level = get_user_contribution_level(db, user.id)
    preferred_language = _to_preferred_language(user.preferred_language)
    response = LoginResponse(
        user=_to_authenticated_user_schema(user),
        session_id=session_id,
        preferred_language=preferred_language,
        contribution_level=contribution_level,
    )
    return LoginResult(response=response, raw_token=raw_token, expires_at=expires_at)


def logout_session(
    db: Session,
    raw_token: str | None,
    *,
    expected_session_id: UUID | None = None,
    now: datetime | None = None,
) -> LogoutResult:
    """Revoke the cookie-bound session with multi-tab ``expected_session_id`` protection (AC-11).

    - Missing/unknown cookie -> ``401 UNAUTHORIZED``
    - Expired session -> ``401 SESSION_EXPIRED``
    - ``expected_session_id`` mismatch -> ``200 {revoked: False, reason: "superseded"}``
      WITHOUT revoking the active session or clearing the cookie
    - Already revoked (matching/omitted) -> ``200 {revoked: False, reason: "already_revoked"}``
      with cookie cleared
    - Active matching (or omitted) -> atomic ``revoked_at = now()``, cookie cleared,
      ``200 {revoked: True, reason: "revoked"}``
    """
    if not raw_token or not isinstance(raw_token, str):
        raise AppError(
            status_code=401,
            code=ErrorCode.UNAUTHORIZED.value,
            message="Authentication required.",
        )

    token_hash = hash_session_token(raw_token)
    session_row = db.execute(
        select(UserSession).where(UserSession.token_hash == token_hash)
    ).scalar_one_or_none()
    if session_row is None:
        raise AppError(
            status_code=401,
            code=ErrorCode.UNAUTHORIZED.value,
            message="Authentication required.",
        )

    current_time = as_utc(now) if now is not None else datetime.now(UTC)
    if as_utc(session_row.expires_at) <= current_time:
        raise AppError(
            status_code=401,
            code=ErrorCode.SESSION_EXPIRED.value,
            message="Session has expired.",
        )

    if expected_session_id is not None and session_row.session_id != expected_session_id:
        return LogoutResult(
            response=LogoutResponse(revoked=False, reason="superseded"),
            clear_cookie=False,
        )

    if session_row.revoked_at is not None:
        return LogoutResult(
            response=LogoutResponse(revoked=False, reason="already_revoked"),
            clear_cookie=True,
        )

    result = db.execute(
        update(UserSession)
        .where(
            UserSession.token_hash == token_hash,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=current_time)
    )
    db.commit()

    updated_rows = cast(int, getattr(result, "rowcount", 0) or 0)
    if updated_rows == 0:
        return LogoutResult(
            response=LogoutResponse(revoked=False, reason="already_revoked"),
            clear_cookie=True,
        )

    return LogoutResult(
        response=LogoutResponse(revoked=True, reason="revoked"),
        clear_cookie=True,
    )


def build_auth_me_response(db: Session, auth: AuthenticatedSession) -> AuthMeResponse:
    """Build ``GET /api/auth/me`` response with live user, session_id, and ACTIVE-only level."""
    user = auth.user
    contribution_level = get_user_contribution_level(db, user.id)
    return AuthMeResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        user_type=UserRole(user.user_type),
        preferred_language=_to_preferred_language(user.preferred_language),
        session_id=auth.session.session_id,
        contribution_level=contribution_level,
    )


def update_user_preferences(
    db: Session,
    user: User,
    payload: UserPreferencesPatchRequest,
) -> UserPreferencesResponse:
    """Persist ``users.preferred_language`` for the authenticated active user (AC-111)."""
    user.preferred_language = payload.preferred_language
    db.add(user)
    db.commit()
    return UserPreferencesResponse(preferred_language=payload.preferred_language)


__all__ = [
    "LoginResult",
    "LogoutResult",
    "authenticate_user",
    "build_auth_me_response",
    "logout_session",
    "register_user",
    "update_user_preferences",
]
