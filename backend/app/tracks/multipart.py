"""Bounded streaming multipart/form-data parser using Python stdlib only (T-015 Option B).

Enforces ``MAX_UPLOAD_MB`` + multipart framing headroom incrementally while reading
``request.stream()`` so oversized payloads are rejected with HTTP ``413``
(``ErrorCode.FILE_TOO_LARGE``) before buffering unbounded bytes. Preserves uploaded file
bytes bit-for-bit (preserving exact ``file_sha256``) while parsing part headers with
stdlib ``email.parser.HeaderParser`` for RFC 2231/5987 and UTF-8 filename support.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from email import policy as email_policy
from email.message import Message
from email.parser import HeaderParser

from fastapi import Request

from app.contracts.common import ErrorCode
from app.core.errors import AppError

_MAX_HEADER_BYTES = 16_384
# RFC 2046 boundary characters: 1..70 printable non-control characters excluding quotes/backslash.
_BOUNDARY_RE = re.compile(r"^[0-9A-Za-z'()+_,\-./:=? ]{1,70}$")


@dataclass(frozen=True, slots=True)
class UploadedFilePart:
    """Extracted file field from a validated ``multipart/form-data`` request."""

    filename: str
    content: bytes
    content_type: str | None = None


def _extract_boundary(content_type: str | None) -> bytes:
    if not content_type or not content_type.strip():
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Expected multipart/form-data request.",
        )

    header_msg = Message()
    header_msg["content-type"] = content_type
    media_type = header_msg.get_content_type().lower()
    if media_type != "multipart/form-data":
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Content-Type must be multipart/form-data.",
        )

    raw_boundary = header_msg.get_param("boundary")
    if not isinstance(raw_boundary, str):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Missing multipart boundary parameter.",
        )
    boundary = raw_boundary.strip()
    if not boundary or not _BOUNDARY_RE.fullmatch(boundary):
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Invalid multipart boundary parameter.",
        )
    return boundary.encode("ascii")


def _find_next_delimiter(body: bytes, delimiter: bytes, start: int) -> tuple[int, int] | None:
    """Return ``(payload_end_index, after_delimiter_index)`` for the next boundary marker."""
    crlf_delim = b"\r\n" + delimiter
    lf_delim = b"\n" + delimiter

    crlf_pos = body.find(crlf_delim, start)
    lf_pos = body.find(lf_delim, start)

    candidates: list[tuple[int, int]] = []
    if crlf_pos != -1:
        candidates.append((crlf_pos, crlf_pos + len(crlf_delim)))
    if lf_pos != -1:
        candidates.append((lf_pos, lf_pos + len(lf_delim)))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0]


def _parse_part_headers(raw_header_bytes: bytes) -> Message:
    if len(raw_header_bytes) > _MAX_HEADER_BYTES:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Multipart part headers exceed maximum allowed size.",
        )
    try:
        header_text = raw_header_bytes.decode("utf-8")
    except UnicodeDecodeError:
        header_text = raw_header_bytes.decode("latin-1")

    parser = HeaderParser(policy=email_policy.default)
    return parser.parsestr(header_text + "\r\n\r\n")


def parse_multipart_bytes(
    body: bytes,
    *,
    content_type: str | None,
    max_file_bytes: int,
    max_upload_mb: int,
    field_name: str = "file",
    max_parts: int = 16,
) -> UploadedFilePart:
    """Parse a bounded ``multipart/form-data`` body and extract the single required file part."""
    boundary = _extract_boundary(content_type)
    if not body:
        raise AppError(
            status_code=422,
            code=ErrorCode.EMPTY_FILE.value,
            message="Upload request body is empty.",
        )

    delimiter = b"--" + boundary
    if body.startswith(delimiter):
        cursor = len(delimiter)
    else:
        found_first = _find_next_delimiter(body, delimiter, 0)
        if found_first is None:
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message="Malformed multipart payload: opening boundary not found.",
            )
        cursor = found_first[1]

    extracted: UploadedFilePart | None = None
    part_count = 0
    saw_closing_boundary = False

    while cursor < len(body):
        if body[cursor : cursor + 2] == b"--":
            saw_closing_boundary = True
            break

        # Skip optional horizontal whitespace after boundary before line ending (RFC 2046).
        while cursor < len(body) and body[cursor : cursor + 1] in (b" ", b"\t"):
            cursor += 1

        if body[cursor : cursor + 2] == b"\r\n":
            cursor += 2
        elif body[cursor : cursor + 1] == b"\n":
            cursor += 1
        else:
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message="Malformed multipart payload: expected newline after boundary.",
            )

        part_count += 1
        if part_count > max_parts:
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message="Multipart upload contains too many form fields.",
            )

        crlf_sep = body.find(b"\r\n\r\n", cursor)
        lf_sep = body.find(b"\n\n", cursor)
        if crlf_sep != -1 and (lf_sep == -1 or crlf_sep < lf_sep):
            header_end = crlf_sep
            payload_start = crlf_sep + 4
        elif lf_sep != -1:
            header_end = lf_sep
            payload_start = lf_sep + 2
        else:
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message="Malformed multipart payload: missing part header terminator.",
            )

        next_delim = _find_next_delimiter(body, delimiter, payload_start)
        if next_delim is None:
            raise AppError(
                status_code=422,
                code=ErrorCode.VALIDATION_ERROR.value,
                message="Malformed multipart payload: closing boundary not found.",
            )
        payload_end, next_cursor = next_delim

        headers = _parse_part_headers(body[cursor:header_end])
        disposition = headers.get_content_disposition()
        part_field = headers.get_param("name", header="content-disposition")
        if disposition == "form-data" and isinstance(part_field, str) and part_field == field_name:
            if extracted is not None:
                raise AppError(
                    status_code=422,
                    code=ErrorCode.VALIDATION_ERROR.value,
                    message=f"Multipart upload must include only a single '{field_name}' field.",
                )
            file_bytes = body[payload_start:payload_end]
            if len(file_bytes) > max_file_bytes:
                raise AppError(
                    status_code=413,
                    code=ErrorCode.FILE_TOO_LARGE.value,
                    message=f"Track file exceeds maximum allowed size of {max_upload_mb} MB.",
                )
            raw_filename = headers.get_filename()
            part_content_type = headers.get_content_type() if "content-type" in headers else None
            extracted = UploadedFilePart(
                filename=raw_filename if isinstance(raw_filename, str) else "",
                content=file_bytes,
                content_type=part_content_type,
            )

        cursor = next_cursor

    if not saw_closing_boundary:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message="Malformed multipart payload: missing closing boundary.",
        )
    if extracted is None:
        raise AppError(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR.value,
            message=f"Missing required multipart form field '{field_name}'.",
        )
    return extracted


async def parse_multipart_upload(
    request: Request,
    *,
    max_upload_mb: int,
    overhead_bytes: int = 262_144,
    field_name: str = "file",
    max_parts: int = 16,
) -> UploadedFilePart:
    """Stream and parse a bounded ``multipart/form-data`` file upload from a FastAPI ``Request``."""
    content_type = request.headers.get("content-type")
    # Validate Content-Type & boundary before reading the request body.
    _extract_boundary(content_type)

    max_file_bytes = max_upload_mb * 1024 * 1024
    max_body_bytes = max_file_bytes + overhead_bytes

    content_length_raw = request.headers.get("content-length")
    if content_length_raw is not None:
        try:
            declared_length = int(content_length_raw.strip())
        except ValueError as exc:
            raise AppError(
                status_code=400,
                code=ErrorCode.BAD_REQUEST.value,
                message="Invalid Content-Length header.",
            ) from exc
        if declared_length < 0:
            raise AppError(
                status_code=400,
                code=ErrorCode.BAD_REQUEST.value,
                message="Invalid Content-Length header.",
            )
        if declared_length > max_body_bytes:
            raise AppError(
                status_code=413,
                code=ErrorCode.FILE_TOO_LARGE.value,
                message=f"Track file exceeds maximum allowed size of {max_upload_mb} MB.",
            )

    buffer = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buffer) + len(chunk) > max_body_bytes:
            raise AppError(
                status_code=413,
                code=ErrorCode.FILE_TOO_LARGE.value,
                message=f"Track file exceeds maximum allowed size of {max_upload_mb} MB.",
            )
        buffer.extend(chunk)

    return parse_multipart_bytes(
        bytes(buffer),
        content_type=content_type,
        max_file_bytes=max_file_bytes,
        max_upload_mb=max_upload_mb,
        field_name=field_name,
        max_parts=max_parts,
    )


__all__ = [
    "UploadedFilePart",
    "parse_multipart_bytes",
    "parse_multipart_upload",
]
