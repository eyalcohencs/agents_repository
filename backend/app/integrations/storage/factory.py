"""Storage adapter factory with lazy ``boto3`` import for optional S3 backend."""

from __future__ import annotations

import importlib
from typing import cast

from app.contracts.protocols import FileStorageAdapter
from app.core.config import Settings, get_settings
from app.integrations.storage.config import StorageSettings, get_storage_settings
from app.integrations.storage.errors import StorageConfigurationError
from app.integrations.storage.local import LocalFileStorageAdapter
from app.integrations.storage.s3 import S3ClientProtocol, S3FileStorageAdapter


def create_boto3_s3_client(storage_settings: StorageSettings) -> S3ClientProtocol:
    """Lazily import ``boto3`` and construct an S3 client only when S3 backend is active."""
    try:
        boto3_module = importlib.import_module("boto3")
    except ImportError as exc:
        raise StorageConfigurationError(
            "boto3 must be installed when STORAGE_BACKEND='s3' and no S3 client is injected."
        ) from exc

    client_factory = getattr(boto3_module, "client", None)
    if not callable(client_factory):
        raise StorageConfigurationError("Installed boto3 module does not expose client().")

    client = client_factory(
        "s3",
        region_name=storage_settings.s3_region,
        endpoint_url=storage_settings.s3_endpoint_url,
    )
    return cast(S3ClientProtocol, client)


def create_storage_adapter(
    *,
    storage_settings: StorageSettings | None = None,
    core_settings: Settings | None = None,
    s3_client: S3ClientProtocol | None = None,
) -> FileStorageAdapter:
    """Instantiate the configured ``FileStorageAdapter`` (local volume or S3-compatible)."""
    effective_storage = storage_settings or get_storage_settings()
    if effective_storage.storage_backend == "local":
        effective_core = core_settings or get_settings()
        return LocalFileStorageAdapter(effective_core.upload_storage_dir)

    if not effective_storage.s3_bucket:
        raise StorageConfigurationError("S3_BUCKET must be configured for S3 storage backend.")

    client = s3_client if s3_client is not None else create_boto3_s3_client(effective_storage)
    return S3FileStorageAdapter(
        client,
        bucket=effective_storage.s3_bucket,
        prefix=effective_storage.s3_prefix,
    )


__all__ = [
    "create_boto3_s3_client",
    "create_storage_adapter",
]
