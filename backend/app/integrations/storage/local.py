"""Durable local filesystem implementation of ``FileStorageAdapter`` (AC-91, AC-92)."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from app.contracts.protocols import StoredFileInfo, StoredFileRef
from app.integrations.storage.errors import (
    InvalidStorageKeyError,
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

_DIR_FSYNC_IGNORED_ERRNOS: frozenset[int] = frozenset({errno.EINVAL, errno.EBADF, errno.EPERM})


def _fsync_directory(directory: Path) -> None:
    """Flush directory metadata to disk, tolerating only unsupported-FS errnos."""
    open_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(directory), open_flags)
    except OSError as exc:
        if exc.errno in _DIR_FSYNC_IGNORED_ERRNOS:
            logger.debug("Directory open for fsync unsupported on filesystem: errno=%s", exc.errno)
            return
        raise

    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno in _DIR_FSYNC_IGNORED_ERRNOS:
            logger.debug("Directory fsync unsupported on filesystem: errno=%s", exc.errno)
            return
        raise
    finally:
        os.close(dir_fd)


class LocalFileStorageAdapter:
    """Durable local-volume file storage with atomic publish and path-traversal guards.

    Writes follow the AC-91 sequence:
    temp file in destination dir -> ``flush()`` + ``os.fsync(file_fd)`` -> close ->
    ``os.replace(tmp_path, target_path)`` -> ``os.fsync(dir_fd)``.
    """

    def __init__(self, root_dir: str | Path, *, create_root: bool = True) -> None:
        raw_root = Path(root_dir)
        try:
            if create_root:
                raw_root.mkdir(parents=True, exist_ok=True)
            resolved_root = raw_root.resolve(strict=True)
        except OSError as exc:
            raise StorageConfigurationError(
                "Upload storage root directory is unavailable."
            ) from exc

        if not resolved_root.is_dir():
            raise StorageConfigurationError("Upload storage root path is not a directory.")
        self._root: Path = resolved_root

    @property
    def root_dir(self) -> Path:
        """Return the resolved canonical storage root directory."""
        return self._root

    def _assert_within_root(self, candidate: Path, *, allow_root: bool = False) -> Path:
        """Ensure resolved path stays strictly inside the canonical storage root."""
        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(self._root):
            raise InvalidStorageKeyError("Storage key resolves outside storage root.")
        if not allow_root and resolved == self._root:
            raise InvalidStorageKeyError("Storage key must reference a file inside storage root.")
        return resolved

    def _resolve_target_path(self, key: str, *, allow_tmp_prefix: bool = False) -> Path:
        """Validate ``key`` and verify no existing component or symlink escapes root."""
        segments = validate_storage_key(key, allow_tmp_prefix=allow_tmp_prefix)

        current = self._root
        for segment in segments:
            current = current / segment
            if current.is_symlink():
                # Reject any symlink that resolves outside the canonical storage root.
                self._assert_within_root(current, allow_root=False)

        self._assert_within_root(current, allow_root=False)
        return current

    def put_durable(self, key: str, data: bytes) -> StoredFileRef:
        """Durably write ``data`` to ``key`` via temp-file fsync, atomic replace, and dir fsync."""
        if not isinstance(data, bytes):
            raise TypeError("Storage payload data must be bytes.")

        target_path = self._resolve_target_path(key, allow_tmp_prefix=False)
        parent_dir = target_path.parent
        tmp_path: Path | None = None

        try:
            parent_dir.mkdir(parents=True, exist_ok=True)
            self._assert_within_root(parent_dir, allow_root=True)
            if target_path.is_symlink():
                self._assert_within_root(target_path, allow_root=False)
            if target_path.exists() and target_path.is_dir():
                raise StorageWriteError("Storage target path is a directory.")

            tmp_path = parent_dir / f"{TMP_FILE_PREFIX}{uuid4().hex}"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            file_fd = os.open(str(tmp_path), flags, 0o600)
            try:
                handle = os.fdopen(file_fd, "wb")
            except Exception:
                os.close(file_fd)
                raise
            with handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(tmp_path, target_path)
            tmp_path = None
            _fsync_directory(parent_dir)
        except StorageError:
            if tmp_path is not None:
                self._best_effort_unlink(tmp_path)
            raise
        except OSError as exc:
            if tmp_path is not None:
                self._best_effort_unlink(tmp_path)
            logger.warning("Local durable storage write failed: errno=%s", exc.errno)
            raise StorageWriteError() from exc
        except Exception as exc:
            if tmp_path is not None:
                self._best_effort_unlink(tmp_path)
            logger.warning("Local durable storage write failed unexpectedly")
            raise StorageWriteError() from exc

        digest = hashlib.sha256(data).hexdigest()
        return StoredFileRef(key=key, size_bytes=len(data), sha256=digest)

    def read_bytes(self, key: str) -> bytes:
        """Read previously published bytes for ``key``."""
        target_path = self._resolve_target_path(key, allow_tmp_prefix=False)
        if target_path.is_dir():
            raise StorageObjectNotFoundError()
        try:
            return target_path.read_bytes()
        except FileNotFoundError as exc:
            raise StorageObjectNotFoundError() from exc
        except OSError as exc:
            logger.warning("Local storage read failed: errno=%s", exc.errno)
            raise StorageError("Failed to read file from storage.") from exc

    def delete_if_exists(self, key: str) -> bool:
        """Delete ``key`` if present, returning ``True`` when removed and ``False`` otherwise."""
        target_path = self._resolve_target_path(key, allow_tmp_prefix=False)
        if target_path.is_dir() and not target_path.is_symlink():
            raise StorageError("Cannot delete a storage directory as an object.")
        try:
            target_path.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            logger.warning("Local storage delete failed: errno=%s", exc.errno)
            raise StorageError("Failed to delete file from storage.") from exc

    def list_keys(self, *, prefix: str = "") -> Sequence[StoredFileInfo]:
        """List non-temporary files under ``prefix``, sorted by key with UTC timestamps."""
        validated_prefix = validate_storage_prefix(prefix)
        items: list[StoredFileInfo] = []

        for dirpath, _dirnames, filenames in os.walk(self._root, followlinks=False):
            current_dir = Path(dirpath)
            for filename in filenames:
                if filename.startswith(TMP_FILE_PREFIX):
                    continue
                file_path = current_dir / filename
                if file_path.is_symlink():
                    continue
                rel_key = file_path.relative_to(self._root).as_posix()
                if validated_prefix and not rel_key.startswith(validated_prefix):
                    continue
                try:
                    stat_result = file_path.stat()
                except FileNotFoundError:
                    # File was removed concurrently while sweeping.
                    continue
                modified_at = datetime.fromtimestamp(stat_result.st_mtime, tz=UTC)
                items.append(
                    StoredFileInfo(
                        key=rel_key,
                        size_bytes=stat_result.st_size,
                        modified_at=modified_at,
                    )
                )

        items.sort(key=lambda info: info.key)
        return tuple(items)

    @staticmethod
    def _best_effort_unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Best-effort temp file cleanup failed")


__all__ = ["LocalFileStorageAdapter"]
