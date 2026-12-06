"""Independent QA unit tests for Batch 11 ops, maintenance, worker wiring, and safe errors."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.contracts.common import RejectionCode, UploadStatus
from app.core.config import Settings
from app.core.models import Upload
from app.integrations.storage.config import StorageSettings
from app.tracks.service import _build_safe_upload_message, _is_safe_display_message
from app.workers import app as worker_app_module
from app.workers import maintenance as maintenance_module
from app.workers.app import WorkerTaskHandlers, resolve_default_worker_handlers
from app.workers.cleanup_jobs import (
    DraftCleanupResult,
    OrphanCleanupResult,
    RouteUsageCleanupResult,
)
from app.workers.lease import (
    DEFAULT_UPLOAD_REJECTED_MESSAGE,
    DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE,
)
from app.workers.reconciler import ReconciliationResult

# ---------------------------------------------------------------------------
# 1. app.workers.maintenance
# ---------------------------------------------------------------------------


def test_maintenance_cli_flags_and_missing_action_error() -> None:
    parser = maintenance_module.build_cli_parser()
    options = {opt for action in parser._actions for opt in action.option_strings}
    assert {"--reconcile", "--cleanup", "--all", "--json"}.issubset(options)
    assert "--database-url" not in options
    assert "--dsn" not in options

    with pytest.raises(SystemExit) as exc_info:
        maintenance_module.main([])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_json_only:
        maintenance_module.main(["--json"])
    assert exc_json_only.value.code == 2

    with pytest.raises(SystemExit) as exc_db_flag:
        maintenance_module.main(["--all", "--database-url", "postgresql://u:p@h/d"])
    assert exc_db_flag.value.code == 2

    with pytest.raises(ValueError, match="At least one"):
        maintenance_module.run_maintenance(run_reconcile=False, run_cleanup=False)


def test_maintenance_json_schemas_and_engine_disposal_on_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispose_calls: list[str] = []
    storage_instantiations: list[bool] = []

    class _FakeEngine:
        def dispose(self) -> None:
            dispose_calls.append("disposed")

    monkeypatch.setattr(maintenance_module, "create_db_engine", lambda _s: _FakeEngine())
    monkeypatch.setattr(maintenance_module, "create_session_factory", lambda _e: (lambda: None))
    monkeypatch.setattr(
        maintenance_module,
        "create_storage_adapter",
        lambda **_kw: storage_instantiations.append(True) or object(),
    )

    uid_a, uid_b, uid_c, draft_id = uuid4(), uuid4(), uuid4(), uuid4()
    monkeypatch.setattr(
        maintenance_module,
        "reconcile_stalled_jobs",
        lambda _sf, now=None: ReconciliationResult(
            reclaimed_upload_ids=(uid_a,),
            exhausted_upload_ids=(uid_b,),
            reenqueued_upload_ids=(uid_c,),
            reclaimed_batch_file_ids=(1,),
            exhausted_batch_file_ids=(2,),
            reenqueued_batch_file_ids=(3,),
            reenqueued_job_ids=(10, 20),
            skipped_healthy_uploads=4,
            skipped_healthy_batch_files=5,
            alerts_dispatched=2,
            alerts_failed=1,
        ),
    )
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_expired_drafts",
        lambda _sf, _st, now=None: DraftCleanupResult(
            deleted_draft_ids=(draft_id,),
            deleted_file_keys=("uploads/1/a.gpx",),
            retained_file_keys=("uploads/1/b.gpx",),
            failed_file_keys=(),
        ),
    )
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_orphan_files",
        lambda _sf, _st, now=None, grace_minutes=30: OrphanCleanupResult(
            scanned_count=3,
            skipped_within_grace_count=1,
            skipped_referenced_count=1,
            deleted_file_keys=("uploads/orphan.gpx",),
            failed_file_keys=(),
        ),
    )
    monkeypatch.setattr(maintenance_module, "cleanup_expired_sessions", lambda _sf, now=None: 2)
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_route_usage",
        lambda _sf, now=None: RouteUsageCleanupResult(
            expired_reservations_count=1,
            cleared_replays_count=4,
        ),
    )
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_expired_idempotency_records",
        lambda _sf, now=None: 6,
    )
    monkeypatch.setattr(
        maintenance_module,
        "get_settings",
        lambda: Settings(_env_file=None),
    )
    monkeypatch.setattr(
        maintenance_module,
        "get_storage_settings",
        lambda: StorageSettings(_env_file=None),
    )

    # --reconcile --json skips storage and sets cleanup to null
    assert maintenance_module.main(["--reconcile", "--json"]) == 0
    reconcile_only = json.loads(capsys.readouterr().out)
    assert reconcile_only["status"] == "ok"
    assert reconcile_only["executed"] == ["reconcile"]
    assert reconcile_only["cleanup"] is None
    assert set(reconcile_only["reconcile"].keys()) == {
        "reclaimed_upload_ids",
        "exhausted_upload_ids",
        "reenqueued_upload_ids",
        "reclaimed_batch_file_ids",
        "exhausted_batch_file_ids",
        "reenqueued_batch_file_ids",
        "reenqueued_job_ids",
        "skipped_healthy_uploads",
        "skipped_healthy_batch_files",
        "alerts_dispatched",
        "alerts_failed",
    }
    assert storage_instantiations == []
    assert dispose_calls == ["disposed"]

    # --cleanup --json sets reconcile to null and instantiates storage
    dispose_calls.clear()
    assert maintenance_module.main(["--cleanup", "--json"]) == 0
    cleanup_only = json.loads(capsys.readouterr().out)
    assert cleanup_only["status"] == "ok"
    assert cleanup_only["executed"] == ["cleanup"]
    assert cleanup_only["reconcile"] is None
    assert set(cleanup_only["cleanup"].keys()) == {
        "drafts",
        "orphans",
        "sessions",
        "route_usage",
        "idempotency",
    }
    assert len(storage_instantiations) == 1
    assert dispose_calls == ["disposed"]

    # --all --json runs both in order
    dispose_calls.clear()
    assert maintenance_module.main(["--all", "--json"]) == 0
    both = json.loads(capsys.readouterr().out)
    assert both["status"] == "ok"
    assert both["executed"] == ["reconcile", "cleanup"]
    assert both["reconcile"]["reclaimed_upload_ids"] == [str(uid_a)]
    assert both["cleanup"]["drafts"]["deleted_draft_ids"] == [str(draft_id)]
    assert dispose_calls == ["disposed"]

    # Engine must be disposed even when reconcile or cleanup raises
    dispose_calls.clear()
    monkeypatch.setattr(
        maintenance_module,
        "reconcile_stalled_jobs",
        lambda _sf, now=None: (_ for _ in ()).throw(RuntimeError("reconcile exploded")),
    )
    with pytest.raises(RuntimeError, match="reconcile exploded"):
        maintenance_module.run_maintenance(
            run_reconcile=True,
            run_cleanup=True,
            core_settings=Settings(_env_file=None),
        )
    assert dispose_calls == ["disposed"]


def test_maintenance_scrubs_encoded_and_raw_dsn_credentials_on_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    encoded_dsn = "postgresql+psycopg://ops_user:P%40ss%21Word99@prod-db.internal:5432/ontrack"
    monkeypatch.setattr(
        maintenance_module,
        "get_settings",
        lambda: Settings(_env_file=None, database_url=encoded_dsn),
    )

    def _boom(**_kw: Any) -> dict[str, Any]:
        raise RuntimeError(
            f"connection failed for {encoded_dsn} with decoded password P@ss!Word99"
        )

    monkeypatch.setattr(maintenance_module, "run_maintenance", _boom)

    exit_code = maintenance_module.main(["--all", "--json"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "P%40ss%21Word99" not in captured.err
    assert "P@ss!Word99" not in captured.err
    assert "ops_user:***@prod-db.internal:5432/ontrack" in captured.err


# ---------------------------------------------------------------------------
# 2. app.ops.smoke_test
# ---------------------------------------------------------------------------


def test_smoke_test_url_validation_and_strict_prod_scheme() -> None:
    from app.ops.smoke_test import build_cli_parser, run_smoke_tests, validate_base_url

    parser = build_cli_parser()
    options = {opt for action in parser._actions for opt in action.option_strings}
    assert "--password" not in options
    assert "--username" not in options
    assert {"--base-url", "--strict-prod", "--timeout-s", "--output-json"}.issubset(options)

    assert validate_base_url("http://localhost:8080/sub/", strict_prod=False) == (
        "http://localhost:8080/sub",
        "http://localhost:8080",
    )
    assert validate_base_url("https://[::1]:8443/", strict_prod=True) == (
        "https://[::1]:8443",
        "https://[::1]:8443",
    )

    with pytest.raises(ValueError, match="https"):
        validate_base_url("http://prod.ontrack.example", strict_prod=True)

    for invalid_url in (
        "",
        "ws://prod.ontrack.example",
        "https://user:secret@prod.ontrack.example",
        "https://prod.ontrack.example?a=1",
        "https://prod.ontrack.example#hash",
        "https://prod.ontrack.example/foo\\bar",
        "https://prod.ontrack.example:99999",
        "https://[not-ipv6]",
        "https://prod.ontrack.example\t",
    ):
        with pytest.raises(ValueError):
            validate_base_url(invalid_url)

    for bad_timeout in (0, -1.5, math.nan, math.inf, True):
        with pytest.raises(ValueError, match="timeout"):
            run_smoke_tests("https://prod.ontrack.example", timeout_s=bad_timeout)


def test_smoke_test_checks_docs_support_email_cookies_creds_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.ops import smoke_test as smoke_module

    # Only one credential set -> fails fast without making HTTP calls
    with pytest.raises(ValueError, match="SMOKE_USERNAME"):
        smoke_module.run_smoke_tests(
            "https://ontrack.example.com",
            username="smoke",
            password="",
        )
    monkeypatch.delenv("SMOKE_USERNAME", raising=False)
    monkeypatch.setenv("SMOKE_PASSWORD", "OnlyPasswordSet!1")
    assert smoke_module.main(["--base-url", "https://ontrack.example.com"]) == 1
    err = capsys.readouterr().err
    assert "OnlyPasswordSet!1" not in err

    # Test individual cookie attribute failures and /redoc + /openapi.json 200 failures
    def make_transport(
        *,
        support_email: str = "ops@ontrack.example.com",
        redoc_status: int = 404,
        openapi_status: int = 404,
        cookie_header: str = "ontrack_session=tok-xyz; Path=/; HttpOnly; Secure; SameSite=Lax",
    ) -> httpx.MockTransport:
        sid = str(uuid4())

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/health":
                return httpx.Response(200, json={"status": "ok", "database": "ok"})
            if path == "/api/config/public":
                return httpx.Response(
                    200,
                    json={
                        "support_email": support_email,
                        "network_layer_min_zoom": 12,
                        "max_upload_mb": 10,
                    },
                )
            if path == "/docs":
                return httpx.Response(404)
            if path == "/redoc":
                return httpx.Response(redoc_status)
            if path == "/openapi.json":
                return httpx.Response(openapi_status)
            if path == "/privacy-and-terms-of-use":
                return httpx.Response(200, text="<html>ok</html>")
            if path == "/api/auth/login":
                return httpx.Response(
                    200,
                    json={"session_id": sid},
                    headers={"Set-Cookie": cookie_header},
                )
            if path in ("/api/auth/me", "/api/map/search", "/api/network/edges"):
                return httpx.Response(200, json={})
            if path == "/api/auth/logout":
                return httpx.Response(200, json={"revoked": True})
            return httpx.Response(404)

        return httpx.MockTransport(handler)

    # .local email allowed in non-strict dev mode, rejected in --strict-prod
    with httpx.Client(transport=make_transport(support_email="support@ontrack.local")) as client:
        dev_rep = smoke_module.run_smoke_tests(
            "http://localhost:8080",
            strict_prod=False,
            client=client,
        )
        assert dev_rep.passed is True
        strict_rep = smoke_module.run_smoke_tests(
            "https://ontrack.example.com",
            strict_prod=True,
            client=client,
        )
        assert strict_rep.passed is False
        assert dict((c.name, c.passed) for c in strict_rep.checks)["public_config"] is False

    # /redoc or /openapi.json returning 200 fails --strict-prod
    with httpx.Client(transport=make_transport(redoc_status=200, openapi_status=200)) as client:
        docs_rep = smoke_module.run_smoke_tests(
            "https://ontrack.example.com",
            strict_prod=True,
            client=client,
        )
        by_name = {c.name: c for c in docs_rep.checks}
        assert by_name["docs_disabled"].passed is True
        assert by_name["redoc_disabled"].passed is False
        assert by_name["openapi_disabled"].passed is False

    # Missing HttpOnly, missing SameSite=Lax, or missing Secure under --strict-prod fails
    for bad_cookie in (
        "ontrack_session=tok; Path=/; Secure; SameSite=Lax",  # missing HttpOnly
        "ontrack_session=tok; Path=/; HttpOnly; Secure",  # missing SameSite=Lax
        "ontrack_session=tok; Path=/; HttpOnly; SameSite=Lax",  # missing Secure under strict_prod
    ):
        with httpx.Client(transport=make_transport(cookie_header=bad_cookie)) as client:
            rep = smoke_module.run_smoke_tests(
                "https://ontrack.example.com",
                strict_prod=True,
                username="smoke",
                password="SuperSecretPassword!88",
                client=client,
            )
            by_name = {c.name: c for c in rep.checks}
            assert by_name["auth_login"].passed is False
            serialized = json.dumps(rep.to_dict())
            assert "SuperSecretPassword!88" not in serialized
            assert "tok" not in serialized or "token" in serialized  # raw cookie value absent

    # Verify raw cookie value & password never appear in --output-json on transport error
    secret_pw = "UltraSecretSmokePass!77"
    secret_cookie = "opaque-session-cookie-secret-value-42"

    def error_after_login(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"session_id": str(uuid4())},
                headers={
                    "Set-Cookie": (
                        f"ontrack_session={secret_cookie}; Path=/; HttpOnly; Secure; SameSite=Lax"
                    )
                },
            )
        if request.url.path == "/api/auth/me":
            raise httpx.ConnectError(f"boom {secret_pw} {secret_cookie}", request=request)
        if request.url.path in ("/docs", "/redoc", "/openapi.json"):
            return httpx.Response(404)
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "database": "ok"})
        if request.url.path == "/api/config/public":
            return httpx.Response(
                200,
                json={
                    "support_email": "ops@ontrack.example.com",
                    "network_layer_min_zoom": 12,
                    "max_upload_mb": 10,
                },
            )
        return httpx.Response(200, text="ok")

    out_json = tmp_path / "smoke_out.json"
    with httpx.Client(transport=httpx.MockTransport(error_after_login)) as client:
        err_rep = smoke_module.run_smoke_tests(
            "https://ontrack.example.com",
            strict_prod=True,
            username="smoke",
            password=secret_pw,
            client=client,
        )
    out_json.write_text(json.dumps(err_rep.to_dict()), encoding="utf-8")
    raw_text = out_json.read_text(encoding="utf-8")
    assert err_rep.passed is False
    assert secret_pw not in raw_text
    assert secret_cookie not in raw_text


# ---------------------------------------------------------------------------
# 3. app.workers.app lazy wiring & circular-import isolation
# ---------------------------------------------------------------------------


def test_worker_app_lazy_wiring_has_no_circular_import_and_passes_handlers_in_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import app.workers.app as w; "
                "assert 'app.workers.ingestion_jobs' not in sys.modules; "
                "h = w.resolve_default_worker_handlers(); "
                "assert 'app.workers.ingestion_jobs' in sys.modules; "
                "assert callable(h.on_ingest_upload)"
            ),
        ],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    handlers = resolve_default_worker_handlers()
    assert isinstance(handlers, WorkerTaskHandlers)
    assert callable(handlers.on_ingest_upload)
    assert callable(handlers.on_ingest_batch_file)
    assert callable(handlers.on_send_batch_email)
    assert callable(handlers.on_reconcile)

    recorded: dict[str, Any] = {}
    sentinel = WorkerTaskHandlers()

    monkeypatch.setattr(worker_app_module, "resolve_default_worker_handlers", lambda: sentinel)
    monkeypatch.setattr(
        worker_app_module,
        "run_worker",
        lambda **kwargs: recorded.update(kwargs),
    )

    rc = worker_app_module.main(["--queues", "user_uploads", "--concurrency", "2", "--one-shot"])
    assert rc == 0
    assert recorded == {
        "queues": ("user_uploads",),
        "concurrency": 2,
        "wait": False,
        "install_signal_handlers": True,
        "handlers": sentinel,
    }


# ---------------------------------------------------------------------------
# 4. app.tracks.service safe error message path scrubbing
# ---------------------------------------------------------------------------


def test_tracks_service_scrubs_bare_posix_and_windows_paths_while_keeping_prose() -> None:
    safe_prose_messages = [
        "Unsupported file format: please upload GPX/KML files only.",
        "Track coordinates lat/lon must be valid WGS84 values.",
        "Elevation gain/loss could not be computed for this segment.",
        "Track could not be added because it lies outside the service area.",
    ]
    for msg in safe_prose_messages:
        assert _is_safe_display_message(msg) is True, msg

    unsafe_path_messages = [
        "/data/uploads/1234/track.gpx",
        "Missing /data/uploads/u1/original.gpx",
        "/etc/passwd",
        "Read failed: /tmp/foo",
        "/Users/x/y",
        "Could not open /var/lib/ontrack/tmp.gpx",
        r"C:\Users\rider\track.gpx",
        "C:/tracks/carmel.gpx",
        r"\\host\share\uploads\track.gpx",
    ]
    for unsafe_msg in unsafe_path_messages:
        assert _is_safe_display_message(unsafe_msg) is False, unsafe_msg
        upload_stub: Any = SimpleNamespace(safe_error_message=unsafe_msg)
        # Ensure _build_safe_upload_message never echoes the raw path back
        rebuilt_failed = _build_safe_upload_message(
            upload_stub,
            UploadStatus.TECHNICAL_FAILED,
            None,
        )
        assert rebuilt_failed == DEFAULT_UPLOAD_TECHNICAL_FAILED_MESSAGE
        rebuilt_rejected = _build_safe_upload_message(
            upload_stub,
            UploadStatus.REJECTED,
            RejectionCode.QUALITY_RULE_FAILED,
        )
        assert rebuilt_rejected != unsafe_msg
        assert rebuilt_rejected is not None and "/" not in rebuilt_rejected

    # Safe message passes through _build_safe_upload_message intact
    safe_stub: Any = Upload(
        id=uuid4(),
        user_id=1,
        filename="trail.gpx",
        original_ref="uploads/1/trail.gpx",
        file_sha256="a" * 64,
        normalized_fingerprint="fp",
        status=UploadStatus.REJECTED.value,
        safe_error_message="Unsupported format: GPX/KML only.",
    )
    assert (
        _build_safe_upload_message(safe_stub, UploadStatus.REJECTED, None)
        == "Unsupported format: GPX/KML only."
    )
    assert (
        _build_safe_upload_message(
            SimpleNamespace(safe_error_message=None),  # type: ignore[arg-type]
            UploadStatus.REJECTED,
            None,
        )
        == DEFAULT_UPLOAD_REJECTED_MESSAGE
    )
