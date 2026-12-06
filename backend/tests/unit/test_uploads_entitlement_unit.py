"""Unit tests for T-015 (Uploads multipart streaming, sanitization, entitlement & levels).

Pure-Python tests with zero Docker dependency covering:
- TracksSettings & EligibilitySettings validation
- Bounded streaming multipart/form-data parser (Option B, AC-53 413 FILE_TOO_LARGE, UTF-8/RFC2231)
- Filename & safe display message sanitization, confirm payload fingerprints, CreditState mapping
- 6dp coord fingerprint (-0.0 == 0.0), replay payload diagnostics stripping
- ACTIVE-only contribution level boundaries (AC-100..AC-103)
- OpenAPI parity for all 5 T-015 endpoints against frozen contract app
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.contracts.common import (
    CreditState,
    ErrorCode,
    UploadStatus,
    derive_contribution_level,
)
from app.contracts.openapi_app import create_contract_openapi_app
from app.core.errors import AppError
from app.eligibility.config import EligibilitySettings, get_eligibility_settings
from app.eligibility.router import router as eligibility_router
from app.eligibility.service import (
    _sanitize_replay_payload,
    compute_coord_fingerprint,
)
from app.tracks.config import TracksSettings, get_tracks_settings
from app.tracks.multipart import parse_multipart_bytes, parse_multipart_upload
from app.tracks.router import router as tracks_router
from app.tracks.service import (
    _is_safe_display_message,
    compute_confirm_payload_fingerprint,
    derive_credit_state,
    sanitize_upload_filename,
)


@pytest.fixture(autouse=True)
def _clear_t015_caches() -> Any:
    get_tracks_settings.cache_clear()
    get_eligibility_settings.cache_clear()
    yield
    get_tracks_settings.cache_clear()
    get_eligibility_settings.cache_clear()


# ---------------------------------------------------------------------------
# Settings validation
# ---------------------------------------------------------------------------


def test_tracks_and_eligibility_settings_defaults_and_bool_rejection() -> None:
    ts = TracksSettings(_env_file=None)  # type: ignore[call-arg]
    assert ts.draft_ttl_minutes == 60
    assert ts.idempotency_ttl_hours == 24
    assert ts.multipart_overhead_bytes == 262_144
    assert ts.multipart_max_parts == 16

    es = EligibilitySettings(_env_file=None)  # type: ignore[call-arg]
    assert es.route_reservation_ttl_s == 60
    assert es.route_replay_window_s == 600

    for bad in (
        {"draft_ttl_minutes": True},
        {"idempotency_ttl_hours": False},
        {"multipart_overhead_bytes": True},
        {"multipart_max_parts": 0},
    ):
        with pytest.raises(ValidationError):
            TracksSettings(_env_file=None, **bad)  # type: ignore[call-arg]

    for bad in (
        {"route_reservation_ttl_s": True},
        {"route_replay_window_s": False},
        {"route_reservation_ttl_s": 0},
    ):
        with pytest.raises(ValidationError):
            EligibilitySettings(_env_file=None, **bad)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Bounded streaming multipart/form-data parser (Option B, AC-53)
# ---------------------------------------------------------------------------


def _make_multipart(
    boundary: str,
    *,
    filename: str = "trail.gpx",
    payload: bytes = b"<gpx/>",
    field_name: str = "file",
    extra_parts: list[tuple[str, bytes]] | None = None,
    use_lf: bool = False,
) -> tuple[str, bytes]:
    nl = b"\n" if use_lf else b"\r\n"
    b_bytes = boundary.encode("ascii")
    chunks: list[bytes] = []
    for name, val in extra_parts or []:
        chunks.append(
            b"--"
            + b_bytes
            + nl
            + f'Content-Disposition: form-data; name="{name}"'.encode()
            + nl
            + nl
            + val
            + nl
        )
    chunks.append(
        b"--"
        + b_bytes
        + nl
        + f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"'.encode()
        + nl
        + b"Content-Type: application/gpx+xml"
        + nl
        + nl
        + payload
        + nl
        + b"--"
        + b_bytes
        + b"--"
        + nl
    )
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def test_parse_multipart_bytes_preserves_exact_bytes_utf8_and_lf() -> None:
    raw_gpx = b'<?xml version="1.0"?>\r\n<gpx>\n  <trk/>\r\n</gpx>'
    ct, body = _make_multipart("----OnTrackBound123", filename="מסלול_כרמל.gpx", payload=raw_gpx)
    part = parse_multipart_bytes(body, content_type=ct, max_file_bytes=1024, max_upload_mb=1)
    assert part.filename == "מסלול_כרמל.gpx"
    assert part.content == raw_gpx
    assert part.content_type == "application/gpx+xml"

    # LF-only delimiters and extra non-file parts
    ct_lf, body_lf = _make_multipart(
        "lfbound",
        filename="trail.gpx",
        payload=b"hello\nworld",
        extra_parts=[("meta", b"ignored")],
        use_lf=True,
    )
    part_lf = parse_multipart_bytes(
        body_lf, content_type=ct_lf, max_file_bytes=1024, max_upload_mb=1
    )
    assert part_lf.content == b"hello\nworld"

    # File exceeding max_file_bytes -> 413 FILE_TOO_LARGE
    ct_big, body_big = _make_multipart("bigb", payload=b"x" * 200)
    with pytest.raises(AppError) as exc_info:
        parse_multipart_bytes(body_big, content_type=ct_big, max_file_bytes=100, max_upload_mb=1)
    assert exc_info.value.status_code == 413
    assert exc_info.value.code == ErrorCode.FILE_TOO_LARGE.value


def test_parse_multipart_bytes_rejects_malformed_inputs() -> None:
    # Missing/invalid Content-Type or boundary
    bad_cts = (
        None,
        "",
        "application/json",
        "multipart/form-data",
        "multipart/form-data; boundary=a\nb",
    )
    for bad_ct in bad_cts:
        with pytest.raises(AppError) as exc_info:
            parse_multipart_bytes(
                b"body",
                content_type=bad_ct,
                max_file_bytes=1024,
                max_upload_mb=1,
            )
        assert exc_info.value.status_code == 422

    # Empty body -> 422 EMPTY_FILE
    with pytest.raises(AppError) as exc_info:
        parse_multipart_bytes(
            b"",
            content_type="multipart/form-data; boundary=abc",
            max_file_bytes=1024,
            max_upload_mb=1,
        )
    assert exc_info.value.code == ErrorCode.EMPTY_FILE.value

    # Missing file field
    ct_missing, body_missing = _make_multipart("miss", field_name="other")
    with pytest.raises(AppError) as exc_info:
        parse_multipart_bytes(
            body_missing, content_type=ct_missing, max_file_bytes=1024, max_upload_mb=1
        )
    assert exc_info.value.status_code == 422

    # Too many parts
    ct_many, body_many = _make_multipart(
        "many",
        extra_parts=[(f"f{i}", b"1") for i in range(5)],
    )
    with pytest.raises(AppError) as exc_info:
        parse_multipart_bytes(
            body_many,
            content_type=ct_many,
            max_file_bytes=1024,
            max_upload_mb=1,
            max_parts=3,
        )
    assert exc_info.value.status_code == 422


@pytest.mark.anyio
async def test_parse_multipart_upload_enforces_bounded_streaming_413() -> None:
    class _FakeStreamingRequest:
        def __init__(self, headers: dict[str, str], chunks: list[bytes]) -> None:
            self.headers = headers
            self._chunks = chunks
            self.chunks_yielded = 0

        async def stream(self) -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                self.chunks_yielded += 1
                yield chunk

    # 1. Declared Content-Length exceeding max_body_bytes rejected BEFORE reading any chunk
    req_cl = _FakeStreamingRequest(
        headers={
            "content-type": "multipart/form-data; boundary=b1",
            "content-length": str(5 * 1024 * 1024),
        },
        chunks=[b"never-read"],
    )
    with pytest.raises(AppError) as exc_cl:
        await parse_multipart_upload(req_cl, max_upload_mb=1, overhead_bytes=4096)  # type: ignore[arg-type]
    assert exc_cl.value.status_code == 413
    assert exc_cl.value.code == ErrorCode.FILE_TOO_LARGE.value
    assert req_cl.chunks_yielded == 0

    # 2. Chunked stream (no Content-Length) aborts mid-stream once bound is exceeded
    req_stream = _FakeStreamingRequest(
        headers={"content-type": "multipart/form-data; boundary=b1"},
        chunks=[b"a" * 600_000, b"b" * 600_000, b"c" * 600_000],
    )
    with pytest.raises(AppError) as exc_st:
        await parse_multipart_upload(req_stream, max_upload_mb=1, overhead_bytes=4096)  # type: ignore[arg-type]
    assert exc_st.value.status_code == 413
    assert exc_st.value.code == ErrorCode.FILE_TOO_LARGE.value
    assert req_stream.chunks_yielded == 2  # Stopped before buffering chunk 3!


# ---------------------------------------------------------------------------
# Sanitization, fingerprints, credit states, replay payload & levels
# ---------------------------------------------------------------------------


def test_filename_and_safe_message_sanitization_and_credit_states() -> None:
    assert sanitize_upload_filename("/tmp/dir/carmel.gpx") == "carmel.gpx"
    assert sanitize_upload_filename("C:\\tracks\\מסלול.gpx") == "מסלול.gpx"

    for bad_name in ("", "   ", ".", "..", "bad\x00.gpx", "bad\n.gpx", "a" * 256):
        with pytest.raises(AppError) as exc_info:
            sanitize_upload_filename(bad_name)
        assert exc_info.value.status_code == 422

    # CreditState mapping
    assert derive_credit_state(UploadStatus.DRAFT) == CreditState.NONE
    assert derive_credit_state(UploadStatus.REJECTED) == CreditState.NONE
    assert derive_credit_state(UploadStatus.PENDING) == CreditState.PROVISIONAL
    assert derive_credit_state(UploadStatus.PROCESSING) == CreditState.PROVISIONAL
    assert derive_credit_state(UploadStatus.RETRY) == CreditState.PROVISIONAL
    assert derive_credit_state(UploadStatus.TECHNICAL_FAILED) == CreditState.PROVISIONAL
    assert derive_credit_state(UploadStatus.ACTIVE) == CreditState.PERMANENT

    # Safe display message rejects traces/SQL leaks and filesystem paths while keeping prose
    assert _is_safe_display_message("Track could not be added.") is True
    assert _is_safe_display_message("Unsupported format: GPX/KML only.") is True
    assert _is_safe_display_message("Track coordinates lat/lon are out of bounds.") is True
    assert _is_safe_display_message("Traceback (most recent call last):") is False
    assert _is_safe_display_message("psycopg.errors.UniqueViolation") is False
    assert _is_safe_display_message("line 42 failed") is False
    assert _is_safe_display_message("multi\nline") is False
    for leaked_path_msg in (
        "Failed reading /data/uploads/123/track.gpx",
        "Could not write /var/log/ontrack/worker.log",
        "Missing file /tmp/upload_99.gpx",
        "Permission denied on /tmp",
        "Cannot open /etc/passwd",
        "Failed in /home/runner/work/track.gpx",
        "Failed in /Users/dev/track.gpx",
        "Config error in /opt/ontrack/config.yml",
        "Binary /usr/local/bin/python failed",
        "Module /app/workers/app.py crashed",
        r"Read error at C:\tracks\carmel.gpx",
        "Read error at D:/uploads/carmel.gpx",
        r"Share unreachable: \\fileserver\uploads\carmel.gpx",
    ):
        assert _is_safe_display_message(leaked_path_msg) is False, leaked_path_msg

    # Confirm payload fingerprint binds both upload_id and difficulty
    u1, u2 = uuid4(), uuid4()
    fp1 = compute_confirm_payload_fingerprint(u1, 2)
    assert fp1 == compute_confirm_payload_fingerprint(u1, 2)
    assert fp1 != compute_confirm_payload_fingerprint(u1, 3)
    assert fp1 != compute_confirm_payload_fingerprint(u2, 2)


def test_coord_fingerprint_6dp_normalization_and_replay_sanitization() -> None:
    fp_pos = compute_coord_fingerprint(0.0, -0.0, 32.6000001, 35.0000004)
    fp_neg = compute_coord_fingerprint(-0.0, 0.0, 32.6000004, 35.0000001)
    assert fp_pos == fp_neg
    assert fp_pos != compute_coord_fingerprint(0.0, 0.0, 32.600010, 35.000000)

    for bad_args in (
        (91.0, 35.0, 32.6, 35.0),
        (32.6, 181.0, 32.6, 35.0),
        (math.nan, 35.0, 32.6, 35.0),
        (True, 35.0, 32.6, 35.0),
    ):
        with pytest.raises(ValueError):
            compute_coord_fingerprint(*bad_args)

    # Replay payload sanitization strips diagnostics unconditionally
    sanitized = _sanitize_replay_payload(
        {
            "route_id": uuid4(),
            "created_at": datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            "diagnostics": {"algorithm": "pgr_dijkstra", "secret_debug": True},
        }
    )
    assert sanitized["diagnostics"] is None
    assert isinstance(sanitized["route_id"], str)
    assert isinstance(sanitized["created_at"], str)


@pytest.mark.parametrize(
    ("active_count", "expected_key", "expected_label", "expected_next"),
    [
        (0, "explorer", "Explorer", "Adventurer"),
        (5, "explorer", "Explorer", "Adventurer"),
        (6, "adventurer", "Adventurer", "Trailblazer"),
        (9, "adventurer", "Adventurer", "Trailblazer"),
        (10, "trailblazer", "Trailblazer", "Trail Master"),
        (19, "trailblazer", "Trailblazer", "Trail Master"),
        (20, "trail_master", "Trail Master", None),
        (35, "trail_master", "Trail Master", None),
    ],
)
def test_ac100_ac103_contribution_level_boundaries(
    active_count: int,
    expected_key: str,
    expected_label: str,
    expected_next: str | None,
) -> None:
    info = derive_contribution_level(active_count)
    assert info.badge_key.value == expected_key
    assert info.level == expected_label
    assert info.next_level == expected_next


def test_t015_openapi_parity_with_frozen_contract() -> None:
    contract_paths = create_contract_openapi_app().openapi()["paths"]
    live_app = FastAPI()
    live_app.include_router(tracks_router)
    live_app.include_router(eligibility_router)
    live_paths = live_app.openapi()["paths"]

    expected = [
        ("/api/uploads/validate", "post"),
        ("/api/uploads/{id}/confirm", "post"),
        ("/api/uploads/{id}", "delete"),
        ("/api/me/uploads", "get"),
        ("/api/me/entitlement", "get"),
    ]
    for path, method in expected:
        assert path in live_paths
        assert method in live_paths[path]
        live_op = live_paths[path][method]["operationId"]
        assert live_op == contract_paths[path][method]["operationId"]
