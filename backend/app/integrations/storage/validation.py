"""Strict storage key and prefix validation preventing path traversal."""

from __future__ import annotations

from app.integrations.storage.errors import InvalidStorageKeyError

TMP_FILE_PREFIX = ".tmp-"


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in value)


def validate_storage_key(key: str, *, allow_tmp_prefix: bool = False) -> tuple[str, ...]:
    """Validate a logical storage key and return its path segments.

    Rejects empty keys, leading/trailing slashes, empty segments (``//``),
    backslashes, NUL bytes, ASCII control characters, ``.`` / ``..`` segments,
    and (by default) filenames starting with ``.tmp-``.
    """
    if not isinstance(key, str) or not key or not key.strip():
        raise InvalidStorageKeyError("Storage key must be a non-empty string.")
    if _has_control_chars(key):
        raise InvalidStorageKeyError("Storage key must not contain control characters.")
    if "\\" in key:
        raise InvalidStorageKeyError("Storage key must not contain backslashes.")
    if key.startswith("/") or key.endswith("/"):
        raise InvalidStorageKeyError("Storage key must be a relative path without edge slashes.")

    segments = key.split("/")
    for segment in segments:
        if not segment:
            raise InvalidStorageKeyError("Storage key must not contain empty path segments.")
        if segment in (".", ".."):
            raise InvalidStorageKeyError(
                "Storage key must not contain relative traversal segments."
            )

    if not allow_tmp_prefix and segments[-1].startswith(TMP_FILE_PREFIX):
        raise InvalidStorageKeyError("Storage key must not use the reserved temporary file prefix.")

    return tuple(segments)


def validate_storage_prefix(prefix: str) -> str:
    """Validate a logical listing prefix (empty string or safe relative prefix)."""
    if not isinstance(prefix, str):
        raise InvalidStorageKeyError("Storage prefix must be a string.")
    if prefix == "":
        return ""
    if _has_control_chars(prefix):
        raise InvalidStorageKeyError("Storage prefix must not contain control characters.")
    if "\\" in prefix:
        raise InvalidStorageKeyError("Storage prefix must not contain backslashes.")
    if prefix.startswith("/"):
        raise InvalidStorageKeyError("Storage prefix must not start with '/'.")
    if "//" in prefix:
        raise InvalidStorageKeyError("Storage prefix must not contain empty path segments.")

    trimmed = prefix.rstrip("/")
    if not trimmed:
        raise InvalidStorageKeyError("Storage prefix must not consist solely of slashes.")
    for segment in trimmed.split("/"):
        if segment in (".", ".."):
            raise InvalidStorageKeyError(
                "Storage prefix must not contain relative traversal segments."
            )
    return prefix


__all__ = [
    "TMP_FILE_PREFIX",
    "validate_storage_key",
    "validate_storage_prefix",
]
