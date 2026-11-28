"""S3-compatible ``FileStorageAdapter``, client protocol, and deterministic fake (AC-91/92)."""

from __future__ import annotations

import hashlib
import io
import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from app.contracts.protocols import StoredFileInfo, StoredFileRef
from app.integrations.storage.errors import (
    StorageConfigurationError,
    StorageError,
    StorageObjectNotFoundError,
    StorageWriteError,
)
from app.integrations.storage.validation import (
    TMP_FILE_PREFIX,
    validate_storage_key,
    validate_storage_prefix,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class S3ClientProtocol(Protocol):
    """Minimal boto3-compatible S3 client interface for ``S3FileStorageAdapter``."""

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> Mapping[str, Any]:
        """Upload object bytes and return S3 response metadata including HTTP status and ETag."""
        ...

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, Any]:
        """Fetch object bytes by bucket and key."""
        ...

    def delete_object(self, *, Bucket: str, Key: str) -> Mapping[str, Any]:
        """Delete an object by bucket and key."""
        ...

    def list_objects_v2(
        self,
        *,
        Bucket: str,
        Prefix: str = ...,
        ContinuationToken: str = ...,
    ) -> Mapping[str, Any]:
        """List objects under ``Prefix`` with optional pagination continuation token."""
        ...


def _is_not_found_error(exc: Exception) -> bool:
    if isinstance(exc, (FileNotFoundError, KeyError)):
        return True
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error_info = response.get("Error")
        if isinstance(error_info, Mapping):
            code = str(error_info.get("Code", ""))
            if code in {"NoSuchKey", "404", "NotFound"}:
                return True
        meta = response.get("ResponseMetadata")
        if isinstance(meta, Mapping) and meta.get("HTTPStatusCode") == 404:
            return True
    return False


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _extract_http_status(response: Mapping[str, Any]) -> int | None:
    metadata = response.get("ResponseMetadata")
    if not isinstance(metadata, Mapping):
        return None
    status = metadata.get("HTTPStatusCode")
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    return status


class S3FileStorageAdapter:
    """S3-compatible implementation of ``FileStorageAdapter`` with strict PUT verification."""

    def __init__(
        self,
        client: S3ClientProtocol,
        *,
        bucket: str,
        prefix: str = "",
    ) -> None:
        cleaned_bucket = bucket.strip()
        if not cleaned_bucket:
            raise StorageConfigurationError("S3 bucket name must not be empty.")
        normalized_prefix = prefix.strip().strip("/")
        if normalized_prefix:
            validate_storage_prefix(normalized_prefix)

        self._client = client
        self._bucket = cleaned_bucket
        self._prefix = normalized_prefix

    @property
    def bucket(self) -> str:
        """Return the configured S3 bucket name."""
        return self._bucket

    @property
    def prefix(self) -> str:
        """Return the normalized key prefix (without leading/trailing slashes)."""
        return self._prefix

    def _to_object_key(self, key: str) -> str:
        validate_storage_key(key, allow_tmp_prefix=False)
        return f"{self._prefix}/{key}" if self._prefix else key

    def _from_object_key(self, object_key: str) -> str | None:
        if self._prefix:
            expected_prefix = f"{self._prefix}/"
            if not object_key.startswith(expected_prefix):
                return None
            return object_key[len(expected_prefix) :]
        return object_key

    def put_durable(self, key: str, data: bytes) -> StoredFileRef:
        """Upload ``data`` to S3 and verify HTTP 200 status plus non-empty ``ETag`` (AC-91)."""
        if not isinstance(data, bytes):
            raise TypeError("Storage payload data must be bytes.")

        object_key = self._to_object_key(key)
        try:
            response = self._client.put_object(
                Bucket=self._bucket,
                Key=object_key,
                Body=data,
            )
        except Exception as exc:
            logger.warning("S3 put_object failed")
            raise StorageWriteError() from exc

        status_code = _extract_http_status(response)
        raw_etag = response.get("ETag")
        cleaned_etag = raw_etag.strip().strip('"') if isinstance(raw_etag, str) else ""

        if status_code != 200 or not cleaned_etag:
            logger.warning(
                "S3 put_object failed durability verification: status=%s has_etag=%s",
                status_code,
                bool(cleaned_etag),
            )
            raise StorageWriteError("Storage upload did not return verified completion metadata.")

        digest = hashlib.sha256(data).hexdigest()
        return StoredFileRef(key=key, size_bytes=len(data), sha256=digest)

    def read_bytes(self, key: str) -> bytes:
        """Read object bytes from S3 for ``key``."""
        object_key = self._to_object_key(key)
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=object_key)
        except Exception as exc:
            if _is_not_found_error(exc):
                raise StorageObjectNotFoundError() from exc
            logger.warning("S3 get_object failed")
            raise StorageError("Failed to read file from storage.") from exc

        body = response.get("Body")
        if isinstance(body, bytes):
            return body
        read_fn = getattr(body, "read", None)
        if callable(read_fn):
            try:
                raw_bytes = read_fn()
            except Exception as exc:
                logger.warning("S3 response body read failed")
                raise StorageError("Failed to read file from storage.") from exc
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    close_fn()
            if isinstance(raw_bytes, bytes):
                return raw_bytes
        raise StorageError("Storage returned an invalid file payload.")

    def delete_if_exists(self, key: str) -> bool:
        """Delete ``key`` if present in S3, returning ``True`` if an object was removed."""
        object_key = self._to_object_key(key)
        try:
            listing = self._client.list_objects_v2(Bucket=self._bucket, Prefix=object_key)
        except Exception as exc:
            logger.warning("S3 existence check before delete failed")
            raise StorageError("Failed to check file existence before delete.") from exc

        contents = listing.get("Contents", ())
        exists = any(
            isinstance(entry, Mapping) and entry.get("Key") == object_key
            for entry in contents
        )
        if not exists:
            return False

        try:
            response = self._client.delete_object(Bucket=self._bucket, Key=object_key)
        except Exception as exc:
            logger.warning("S3 delete_object failed")
            raise StorageError("Failed to delete file from storage.") from exc

        status_code = _extract_http_status(response)
        if status_code is not None and status_code not in (200, 204):
            raise StorageError("Storage delete did not complete successfully.")
        return True

    def list_keys(self, *, prefix: str = "") -> Sequence[StoredFileInfo]:
        """List objects matching ``prefix`` across all S3 pages, sorted by logical key."""
        validated_prefix = validate_storage_prefix(prefix)
        if self._prefix and validated_prefix:
            full_prefix = f"{self._prefix}/{validated_prefix}"
        elif self._prefix:
            full_prefix = f"{self._prefix}/"
        else:
            full_prefix = validated_prefix

        items: list[StoredFileInfo] = []
        continuation_token: str | None = None

        while True:
            try:
                if continuation_token is not None:
                    response = self._client.list_objects_v2(
                        Bucket=self._bucket,
                        Prefix=full_prefix,
                        ContinuationToken=continuation_token,
                    )
                else:
                    response = self._client.list_objects_v2(
                        Bucket=self._bucket,
                        Prefix=full_prefix,
                    )
            except Exception as exc:
                logger.warning("S3 list_objects_v2 failed")
                raise StorageError("Failed to list files from storage.") from exc

            contents = response.get("Contents") or ()
            for entry in contents:
                if not isinstance(entry, Mapping):
                    continue
                raw_key = entry.get("Key")
                if not isinstance(raw_key, str) or raw_key.endswith("/"):
                    continue
                logical_key = self._from_object_key(raw_key)
                if not logical_key:
                    continue
                basename = logical_key.rsplit("/", 1)[-1]
                if basename.startswith(TMP_FILE_PREFIX):
                    continue
                if validated_prefix and not logical_key.startswith(validated_prefix):
                    continue

                raw_size = entry.get("Size", 0)
                raw_modified = entry.get("LastModified")
                if not isinstance(raw_modified, datetime):
                    raise StorageError("Storage listing entry is missing LastModified metadata.")
                items.append(
                    StoredFileInfo(
                        key=logical_key,
                        size_bytes=int(raw_size),
                        modified_at=_ensure_utc(raw_modified),
                    )
                )

            if not response.get("IsTruncated"):
                break
            next_token = response.get("NextContinuationToken")
            if not isinstance(next_token, str) or not next_token:
                break
            continuation_token = next_token

        items.sort(key=lambda info: info.key)
        return tuple(items)


@dataclass(slots=True)
class _FakeS3Object:
    data: bytes
    etag: str
    last_modified: datetime


class FakeS3Client:
    """Thread-safe in-memory S3 client with fault-injection hooks for deterministic tests."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        page_size: int = 1000,
    ) -> None:
        if isinstance(page_size, bool) or page_size <= 0:
            raise ValueError("page_size must be a positive integer.")
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._page_size = page_size
        self._lock = threading.Lock()
        self._objects: dict[tuple[str, str], _FakeS3Object] = {}

        # Fault-injection controls
        self.fail_put_with: Exception | None = None
        self.fail_get_with: Exception | None = None
        self.fail_delete_with: Exception | None = None
        self.fail_list_with: Exception | None = None
        self.put_status_code: int = 200
        self.omit_etag: bool = False
        self.on_put: Callable[[str, str, bytes], None] | None = None

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> dict[str, Any]:
        if self.fail_put_with is not None:
            raise self.fail_put_with
        if self.on_put is not None:
            self.on_put(Bucket, Key, Body)

        etag = f'"{hashlib.md5(Body, usedforsecurity=False).hexdigest()}"'
        if self.put_status_code == 200 and not self.omit_etag:
            with self._lock:
                self._objects[(Bucket, Key)] = _FakeS3Object(
                    data=Body,
                    etag=etag,
                    last_modified=_ensure_utc(self._clock()),
                )

        response: dict[str, Any] = {
            "ResponseMetadata": {"HTTPStatusCode": self.put_status_code},
        }
        if not self.omit_etag:
            response["ETag"] = etag
        return response

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if self.fail_get_with is not None:
            raise self.fail_get_with
        with self._lock:
            obj = self._objects.get((Bucket, Key))
        if obj is None:
            raise KeyError(f"NoSuchKey: {Key}")
        return {
            "Body": io.BytesIO(obj.data),
            "ETag": obj.etag,
            "ContentLength": len(obj.data),
            "LastModified": obj.last_modified,
            "ResponseMetadata": {"HTTPStatusCode": 200},
        }

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if self.fail_delete_with is not None:
            raise self.fail_delete_with
        with self._lock:
            self._objects.pop((Bucket, Key), None)
        return {"ResponseMetadata": {"HTTPStatusCode": 204}}

    def list_objects_v2(
        self,
        *,
        Bucket: str,
        Prefix: str = "",
        ContinuationToken: str | None = None,
    ) -> dict[str, Any]:
        if self.fail_list_with is not None:
            raise self.fail_list_with
        with self._lock:
            matching = sorted(
                (
                    (key, obj)
                    for (bucket, key), obj in self._objects.items()
                    if bucket == Bucket and key.startswith(Prefix)
                ),
                key=lambda pair: pair[0],
            )

        start_index = int(ContinuationToken) if ContinuationToken is not None else 0
        page = matching[start_index : start_index + self._page_size]
        next_index = start_index + len(page)
        is_truncated = next_index < len(matching)

        result: dict[str, Any] = {
            "Contents": [
                {
                    "Key": key,
                    "Size": len(obj.data),
                    "ETag": obj.etag,
                    "LastModified": obj.last_modified,
                }
                for key, obj in page
            ],
            "IsTruncated": is_truncated,
            "ResponseMetadata": {"HTTPStatusCode": 200},
        }
        if is_truncated:
            result["NextContinuationToken"] = str(next_index)
        return result

    def set_modified_at(self, bucket: str, key: str, modified_at: datetime) -> None:
        """Override an object's ``LastModified`` timestamp for deterministic age tests."""
        with self._lock:
            obj = self._objects.get((bucket, key))
            if obj is None:
                raise KeyError(f"NoSuchKey: {key}")
            obj.last_modified = _ensure_utc(modified_at)

    def object_count(self) -> int:
        """Return total number of stored objects across all buckets."""
        with self._lock:
            return len(self._objects)


__all__ = [
    "FakeS3Client",
    "S3ClientProtocol",
    "S3FileStorageAdapter",
]
