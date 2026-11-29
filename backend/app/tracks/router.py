"""FastAPI router for user track uploads and My Tracks (T-015, ARCH §8).

Exposes:
- ``POST /api/uploads/validate`` (bounded streaming multipart GPX validation -> 200)
- ``POST /api/uploads/{id}/confirm`` (payload-bound Idempotency-Key -> 202)
- ``DELETE /api/uploads/{id}`` (draft cancellation -> 200)
- ``GET /api/me/uploads`` (personal My Tracks history + entitlement + ACTIVE level -> 200)
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Request, status
from sqlalchemy.orm import Session

from app.auth.dependencies import AuthenticatedSession, current_session
from app.contracts.protocols import FileStorageAdapter
from app.contracts.schemas import (
    MyUploadsResponse,
    UploadConfirmRequest,
    UploadConfirmResponse,
    UploadDeleteResponse,
    UploadValidateResponse,
)
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.errors import ErrorResponse
from app.core.rate_limit import (
    DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
    ConcurrencyLimiter,
    RateLimitExceededError,
    RateLimitSettings,
    SlidingWindowRateLimiter,
    get_rate_limit_settings,
)
from app.integrations.storage.config import StorageSettings, get_storage_settings
from app.integrations.storage.factory import create_storage_adapter
from app.tracks.config import TracksSettings, get_tracks_settings
from app.tracks.multipart import parse_multipart_upload
from app.tracks.service import TracksService

router = APIRouter()

_MULTIPART_VALIDATE_REQUEST_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {
                            "type": "string",
                            "format": "binary",
                            "description": "Untrusted GPX track file payload.",
                        }
                    },
                }
            }
        },
    }
}

_VALIDATE_RATE_LIMITER = SlidingWindowRateLimiter()
_VALIDATE_CONCURRENCY_LIMITER = ConcurrencyLimiter()
_CONFIRM_RATE_LIMITER = SlidingWindowRateLimiter()
_CONFIRM_CONCURRENCY_LIMITER = ConcurrencyLimiter()


def reset_tracks_limiters() -> None:
    """Reset in-process upload validate/confirm rate and concurrency limiters."""
    _VALIDATE_RATE_LIMITER.reset()
    _VALIDATE_CONCURRENCY_LIMITER.reset()
    _CONFIRM_RATE_LIMITER.reset()
    _CONFIRM_CONCURRENCY_LIMITER.reset()


def get_storage_adapter(
    core_settings: Annotated[Settings, Depends(get_settings)],
    storage_settings: Annotated[StorageSettings, Depends(get_storage_settings)],
) -> FileStorageAdapter:
    """Resolve the active durable ``FileStorageAdapter`` (local volume or S3)."""
    return create_storage_adapter(
        storage_settings=storage_settings,
        core_settings=core_settings,
    )


def get_tracks_service(
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[FileStorageAdapter, Depends(get_storage_adapter)],
    core_settings: Annotated[Settings, Depends(get_settings)],
    tracks_settings: Annotated[TracksSettings, Depends(get_tracks_settings)],
    rl_settings: Annotated[RateLimitSettings, Depends(get_rate_limit_settings)],
) -> TracksService:
    """Construct ``TracksService`` bound to the request DB session, storage, and settings."""
    return TracksService(
        db=db,
        storage=storage,
        core_settings=core_settings,
        tracks_settings=tracks_settings,
        rate_limit_settings=rl_settings,
    )


def _enforce_validate_limits(
    auth: Annotated[AuthenticatedSession, Depends(current_session)],
    rl_settings: Annotated[RateLimitSettings, Depends(get_rate_limit_settings)],
) -> Generator[AuthenticatedSession, None, None]:
    """Authenticate active user and enforce per-user validate rate and concurrency limits."""
    if not rl_settings.rate_limit_enabled:
        yield auth
        return

    key = f"uploads_validate:user:{auth.user.id}"
    decision = _VALIDATE_RATE_LIMITER.check_and_record(
        key,
        max_requests=rl_settings.rate_limit_uploads_validate_max_requests,
        window_seconds=float(rl_settings.rate_limit_uploads_validate_window_seconds),
    )
    if not decision.allowed:
        raise RateLimitExceededError(retry_after_seconds=decision.retry_after_seconds)

    acquired = _VALIDATE_CONCURRENCY_LIMITER.try_acquire(
        key,
        max_concurrent=rl_settings.rate_limit_uploads_validate_max_concurrent,
    )
    if not acquired:
        raise RateLimitExceededError(
            retry_after_seconds=1,
            message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
        )

    try:
        yield auth
    finally:
        _VALIDATE_CONCURRENCY_LIMITER.release(key)


def _enforce_confirm_limits(
    auth: Annotated[AuthenticatedSession, Depends(current_session)],
    rl_settings: Annotated[RateLimitSettings, Depends(get_rate_limit_settings)],
) -> Generator[AuthenticatedSession, None, None]:
    """Authenticate active user and enforce per-user confirm rate and concurrency limits."""
    if not rl_settings.rate_limit_enabled:
        yield auth
        return

    key = f"uploads_confirm:user:{auth.user.id}"
    decision = _CONFIRM_RATE_LIMITER.check_and_record(
        key,
        max_requests=rl_settings.rate_limit_uploads_confirm_max_requests,
        window_seconds=float(rl_settings.rate_limit_uploads_confirm_window_seconds),
    )
    if not decision.allowed:
        raise RateLimitExceededError(retry_after_seconds=decision.retry_after_seconds)

    acquired = _CONFIRM_CONCURRENCY_LIMITER.try_acquire(
        key,
        max_concurrent=rl_settings.rate_limit_uploads_confirm_max_concurrent,
    )
    if not acquired:
        raise RateLimitExceededError(
            retry_after_seconds=1,
            message=DEFAULT_CONCURRENCY_LIMIT_MESSAGE,
        )

    try:
        yield auth
    finally:
        _CONFIRM_CONCURRENCY_LIMITER.release(key)


@router.post(
    "/api/uploads/validate",
    operation_id="validateUpload",
    tags=["uploads"],
    status_code=status.HTTP_200_OK,
    response_model=UploadValidateResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
    openapi_extra=_MULTIPART_VALIDATE_REQUEST_BODY,
    summary="Validate a GPX track upload, durably persist it, and create a DRAFT",
)
async def validate_upload(
    request: Request,
    auth: Annotated[AuthenticatedSession, Depends(_enforce_validate_limits)],
    tracks_service: Annotated[TracksService, Depends(get_tracks_service)],
    core_settings: Annotated[Settings, Depends(get_settings)],
    tracks_settings: Annotated[TracksSettings, Depends(get_tracks_settings)],
) -> UploadValidateResponse:
    """Stream and validate a GPX file upload, persist durably, and return preview geometry."""
    user_id = auth.user.id
    part = await parse_multipart_upload(
        request,
        max_upload_mb=core_settings.max_upload_mb,
        overhead_bytes=tracks_settings.multipart_overhead_bytes,
        field_name="file",
        max_parts=tracks_settings.multipart_max_parts,
    )
    return tracks_service.validate_upload_for_http(
        user_id=user_id,
        filename=part.filename,
        content=part.content,
    )


@router.post(
    "/api/uploads/{id}/confirm",
    operation_id="confirmUpload",
    tags=["uploads"],
    status_code=status.HTTP_202_ACCEPTED,
    response_model=UploadConfirmResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
    summary="Confirm a validated DRAFT upload with overall difficulty and Idempotency-Key",
)
def confirm_upload(
    id: Annotated[UUID, Path(description="Draft upload UUID")],
    payload: UploadConfirmRequest,
    idempotency_key: Annotated[
        str,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=255,
            description="Client-generated idempotency key bound to payload fingerprint",
        ),
    ],
    auth: Annotated[AuthenticatedSession, Depends(_enforce_confirm_limits)],
    tracks_service: Annotated[TracksService, Depends(get_tracks_service)],
) -> UploadConfirmResponse:
    """Atomically confirm a validated DRAFT upload, enqueue ingestion, and grant credit."""
    user_id = auth.user.id
    session_id = auth.session.session_id
    response, _replayed = tracks_service.confirm_upload_for_http(
        user_id=user_id,
        upload_id=id,
        overall_difficulty=payload.overall_difficulty,
        idempotency_key=idempotency_key,
        session_id=session_id,
    )
    return response


@router.delete(
    "/api/uploads/{id}",
    operation_id="deleteUploadDraft",
    tags=["uploads"],
    status_code=status.HTTP_200_OK,
    response_model=UploadDeleteResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
    summary="Cancel and delete a DRAFT upload",
)
def delete_upload_draft(
    id: Annotated[UUID, Path(description="Draft upload UUID")],
    auth: Annotated[AuthenticatedSession, Depends(current_session)],
    tracks_service: Annotated[TracksService, Depends(get_tracks_service)],
) -> UploadDeleteResponse:
    """Cancel an owned DRAFT upload, removing its DB row first and unlinking storage post-commit."""
    user_id = auth.user.id
    return tracks_service.delete_draft(user_id=user_id, upload_id=id)


@router.get(
    "/api/me/uploads",
    operation_id="getMyUploads",
    tags=["me"],
    status_code=status.HTTP_200_OK,
    response_model=MyUploadsResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
    summary="List authenticated user's My Tracks submissions with entitlement and level",
)
def get_my_uploads(
    auth: Annotated[AuthenticatedSession, Depends(current_session)],
    tracks_service: Annotated[TracksService, Depends(get_tracks_service)],
) -> MyUploadsResponse:
    """List caller's non-DRAFT uploads with credit state, entitlement, and ACTIVE-only level."""
    user_id = auth.user.id
    session_id = auth.session.session_id
    return tracks_service.list_my_uploads(user_id=user_id, session_id=session_id)


__all__ = [
    "confirm_upload",
    "delete_upload_draft",
    "get_my_uploads",
    "get_storage_adapter",
    "get_tracks_service",
    "reset_tracks_limiters",
    "router",
    "validate_upload",
]
