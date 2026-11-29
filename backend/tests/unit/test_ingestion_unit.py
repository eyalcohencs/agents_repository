"""Unit tests for T-014 (Ingestion config, TrackSources, PG retry, KML/GPX prep, localized mail).

Covers pure-Python validation, serialization, adapter behavior, fault injection, and
bilingual (`he` RTL / `en` LTR) email template rendering with zero Docker dependency.
"""

from __future__ import annotations

import io
import math
import smtplib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.configuration.models import (
    CONFIG_KEY_NODE_SNAP_RADIUS_M,
    CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M,
    DEFAULT_APP_CONFIG,
)
from app.contracts.common import BatchImportStatus
from app.domain.geo.models import SnappingConfig
from app.domain.geo.parser import parse_gpx, parse_kml
from app.ingestion.config import (
    IngestionSettings,
    get_ingestion_settings,
    snapping_config_from_snapshot,
    snapping_config_to_snapshot,
)
from app.ingestion.sources import (
    InMemoryTrackSource,
    LocalDirectoryTrackSource,
    S3TrackSource,
    TrackSourceError,
    TrackSourceUnsupportedEntryError,
    create_track_source,
)
from app.ingestion.sql import (
    BATCH_IMPORT_START_ADVISORY_LOCK_KEY,
    GRAPH_WRITER_ADVISORY_LOCK_KEY,
    RETRYABLE_PG_SQLSTATES,
    extract_pg_sqlstate,
    is_retryable_pg_concurrency_error,
    prepare_track_geometry,
    run_with_pg_retry,
)
from app.integrations.mail.config import MailSettings, get_mail_settings
from app.integrations.mail.sender import (
    EmailPayload,
    InMemoryMailSender,
    MailDeliveryError,
    SmtpMailSender,
    build_email_message,
)
from app.integrations.mail.templates import (
    BatchImportEmailContext,
    normalize_language,
    render_batch_import_email,
)
from app.integrations.storage.s3 import FakeS3Client
from app.workers.ingestion_jobs import build_ingestion_worker_handlers

SAMPLE_GPX_BYTES = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="OnTrackTest">
  <trk>
    <name>Carmel Ridge</name>
    <trkseg>
      <trkpt lat="32.600000" lon="35.000000"><ele>120.5</ele></trkpt>
      <trkpt lat="32.600050" lon="35.000000"><ele>121.0</ele></trkpt>
      <trkpt lat="32.600500" lon="35.000000"><ele>135.25</ele></trkpt>
      <trkpt lat="32.600540" lon="35.000000"><ele>136.0</ele></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="32.602000" lon="35.002000"></trkpt>
      <trkpt lat="32.602500" lon="35.002000"><ele>150.0</ele></trkpt>
    </trkseg>
  </trk>
</gpx>
"""

SAMPLE_KML_BYTES = b"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <Placemark>
      <name>Galilee Trail</name>
      <LineString>
        <coordinates>
          35.010000,32.610000,210.5
          35.010030,32.610000,211.0
          35.010600,32.610400,225.0
          35.010620,32.610410,226.0
        </coordinates>
      </LineString>
    </Placemark>
  </Document>
</kml>
"""


@pytest.fixture(autouse=True)
def _clear_module_settings_caches() -> Any:
    get_ingestion_settings.cache_clear()
    get_mail_settings.cache_clear()
    yield
    get_ingestion_settings.cache_clear()
    get_mail_settings.cache_clear()


# ---------------------------------------------------------------------------
# IngestionSettings & SnappingConfig snapshot helpers
# ---------------------------------------------------------------------------


def test_ingestion_settings_defaults_and_validation() -> None:
    settings = IngestionSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.local_tracks_dir == "/data/tracks"
    assert settings.local_tracks_recursive is False
    assert settings.batch_s3_bucket is None
    assert settings.batch_s3_prefix == ""
    assert settings.ingestion_db_retry_max_attempts == 3
    assert settings.ingestion_db_retry_backoff_ms == 50.0
    assert BATCH_IMPORT_START_ADVISORY_LOCK_KEY != GRAPH_WRITER_ADVISORY_LOCK_KEY

    valid = IngestionSettings(
        _env_file=None,  # type: ignore[call-arg]
        batch_s3_bucket="  ontrack-batch  ",
        batch_s3_prefix="/imports/2026/",
        batch_s3_endpoint_url="https://s3.example.test",
        ingestion_db_retry_max_attempts=5,
        ingestion_db_retry_backoff_ms=10.0,
    )
    assert valid.batch_s3_bucket == "ontrack-batch"
    assert valid.batch_s3_prefix == "imports/2026"
    assert valid.batch_s3_endpoint_url == "https://s3.example.test"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ingestion_db_retry_max_attempts": True},
        {"ingestion_db_retry_backoff_ms": False},
        {"ingestion_db_retry_backoff_ms": float("nan")},
        {"ingestion_db_retry_backoff_ms": -1.0},
        {"batch_s3_prefix": "../escape"},
        {"batch_s3_endpoint_url": "ftp://invalid.example"},
        {"batch_s3_endpoint_url": "https://bad host/x"},
        {"batch_s3_bucket": "bad bucket"},
        {"batch_s3_bucket": "bad\nbucket"},
    ],
)
def test_ingestion_settings_rejects_invalid_values(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        IngestionSettings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_snapping_config_snapshot_roundtrip_and_fallback() -> None:
    cfg = SnappingConfig(
        point_simplification_distance_m=25.0,
        node_snap_radius_m=15.0,
        default_difficulty=2,
    )
    snap = snapping_config_to_snapshot(cfg)
    assert snap == {
        "point_simplification_distance_m": 25.0,
        "node_snap_radius_m": 15.0,
    }

    restored = snapping_config_from_snapshot(snap)
    assert restored.point_simplification_distance_m == 25.0
    assert restored.node_snap_radius_m == 15.0
    assert restored.default_difficulty == 1

    # Also supports canonical uppercase app_config keys and string numbers
    from_upper = snapping_config_from_snapshot(
        {
            CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M: "30.5",
            CONFIG_KEY_NODE_SNAP_RADIUS_M: 12,
        }
    )
    assert from_upper.point_simplification_distance_m == 30.5
    assert from_upper.node_snap_radius_m == 12.0

    # Invalid / boolean / non-positive / NaN values fall back safely to canonical defaults
    from_bad = snapping_config_from_snapshot(
        {
            "point_simplification_distance_m": True,
            "node_snap_radius_m": -5.0,
        }
    )
    assert from_bad.point_simplification_distance_m == float(
        DEFAULT_APP_CONFIG[CONFIG_KEY_POINT_SIMPLIFICATION_DISTANCE_M]
    )
    assert from_bad.node_snap_radius_m == float(DEFAULT_APP_CONFIG[CONFIG_KEY_NODE_SNAP_RADIUS_M])


# ---------------------------------------------------------------------------
# Geometry preparation (AC-44 KML axis order, endpoint preservation, ele)
# ---------------------------------------------------------------------------


def test_prepare_track_geometry_gpx_preserves_endpoints_segments_and_elevation() -> None:
    parsed = parse_gpx(SAMPLE_GPX_BYTES)
    cfg = SnappingConfig(point_simplification_distance_m=20.0, node_snap_radius_m=20.0)
    prepared = prepare_track_geometry(parsed, cfg)

    assert len(prepared.reduced_track.segments) == 2
    seg0 = prepared.reduced_track.segments[0]
    seg1 = prepared.reduced_track.segments[1]

    # Segment 0: first and last source endpoints strictly preserved despite <20m tail gap
    assert seg0.points[0].lat == pytest.approx(32.600000)
    assert seg0.points[0].lon == pytest.approx(35.000000)
    assert seg0.points[-1].lat == pytest.approx(32.600540)
    assert seg0.points[-1].lon == pytest.approx(35.000000)
    # Intermediate point at ~5.5m from start dropped
    assert len(seg0.points) < len(parsed.segments[0].points)

    # Segment 1 endpoints preserved and missing ele represented as None
    assert seg1.points[0].ele is None
    assert seg1.points[-1].ele == pytest.approx(150.0)
    assert prepared.eles[0] == pytest.approx(120.5)
    assert None in prepared.eles
    assert prepared.normalized_wkt.startswith("MULTILINESTRING(")


def test_prepare_track_geometry_kml_normalizes_lon_lat_axis_order_and_endpoints() -> None:
    parsed = parse_kml(SAMPLE_KML_BYTES)
    cfg = SnappingConfig(point_simplification_distance_m=20.0, node_snap_radius_m=20.0)
    prepared = prepare_track_geometry(parsed, cfg)

    # KML uses lon,lat,ele: verify lat ~ 32.61, lon ~ 35.01 (never swapped!)
    assert all(32.60 <= lat <= 32.62 for lat in prepared.lats)
    assert all(35.00 <= lon <= 35.02 for lon in prepared.lons)
    assert prepared.lats[0] == pytest.approx(32.610000)
    assert prepared.lons[0] == pytest.approx(35.010000)
    assert prepared.lats[-1] == pytest.approx(32.610410)
    assert prepared.lons[-1] == pytest.approx(35.010620)
    assert prepared.eles[0] == pytest.approx(210.5)
    assert prepared.eles[-1] == pytest.approx(226.0)


# ---------------------------------------------------------------------------
# PostgreSQL concurrency retry helpers (40P01 / 40001)
# ---------------------------------------------------------------------------


class _FakePgError(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        self.sqlstate = sqlstate
        super().__init__(f"pg error {sqlstate}")


class _FakeWrappedError(Exception):
    def __init__(self, orig: BaseException) -> None:
        self.orig = orig
        super().__init__("wrapped")


class _DummySession:
    def __enter__(self) -> _DummySession:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def begin(self) -> _DummySession:
        return self


def test_pg_sqlstate_extraction_and_retry_behavior() -> None:
    assert "40P01" in RETRYABLE_PG_SQLSTATES
    assert "40001" in RETRYABLE_PG_SQLSTATES
    assert len(RETRYABLE_PG_SQLSTATES) == 2
    deadlock = _FakeWrappedError(_FakePgError("40P01"))
    serial_err = _FakeWrappedError(_FakePgError("40001"))
    unique_err = _FakeWrappedError(_FakePgError("23505"))

    assert extract_pg_sqlstate(deadlock) == "40P01"
    assert is_retryable_pg_concurrency_error(deadlock) is True
    assert is_retryable_pg_concurrency_error(serial_err) is True
    assert is_retryable_pg_concurrency_error(unique_err) is False
    assert is_retryable_pg_concurrency_error(RuntimeError("boom")) is False

    attempts = 0
    sleeps: list[float] = []

    def _flaky_fn(_session: Any) -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _FakeWrappedError(_FakePgError("40P01"))
        return "ok"

    result = run_with_pg_retry(
        lambda: _DummySession(),  # type: ignore[arg-type,return-value]
        _flaky_fn,
        max_attempts=3,
        base_backoff_s=0.05,
        sleep_fn=sleeps.append,
    )
    assert result == "ok"
    assert attempts == 3
    assert sleeps == [pytest.approx(0.05), pytest.approx(0.10)]

    # Non-retryable error fails immediately without sleeping
    non_retry_attempts = 0
    non_retry_sleeps: list[float] = []

    def _non_retry_fn(_session: Any) -> str:
        nonlocal non_retry_attempts
        non_retry_attempts += 1
        raise unique_err

    with pytest.raises(_FakeWrappedError):
        run_with_pg_retry(
            lambda: _DummySession(),  # type: ignore[arg-type,return-value]
            _non_retry_fn,
            max_attempts=3,
            base_backoff_s=0.05,
            sleep_fn=non_retry_sleeps.append,
        )
    assert non_retry_attempts == 1
    assert non_retry_sleeps == []

    # Invalid retry arguments rejected
    with pytest.raises(ValueError):
        run_with_pg_retry(lambda: _DummySession(), lambda _s: None, max_attempts=0)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        run_with_pg_retry(lambda: _DummySession(), lambda _s: None, max_attempts=True)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError):
        run_with_pg_retry(lambda: _DummySession(), lambda _s: None, base_backoff_s=math.nan)  # type: ignore[arg-type,return-value]


# ---------------------------------------------------------------------------
# TrackSource adapters (LocalDirectory, S3, InMemory, factory)
# ---------------------------------------------------------------------------


def test_local_directory_track_source_listing_reading_and_security(tmp_path: Path) -> None:
    (tmp_path / "b.kml").write_bytes(SAMPLE_KML_BYTES)
    (tmp_path / "a.gpx").write_bytes(SAMPLE_GPX_BYTES)
    (tmp_path / "legacy.twl").write_bytes(b"twl-data")
    (tmp_path / ".hidden.gpx").write_bytes(SAMPLE_GPX_BYTES)
    sub = tmp_path / "nested"
    sub.mkdir()
    (sub / "c.gpx").write_bytes(SAMPLE_GPX_BYTES)

    # Non-recursive skips hidden files and subdirectories
    src = LocalDirectoryTrackSource(tmp_path, recursive=False)
    entries = src.list_tracks()
    assert [e.source_ref for e in entries] == ["a.gpx", "b.kml", "legacy.twl"]
    assert src.open_track_bytes("a.gpx") == SAMPLE_GPX_BYTES

    # Recursive includes nested files
    rec_src = LocalDirectoryTrackSource(tmp_path, recursive=True)
    rec_entries = rec_src.list_tracks()
    assert [e.source_ref for e in rec_entries] == ["a.gpx", "b.kml", "legacy.twl", "nested/c.gpx"]
    assert rec_src.open_track_bytes("nested/c.gpx") == SAMPLE_GPX_BYTES

    # Traversal and control chars rejected
    for bad_ref in ("", "../outside.gpx", "/etc/passwd", "a\\b.gpx", "a\x00.gpx"):
        with pytest.raises(TrackSourceError):
            src.open_track_bytes(bad_ref)

    # Symlink rejected with TrackSourceUnsupportedEntryError
    sym = tmp_path / "link.gpx"
    sym.symlink_to(tmp_path / "a.gpx")
    with pytest.raises(TrackSourceUnsupportedEntryError):
        src.open_track_bytes("link.gpx")

    # Missing directory raises TrackSourceError
    with pytest.raises(TrackSourceError):
        LocalDirectoryTrackSource(tmp_path / "does-not-exist").list_tracks()


def test_s3_track_source_pagination_and_errors() -> None:
    class _PaginatedFakeS3:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {
                "batch/a.gpx": SAMPLE_GPX_BYTES,
                "batch/b.kml": SAMPLE_KML_BYTES,
                "batch/c.twl": b"twl",
            }
            self.list_calls = 0

        def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> dict[str, Any]:
            _ = Bucket
            self.objects[Key] = Body
            return {}

        def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            _ = Bucket
            if Key not in self.objects:
                raise KeyError(Key)
            return {"Body": io.BytesIO(self.objects[Key])}

        def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            _ = (Bucket, Key)
            return {}

        def list_objects_v2(
            self,
            *,
            Bucket: str,
            Prefix: str = "",
            ContinuationToken: str | None = None,
        ) -> dict[str, Any]:
            _ = (Bucket, Prefix)
            self.list_calls += 1
            if ContinuationToken is None:
                return {
                    "Contents": [
                        {"Key": "batch/", "Size": 0},
                        {"Key": "batch/.hidden.gpx", "Size": 10},
                        {"Key": "batch/b.kml", "Size": len(SAMPLE_KML_BYTES)},
                    ],
                    "IsTruncated": True,
                    "NextContinuationToken": "page-2",
                }
            return {
                "Contents": [
                    {"Key": "batch/a.gpx", "Size": len(SAMPLE_GPX_BYTES)},
                    {"Key": "batch/c.twl", "Size": 3},
                ],
                "IsTruncated": False,
            }

    fake = _PaginatedFakeS3()
    src = S3TrackSource(fake, bucket="tracks-bucket", prefix="/batch/")
    entries = src.list_tracks()
    assert fake.list_calls == 2
    assert [e.source_ref for e in entries] == ["batch/a.gpx", "batch/b.kml", "batch/c.twl"]
    assert src.open_track_bytes("batch/a.gpx") == SAMPLE_GPX_BYTES

    with pytest.raises(TrackSourceError):
        src.open_track_bytes("batch/missing.gpx")

    with pytest.raises(TrackSourceError):
        S3TrackSource(fake, bucket="   ")


def test_in_memory_source_and_create_track_source_factory(tmp_path: Path) -> None:
    mem = InMemoryTrackSource({"b.kml": SAMPLE_KML_BYTES, "a.gpx": SAMPLE_GPX_BYTES})
    assert [e.source_ref for e in mem.list_tracks()] == ["a.gpx", "b.kml"]
    assert mem.open_track_bytes("b.kml") == SAMPLE_KML_BYTES

    mem.fail_open_refs["a.gpx"] = TrackSourceError("boom")
    with pytest.raises(TrackSourceError):
        mem.open_track_bytes("a.gpx")

    mem.fail_list_with = TrackSourceError("scan failed")
    with pytest.raises(TrackSourceError):
        mem.list_tracks()

    # Factory for server and cloud
    server_settings = IngestionSettings(
        _env_file=None,  # type: ignore[call-arg]
        local_tracks_dir=str(tmp_path),
    )
    server_src = create_track_source("server", ingestion_settings=server_settings)
    assert isinstance(server_src, LocalDirectoryTrackSource)

    with pytest.raises(TrackSourceError):
        create_track_source("cloud", ingestion_settings=server_settings)

    cloud_settings = IngestionSettings(
        _env_file=None,  # type: ignore[call-arg]
        batch_s3_bucket="my-tracks",
        batch_s3_prefix="seed",
    )
    cloud_src = create_track_source(
        "cloud",
        ingestion_settings=cloud_settings,
        s3_client=FakeS3Client(),
    )
    assert isinstance(cloud_src, S3TrackSource)
    assert cloud_src.bucket == "my-tracks"
    assert cloud_src.prefix == "seed"


# ---------------------------------------------------------------------------
# MailSettings, localized templates (AC-45 & AC-111), and MailSenders
# ---------------------------------------------------------------------------


def test_mail_settings_validation() -> None:
    defaults = MailSettings(_env_file=None)  # type: ignore[call-arg]
    assert defaults.smtp_host == "localhost"
    assert defaults.smtp_port == 587
    assert defaults.smtp_use_tls is True
    assert defaults.smtp_use_ssl is False

    for bad_kwargs in (
        {"smtp_use_tls": True, "smtp_use_ssl": True},
        {"smtp_port": True},
        {"smtp_timeout_s": False},
        {"smtp_timeout_s": float("inf")},
        {"smtp_host": "smtp.example.com\r\nBcc: evil@test"},
        {"smtp_from_email": "not-an-email"},
        {"smtp_from_email": "noreply@ontrack.local\nBcc: x@y.z"},
    ):
        with pytest.raises(ValidationError):
            MailSettings(_env_file=None, **bad_kwargs)  # type: ignore[call-arg]


def test_render_batch_import_email_hebrew_rtl_and_english_ltr() -> None:
    batch_id = uuid4()
    started = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 6, 1, 10, 2, 15, tzinfo=UTC)

    success_ctx = BatchImportEmailContext(
        batch_id=batch_id,
        source="server",
        status=BatchImportStatus.COMPLETED,
        total_files=5,
        imported_count=4,
        skipped_count=1,
        failed_count=0,
        started_at=started,
        finished_at=finished,
        duration_seconds=135.0,
        recipient_name="<Admin & Co>",
    )

    he_mail = render_batch_import_email(success_ctx, language="he")
    assert he_mail.language == "he"
    assert 'lang="he" dir="rtl"' in he_mail.html_body
    assert "direction:rtl" in he_mail.html_body
    assert "text-align:right" in he_mail.html_body
    assert "ייבוא מסלולים אצווה הושלם" in he_mail.subject
    assert "&lt;Admin &amp; Co&gt;" in he_mail.html_body
    assert str(batch_id) in he_mail.text_body
    assert "2 דקות ו-15 שניות" in he_mail.text_body

    en_mail = render_batch_import_email(success_ctx, language="en")
    assert en_mail.language == "en"
    assert 'lang="en" dir="ltr"' in en_mail.html_body
    assert "direction:ltr" in en_mail.html_body
    assert "text-align:left" in en_mail.html_body
    assert "Batch Track Import Completed" in en_mail.subject
    assert "2m 15s" in en_mail.text_body

    # Early source-scan failure (total_files == 0) in both languages
    scan_fail_ctx = BatchImportEmailContext(
        batch_id=batch_id,
        source="cloud",
        status=BatchImportStatus.FAILED,
        total_files=0,
        imported_count=0,
        skipped_count=0,
        failed_count=0,
        started_at=started,
        finished_at=started,
        duration_seconds=0.4,
    )
    he_fail = render_batch_import_email(scan_fail_ctx, language="he")
    assert "נכשל" in he_fail.subject
    assert "סריקת מקור הקבצים נכשלה" in he_fail.text_body

    en_fail = render_batch_import_email(scan_fail_ctx, language="en")
    assert "Failed" in en_fail.subject
    assert "Scanning the track source failed" in en_fail.text_body

    # Unknown language falls back safely to default ('he')
    assert normalize_language("fr") == "he"
    assert normalize_language(None) == "he"


def test_email_message_header_injection_guard_and_senders() -> None:
    good_payload = EmailPayload(
        to_email="admin@ontrack.local",
        subject="OnTrack Batch Done",
        text_body="Summary text",
        html_body="<html dir='ltr'><body>Summary</body></html>",
        language="en",
    )
    msg = build_email_message(good_payload, default_from="noreply@ontrack.local")
    assert msg["To"] == "admin@ontrack.local"
    assert msg["From"] == "noreply@ontrack.local"
    assert msg["Content-Language"] == "en"
    assert msg.is_multipart()

    # Reject CRLF header injection
    bad_payload = EmailPayload(
        to_email="admin@ontrack.local\r\nBcc: attacker@evil.test",
        subject="Normal",
        text_body="x",
        html_body="<p>x</p>",
        language="en",
    )
    with pytest.raises(ValueError, match="control or newline"):
        build_email_message(bad_payload, default_from="noreply@ontrack.local")

    # InMemoryMailSender fault injection
    mem_sender = InMemoryMailSender()
    mem_sender.fail_next_count = 1
    with pytest.raises(MailDeliveryError):
        mem_sender.send(good_payload)
    assert len(mem_sender.sent_payloads) == 0

    mem_sender.send(good_payload)
    assert len(mem_sender.sent_payloads) == 1
    assert len(mem_sender.sent_messages) == 1

    # SmtpMailSender TLS + login + error wrapping
    smtp_settings = MailSettings(
        _env_file=None,  # type: ignore[call-arg]
        smtp_host="smtp.test.local",
        smtp_port=587,
        smtp_username="mailer",
        smtp_password="secret",
        smtp_use_tls=True,
        smtp_use_ssl=False,
    )
    smtp_sender = SmtpMailSender(smtp_settings)
    mock_smtp_cm = MagicMock()
    mock_smtp_conn = MagicMock()
    mock_smtp_cm.__enter__.return_value = mock_smtp_conn
    with patch("app.integrations.mail.sender.smtplib.SMTP", return_value=mock_smtp_cm) as ctor:
        smtp_sender.send(good_payload)
        ctor.assert_called_once_with(host="smtp.test.local", port=587, timeout=15.0)
        mock_smtp_conn.starttls.assert_called_once()
        mock_smtp_conn.login.assert_called_once_with("mailer", "secret")
        mock_smtp_conn.send_message.assert_called_once()

    with (
        patch(
            "app.integrations.mail.sender.smtplib.SMTP",
            side_effect=smtplib.SMTPConnectError(421, b"Service unavailable"),
        ),
        pytest.raises(MailDeliveryError),
    ):
        smtp_sender.send(good_payload)


def test_build_ingestion_worker_handlers_wires_all_four_callbacks() -> None:
    handlers = build_ingestion_worker_handlers(mail_sender=InMemoryMailSender())
    assert callable(handlers.on_ingest_upload)
    assert callable(handlers.on_ingest_batch_file)
    assert callable(handlers.on_send_batch_email)
    assert callable(handlers.on_reconcile)
