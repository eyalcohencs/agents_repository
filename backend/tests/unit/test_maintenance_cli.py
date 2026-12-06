"""Unit tests for the production maintenance CLI (app.workers.maintenance)."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.integrations.storage.config import StorageSettings
from app.workers import maintenance as maintenance_module
from app.workers.cleanup_jobs import (
    DraftCleanupResult,
    OrphanCleanupResult,
    RouteUsageCleanupResult,
)
from app.workers.maintenance import build_cli_parser, main, run_maintenance, scrub_sensitive_text
from app.workers.reconciler import ReconciliationResult


def test_maintenance_cli_parser_requires_action_and_has_no_database_url_flag() -> None:
    parser = build_cli_parser()
    option_strings = {opt for action in parser._actions for opt in action.option_strings}
    assert "--database-url" not in option_strings
    assert {"--reconcile", "--cleanup", "--all", "--json"}.issubset(option_strings)

    with pytest.raises(SystemExit) as exc_info:
        main([])
    assert exc_info.value.code == 2


def test_run_maintenance_reconcile_only_skips_storage_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disposed: list[bool] = []
    storage_called: list[bool] = []

    class _FakeEngine:
        def dispose(self) -> None:
            disposed.append(True)

    uid_reclaimed = uuid4()
    uid_exhausted = uuid4()
    uid_reenqueued = uuid4()

    monkeypatch.setattr(maintenance_module, "create_db_engine", lambda _s: _FakeEngine())
    monkeypatch.setattr(maintenance_module, "create_session_factory", lambda _e: (lambda: None))
    monkeypatch.setattr(
        maintenance_module,
        "create_storage_adapter",
        lambda **_kw: storage_called.append(True),
    )
    monkeypatch.setattr(
        maintenance_module,
        "reconcile_stalled_jobs",
        lambda _sf, now=None: ReconciliationResult(
            reclaimed_upload_ids=(uid_reclaimed,),
            exhausted_upload_ids=(uid_exhausted,),
            reenqueued_upload_ids=(uid_reenqueued,),
            reclaimed_batch_file_ids=(11,),
            exhausted_batch_file_ids=(12,),
            reenqueued_batch_file_ids=(13,),
            reenqueued_job_ids=(101, 102),
            skipped_healthy_uploads=3,
            skipped_healthy_batch_files=2,
            alerts_dispatched=1,
            alerts_failed=0,
        ),
    )

    result = run_maintenance(
        run_reconcile=True,
        run_cleanup=False,
        core_settings=Settings(_env_file=None),
    )

    assert disposed == [True]
    assert storage_called == []
    assert result["status"] == "ok"
    assert result["executed"] == ["reconcile"]
    assert result["cleanup"] is None
    assert result["reconcile"] == {
        "reclaimed_upload_ids": [str(uid_reclaimed)],
        "exhausted_upload_ids": [str(uid_exhausted)],
        "reenqueued_upload_ids": [str(uid_reenqueued)],
        "reclaimed_batch_file_ids": [11],
        "exhausted_batch_file_ids": [12],
        "reenqueued_batch_file_ids": [13],
        "reenqueued_job_ids": [101, 102],
        "skipped_healthy_uploads": 3,
        "skipped_healthy_batch_files": 2,
        "alerts_dispatched": 1,
        "alerts_failed": 0,
    }


def test_run_maintenance_all_instantiates_storage_runs_all_sweeps_and_disposes_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disposed: list[bool] = []
    storage_sentinel = object()
    captured_grace: list[int] = []

    class _FakeEngine:
        def dispose(self) -> None:
            disposed.append(True)

    draft_id = uuid4()

    monkeypatch.setattr(maintenance_module, "create_db_engine", lambda _s: _FakeEngine())
    monkeypatch.setattr(maintenance_module, "create_session_factory", lambda _e: (lambda: None))
    monkeypatch.setattr(
        maintenance_module,
        "create_storage_adapter",
        lambda **_kw: storage_sentinel,
    )
    monkeypatch.setattr(
        maintenance_module,
        "reconcile_stalled_jobs",
        lambda _sf, now=None: ReconciliationResult(),
    )
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_expired_drafts",
        lambda _sf, st, now=None: DraftCleanupResult(
            deleted_draft_ids=(draft_id,),
            deleted_file_keys=("uploads/1/a.gpx",),
            retained_file_keys=("uploads/1/b.gpx",),
            failed_file_keys=(),
        ),
    )

    def fake_orphans(
        _sf: Any,
        st: Any,
        now: Any = None,
        grace_minutes: int = 30,
    ) -> OrphanCleanupResult:
        assert st is storage_sentinel
        captured_grace.append(grace_minutes)
        return OrphanCleanupResult(
            scanned_count=5,
            skipped_within_grace_count=2,
            skipped_referenced_count=1,
            deleted_file_keys=("uploads/orphan.gpx",),
            failed_file_keys=("uploads/locked.gpx",),
        )

    monkeypatch.setattr(maintenance_module, "cleanup_orphan_files", fake_orphans)
    monkeypatch.setattr(maintenance_module, "cleanup_expired_sessions", lambda _sf, now=None: 4)
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_route_usage",
        lambda _sf, now=None: RouteUsageCleanupResult(
            expired_reservations_count=2,
            cleared_replays_count=3,
        ),
    )
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_expired_idempotency_records",
        lambda _sf, now=None: 7,
    )

    result = run_maintenance(
        run_reconcile=True,
        run_cleanup=True,
        core_settings=Settings(_env_file=None),
        storage_settings=StorageSettings(_env_file=None, orphan_file_grace_minutes=45),
    )

    assert disposed == [True]
    assert captured_grace == [45]
    assert result["status"] == "ok"
    assert result["executed"] == ["reconcile", "cleanup"]
    assert result["cleanup"] == {
        "drafts": {
            "deleted_count": 1,
            "deleted_draft_ids": [str(draft_id)],
            "deleted_file_keys": ["uploads/1/a.gpx"],
            "retained_file_keys": ["uploads/1/b.gpx"],
            "failed_file_keys": [],
        },
        "orphans": {
            "scanned_count": 5,
            "skipped_within_grace_count": 2,
            "skipped_referenced_count": 1,
            "deleted_count": 1,
            "deleted_file_keys": ["uploads/orphan.gpx"],
            "failed_file_keys": ["uploads/locked.gpx"],
        },
        "sessions": {"deleted_count": 4},
        "route_usage": {
            "expired_reservations_count": 2,
            "cleared_replays_count": 3,
        },
        "idempotency": {"deleted_count": 7},
    }

    # Engine must still be disposed when a sweep raises an error.
    disposed.clear()
    monkeypatch.setattr(
        maintenance_module,
        "cleanup_expired_sessions",
        lambda _sf, now=None: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError, match="boom"):
        run_maintenance(
            run_reconcile=False,
            run_cleanup=True,
            core_settings=Settings(_env_file=None),
            storage_settings=StorageSettings(_env_file=None),
        )
    assert disposed == [True]


def test_maintenance_cli_json_output_and_credential_scrubbing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        maintenance_module,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            database_url="postgresql+psycopg://produser:SuperSecretPass99@db.internal:5432/ontrack",
        ),
    )
    monkeypatch.setattr(
        maintenance_module,
        "run_maintenance",
        lambda **_kw: {
            "status": "ok",
            "executed": ["cleanup"],
            "reconcile": None,
            "cleanup": {
                "drafts": {
                    "deleted_count": 0,
                    "deleted_draft_ids": [],
                    "deleted_file_keys": [],
                    "retained_file_keys": [],
                    "failed_file_keys": [],
                },
                "orphans": {
                    "scanned_count": 0,
                    "skipped_within_grace_count": 0,
                    "skipped_referenced_count": 0,
                    "deleted_count": 0,
                    "deleted_file_keys": [],
                    "failed_file_keys": [],
                },
                "sessions": {"deleted_count": 0},
                "route_usage": {"expired_reservations_count": 0, "cleared_replays_count": 0},
                "idempotency": {"deleted_count": 0},
            },
        },
    )

    code = main(["--cleanup", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["status"] == "ok"
    assert parsed["executed"] == ["cleanup"]
    assert parsed["reconcile"] is None

    # Failures scrub DB URLs and raw passwords from stderr
    def failing_run(**_kw: Any) -> dict[str, Any]:
        raise RuntimeError(
            "could not connect to postgresql+psycopg://produser:SuperSecretPass99@db.internal:5432/ontrack"
            " using SuperSecretPass99"
        )

    monkeypatch.setattr(maintenance_module, "run_maintenance", failing_run)
    fail_code = main(["--all", "--json"])
    assert fail_code == 1
    err = capsys.readouterr().err
    assert "SuperSecretPass99" not in err
    assert "produser:***@db.internal:5432/ontrack" in err
    assert scrub_sensitive_text("postgres://u:pw@host/db") == "postgres://u:***@host/db"
