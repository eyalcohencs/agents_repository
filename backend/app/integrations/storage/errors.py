"""Typed storage exceptions mapped to safe API error envelopes (AC-91)."""

from __future__ import annotations

from typing import Any

from app.contracts.common import ErrorCode
from app.core.errors import AppError


class StorageError(AppError):
    """Base error for durable file storage operations with safe user-facing messages."""

    def __init__(
        self,
        message: str = "File storage operation failed.",
        *,
        status_code: int = 503,
        code: str = ErrorCode.STORAGE_FAILURE.value,
        details: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            code=code,
            message=message,
            details=details,
        )


class InvalidStorageKeyError(StorageError):
    """Raised when a storage key or prefix violates path-safety rules."""

    def __init__(self, message: str = "Invalid storage key.") -> None:
        super().__init__(
            message=message,
            status_code=400,
            code=ErrorCode.BAD_REQUEST.value,
        )


class StorageObjectNotFoundError(StorageError):
    """Raised when reading a storage key that does not exist."""

    def __init__(self, message: str = "Requested file was not found in storage.") -> None:
        super().__init__(
            message=message,
            status_code=404,
            code=ErrorCode.NOT_FOUND.value,
        )


class StorageWriteError(StorageError):
    """Raised when durable file publication fails before completion (AC-91)."""

    def __init__(
        self,
        message: str = "Failed to durably persist file to storage. Please retry.",
    ) -> None:
        super().__init__(
            message=message,
            status_code=503,
            code=ErrorCode.STORAGE_FAILURE.value,
        )


class StorageConfigurationError(StorageError):
    """Raised when storage backend configuration is invalid or incomplete."""

    def __init__(
        self,
        message: str = "File storage backend is not properly configured.",
    ) -> None:
        super().__init__(
            message=message,
            status_code=500,
            code=ErrorCode.STORAGE_FAILURE.value,
        )


__all__ = [
    "InvalidStorageKeyError",
    "StorageConfigurationError",
    "StorageError",
    "StorageObjectNotFoundError",
    "StorageWriteError",
]
