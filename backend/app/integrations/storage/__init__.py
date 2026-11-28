"""Durable file storage adapters, settings, and errors (T-011, AC-91/AC-92)."""

from __future__ import annotations

from app.integrations.storage.config import StorageSettings, get_storage_settings
from app.integrations.storage.errors import (
    InvalidStorageKeyError,
    StorageConfigurationError,
    StorageError,
    StorageObjectNotFoundError,
    StorageWriteError,
)
from app.integrations.storage.factory import create_boto3_s3_client, create_storage_adapter
from app.integrations.storage.local import LocalFileStorageAdapter
from app.integrations.storage.s3 import FakeS3Client, S3ClientProtocol, S3FileStorageAdapter
from app.integrations.storage.validation import (
    TMP_FILE_PREFIX,
    validate_storage_key,
    validate_storage_prefix,
)

__all__ = [
    "FakeS3Client",
    "InvalidStorageKeyError",
    "LocalFileStorageAdapter",
    "S3ClientProtocol",
    "S3FileStorageAdapter",
    "StorageConfigurationError",
    "StorageError",
    "StorageObjectNotFoundError",
    "StorageSettings",
    "StorageWriteError",
    "TMP_FILE_PREFIX",
    "create_boto3_s3_client",
    "create_storage_adapter",
    "get_storage_settings",
    "validate_storage_key",
    "validate_storage_prefix",
]
