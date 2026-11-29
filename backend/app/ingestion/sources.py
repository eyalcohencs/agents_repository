"""Batch-import TrackSource adapters (local directory, S3-compatible, and test fake, FR-013)."""

from __future__ import annotations

import importlib
import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import cast

from app.contracts.common import BatchImportSource
from app.contracts.protocols import TrackSource, TrackSourceEntry
from app.ingestion.config import IngestionSettings, get_ingestion_settings
from app.integrations.storage.s3 import S3ClientProtocol

logger = logging.getLogger(__name__)


class TrackSourceError(RuntimeError):
    """Raised when listing or reading from a batch ``TrackSource`` fails."""


class TrackSourceUnsupportedEntryError(TrackSourceError):
    """Raised when a discovered entry is not a regular readable track file (e.g. symlink)."""


def _validate_relative_source_ref(source_ref: str) -> PurePosixPath:
    if not isinstance(source_ref, str) or not source_ref.strip():
        raise TrackSourceError("Batch track source_ref must be a non-empty relative path.")
    if "\\" in source_ref or "\x00" in source_ref:
        raise TrackSourceError("Batch track source_ref contains disallowed characters.")
    posix = PurePosixPath(source_ref)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        raise TrackSourceError("Batch track source_ref must not traverse directories.")
    return posix


class LocalDirectoryTrackSource:
    """``TrackSource`` reading candidate files from ``LOCAL_TRACKS_DIR`` (``source='server'``)."""

    source_kind: BatchImportSource = "server"

    def __init__(self, directory: str | Path, *, recursive: bool = False) -> None:
        self._directory = Path(directory)
        self._recursive = recursive

    @property
    def directory(self) -> Path:
        """Return the configured local tracks root directory."""
        return self._directory

    def list_tracks(self) -> Sequence[TrackSourceEntry]:
        """List candidate files in the configured local directory sorted deterministically."""
        root = self._directory
        if not root.exists():
            raise TrackSourceError(f"Local tracks directory does not exist: {root}")
        if not root.is_dir():
            raise TrackSourceError(f"Local tracks path is not a directory: {root}")
        if not os.access(root, os.R_OK | os.X_OK):
            raise TrackSourceError(f"Local tracks directory is not readable: {root}")

        try:
            resolved_root = root.resolve()
            iterator = sorted(root.rglob("*") if self._recursive else root.iterdir())
            entries: list[TrackSourceEntry] = []
            for path in iterator:
                if path.name.startswith("."):
                    continue
                if path.is_dir() and not path.is_symlink():
                    continue
                rel_ref = path.relative_to(root).as_posix()
                size_bytes: int | None = None
                if not path.is_symlink():
                    if not path.resolve().is_relative_to(resolved_root):
                        continue
                    size_bytes = path.stat().st_size
                entries.append(
                    TrackSourceEntry(
                        source_ref=rel_ref,
                        filename=path.name,
                        size_bytes=size_bytes,
                    )
                )
        except OSError as exc:
            logger.warning("Failed to list local tracks directory: %s", type(exc).__name__)
            raise TrackSourceError("Failed to scan local tracks directory.") from exc

        entries.sort(key=lambda item: item.source_ref)
        return tuple(entries)

    def open_track_bytes(self, source_ref: str) -> bytes:
        """Safely read raw bytes for a relative file inside the local tracks directory."""
        rel_path = _validate_relative_source_ref(source_ref)
        root = self._directory
        if not root.exists() or not root.is_dir():
            raise TrackSourceError("Local tracks directory is unavailable.")

        target = root.joinpath(*rel_path.parts)
        if target.is_symlink():
            raise TrackSourceUnsupportedEntryError("Symlink track entries are not allowed.")

        try:
            resolved_root = root.resolve()
            resolved_target = target.resolve()
        except OSError as exc:
            raise TrackSourceError("Failed to resolve local track path.") from exc

        if not resolved_target.is_relative_to(resolved_root):
            raise TrackSourceError("Track source_ref escapes the configured local directory.")
        if not resolved_target.is_file():
            raise TrackSourceError(f"Track file not found: {source_ref}")

        try:
            return resolved_target.read_bytes()
        except OSError as exc:
            logger.warning("Failed to read local track file %s: %s", source_ref, type(exc).__name__)
            raise TrackSourceError(f"Failed to read track file '{source_ref}'.") from exc


class S3TrackSource:
    """``TrackSource`` reading candidate files from an S3-compatible bucket (``source='cloud'``)."""

    source_kind: BatchImportSource = "cloud"

    def __init__(
        self,
        client: S3ClientProtocol,
        *,
        bucket: str,
        prefix: str = "",
    ) -> None:
        cleaned_bucket = bucket.strip()
        if not cleaned_bucket:
            raise TrackSourceError("Batch S3 bucket name must not be empty.")
        self._client = client
        self._bucket = cleaned_bucket
        self._prefix = prefix.strip().strip("/")

    @property
    def bucket(self) -> str:
        """Return the configured S3 bucket name."""
        return self._bucket

    @property
    def prefix(self) -> str:
        """Return the normalized S3 key prefix."""
        return self._prefix

    def list_tracks(self) -> Sequence[TrackSourceEntry]:
        """List all non-directory objects under the configured S3 prefix across all pages."""
        full_prefix = f"{self._prefix}/" if self._prefix else ""
        entries: list[TrackSourceEntry] = []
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
                logger.warning("S3 batch list_objects_v2 failed: %s", type(exc).__name__)
                raise TrackSourceError("Failed to list track files from cloud storage.") from exc

            contents = response.get("Contents") or ()
            for item in contents:
                if not isinstance(item, Mapping):
                    continue
                raw_key = item.get("Key")
                if not isinstance(raw_key, str) or not raw_key or raw_key.endswith("/"):
                    continue
                filename = raw_key.rsplit("/", 1)[-1]
                if not filename or filename.startswith("."):
                    continue
                raw_size = item.get("Size")
                size_bytes = (
                    int(raw_size)
                    if isinstance(raw_size, int) and not isinstance(raw_size, bool)
                    else None
                )
                entries.append(
                    TrackSourceEntry(
                        source_ref=raw_key,
                        filename=filename,
                        size_bytes=size_bytes,
                    )
                )

            if not response.get("IsTruncated"):
                break
            next_token = response.get("NextContinuationToken")
            if not isinstance(next_token, str) or not next_token:
                break
            continuation_token = next_token

        entries.sort(key=lambda item: item.source_ref)
        return tuple(entries)

    def open_track_bytes(self, source_ref: str) -> bytes:
        """Read object bytes from S3 for ``source_ref``."""
        if not isinstance(source_ref, str) or not source_ref.strip():
            raise TrackSourceError("Cloud track source_ref must be a non-empty key.")
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=source_ref)
        except Exception as exc:
            logger.warning("S3 batch get_object failed for %s: %s", source_ref, type(exc).__name__)
            raise TrackSourceError(f"Failed to read cloud track '{source_ref}'.") from exc

        body = response.get("Body")
        if isinstance(body, bytes):
            return body
        read_fn = getattr(body, "read", None)
        if callable(read_fn):
            try:
                raw_bytes = read_fn()
            except Exception as exc:
                raise TrackSourceError(f"Failed to stream cloud track '{source_ref}'.") from exc
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    close_fn()
            if isinstance(raw_bytes, bytes):
                return raw_bytes
        raise TrackSourceError(f"Cloud storage returned an invalid payload for '{source_ref}'.")


class InMemoryTrackSource:
    """Deterministic in-memory ``TrackSource`` fake with fault injection for tests."""

    def __init__(
        self,
        files: Mapping[str, bytes] | None = None,
        *,
        source_kind: BatchImportSource = "server",
    ) -> None:
        self.source_kind: BatchImportSource = source_kind
        self._files: dict[str, bytes] = dict(files or {})
        self.fail_list_with: Exception | None = None
        self.fail_open_with: Exception | None = None
        self.fail_open_refs: dict[str, Exception] = {}

    def put(self, source_ref: str, content: bytes) -> None:
        """Add or overwrite an in-memory file entry."""
        self._files[source_ref] = content

    def list_tracks(self) -> Sequence[TrackSourceEntry]:
        if self.fail_list_with is not None:
            raise self.fail_list_with
        entries = [
            TrackSourceEntry(
                source_ref=ref,
                filename=ref.rsplit("/", 1)[-1],
                size_bytes=len(data),
            )
            for ref, data in sorted(self._files.items())
        ]
        return tuple(entries)

    def open_track_bytes(self, source_ref: str) -> bytes:
        if self.fail_open_with is not None:
            raise self.fail_open_with
        if source_ref in self.fail_open_refs:
            raise self.fail_open_refs[source_ref]
        if source_ref not in self._files:
            raise TrackSourceError(f"Track '{source_ref}' not found in InMemoryTrackSource.")
        return self._files[source_ref]


def _create_batch_s3_client(settings: IngestionSettings) -> S3ClientProtocol:
    try:
        boto3_module = importlib.import_module("boto3")
    except ImportError as exc:
        raise TrackSourceError(
            "boto3 must be installed to use S3TrackSource without an injected client."
        ) from exc

    client_factory = getattr(boto3_module, "client", None)
    if not callable(client_factory):
        raise TrackSourceError("Installed boto3 module does not expose client().")

    client = client_factory(
        "s3",
        region_name=settings.batch_s3_region,
        endpoint_url=settings.batch_s3_endpoint_url,
    )
    return cast(S3ClientProtocol, client)


def create_track_source(
    source: BatchImportSource,
    *,
    ingestion_settings: IngestionSettings | None = None,
    s3_client: S3ClientProtocol | None = None,
) -> TrackSource:
    """Build the configured ``TrackSource`` adapter for ``'server'`` or ``'cloud'``."""
    settings = ingestion_settings or get_ingestion_settings()
    if source == "server":
        return LocalDirectoryTrackSource(
            settings.local_tracks_dir,
            recursive=settings.local_tracks_recursive,
        )
    if source == "cloud":
        if not settings.batch_s3_bucket:
            raise TrackSourceError("BATCH_S3_BUCKET must be configured for cloud batch imports.")
        client = s3_client if s3_client is not None else _create_batch_s3_client(settings)
        return S3TrackSource(
            client,
            bucket=settings.batch_s3_bucket,
            prefix=settings.batch_s3_prefix,
        )
    raise TrackSourceError(f"Unsupported batch import source: {source!r}.")


__all__ = [
    "InMemoryTrackSource",
    "LocalDirectoryTrackSource",
    "S3TrackSource",
    "TrackSourceError",
    "TrackSourceUnsupportedEntryError",
    "create_track_source",
]
