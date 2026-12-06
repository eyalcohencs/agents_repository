"""Production maintenance CLI for stalled-job reconciliation and DB/storage cleanup."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.contracts.protocols import FileStorageAdapter
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_factory
from app.integrations.storage.config import StorageSettings, get_storage_settings
from app.integrations.storage.factory import create_storage_adapter
from app.migration.readers import scrub_database_url
from app.workers.cleanup_jobs import (
    DraftCleanupResult,
    OrphanCleanupResult,
    RouteUsageCleanupResult,
    cleanup_expired_drafts,
    cleanup_expired_idempotency_records,
    cleanup_expired_sessions,
    cleanup_orphan_files,
    cleanup_route_usage,
)
from app.workers.reconciler import ReconciliationResult, reconcile_stalled_jobs

_PG_CREDENTIAL_URL_RE = re.compile(
    r"(postgres(?:ql)?(?:\+[a-z0-9_]+)?://[^:\s/@]+:)([^@\s/]+)(@)",
    re.IGNORECASE,
)


def scrub_sensitive_text(message: str, *, database_url: str | None = None) -> str:
    """Scrub PostgreSQL URL credentials and raw DB passwords from error output."""
    cleaned = scrub_database_url(message)
    cleaned = _PG_CREDENTIAL_URL_RE.sub(r"\1***\3", cleaned)

    raw_url = database_url if database_url is not None else os.environ.get("DATABASE_URL")
    if raw_url:
        try:
            parsed = urlsplit(raw_url.strip())
        except ValueError:
            parsed = None
        if parsed is not None and parsed.password:
            for secret in {parsed.password, unquote(parsed.password)}:
                if secret:
                    cleaned = cleaned.replace(secret, "***")
    return cleaned


def _serialize_reconcile_result(result: ReconciliationResult) -> dict[str, Any]:
    return {
        "reclaimed_upload_ids": [str(uid) for uid in result.reclaimed_upload_ids],
        "exhausted_upload_ids": [str(uid) for uid in result.exhausted_upload_ids],
        "reenqueued_upload_ids": [str(uid) for uid in result.reenqueued_upload_ids],
        "reclaimed_batch_file_ids": list(result.reclaimed_batch_file_ids),
        "exhausted_batch_file_ids": list(result.exhausted_batch_file_ids),
        "reenqueued_batch_file_ids": list(result.reenqueued_batch_file_ids),
        "reenqueued_job_ids": list(result.reenqueued_job_ids),
        "skipped_healthy_uploads": int(result.skipped_healthy_uploads),
        "skipped_healthy_batch_files": int(result.skipped_healthy_batch_files),
        "alerts_dispatched": int(result.alerts_dispatched),
        "alerts_failed": int(result.alerts_failed),
    }


def _serialize_cleanup_results(
    *,
    drafts: DraftCleanupResult,
    orphans: OrphanCleanupResult,
    sessions_deleted: int,
    route_usage: RouteUsageCleanupResult,
    idempotency_deleted: int,
) -> dict[str, Any]:
    return {
        "drafts": {
            "deleted_count": int(drafts.deleted_count),
            "deleted_draft_ids": [str(uid) for uid in drafts.deleted_draft_ids],
            "deleted_file_keys": list(drafts.deleted_file_keys),
            "retained_file_keys": list(drafts.retained_file_keys),
            "failed_file_keys": list(drafts.failed_file_keys),
        },
        "orphans": {
            "scanned_count": int(orphans.scanned_count),
            "skipped_within_grace_count": int(orphans.skipped_within_grace_count),
            "skipped_referenced_count": int(orphans.skipped_referenced_count),
            "deleted_count": int(orphans.deleted_count),
            "deleted_file_keys": list(orphans.deleted_file_keys),
            "failed_file_keys": list(orphans.failed_file_keys),
        },
        "sessions": {
            "deleted_count": int(sessions_deleted),
        },
        "route_usage": {
            "expired_reservations_count": int(route_usage.expired_reservations_count),
            "cleared_replays_count": int(route_usage.cleared_replays_count),
        },
        "idempotency": {
            "deleted_count": int(idempotency_deleted),
        },
    }


def run_maintenance(
    run_reconcile: bool = True,
    run_cleanup: bool = True,
    *,
    core_settings: Settings | None = None,
    storage_settings: StorageSettings | None = None,
    session_factory: Callable[[], Session] | None = None,
    storage: FileStorageAdapter | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute stalled-job reconciliation and/or all 5 cleanup sweeps with clean disposal."""
    if not run_reconcile and not run_cleanup:
        raise ValueError("At least one maintenance action must be enabled.")

    effective_core = core_settings or get_settings()
    engine: Engine | None = None
    effective_factory: Callable[[], Session]
    if session_factory is None:
        engine = create_db_engine(effective_core)
        effective_factory = create_session_factory(engine)
    else:
        effective_factory = session_factory

    executed: list[str] = []
    reconcile_payload: dict[str, Any] | None = None
    cleanup_payload: dict[str, Any] | None = None

    try:
        if run_reconcile:
            reconcile_res = reconcile_stalled_jobs(effective_factory, now=now)
            reconcile_payload = _serialize_reconcile_result(reconcile_res)
            executed.append("reconcile")

        if run_cleanup:
            effective_storage_settings = storage_settings or get_storage_settings()
            effective_storage = (
                storage
                if storage is not None
                else create_storage_adapter(
                    core_settings=effective_core,
                    storage_settings=effective_storage_settings,
                )
            )
            drafts_res = cleanup_expired_drafts(effective_factory, effective_storage, now=now)
            orphans_res = cleanup_orphan_files(
                effective_factory,
                effective_storage,
                now=now,
                grace_minutes=effective_storage_settings.orphan_file_grace_minutes,
            )
            sessions_deleted = cleanup_expired_sessions(effective_factory, now=now)
            route_usage_res = cleanup_route_usage(effective_factory, now=now)
            idempotency_deleted = cleanup_expired_idempotency_records(
                effective_factory,
                now=now,
            )
            cleanup_payload = _serialize_cleanup_results(
                drafts=drafts_res,
                orphans=orphans_res,
                sessions_deleted=sessions_deleted,
                route_usage=route_usage_res,
                idempotency_deleted=idempotency_deleted,
            )
            executed.append("cleanup")
    finally:
        if engine is not None:
            engine.dispose()

    return {
        "status": "ok",
        "executed": executed,
        "reconcile": reconcile_payload,
        "cleanup": cleanup_payload,
    }


def build_cli_parser() -> argparse.ArgumentParser:
    """Build the maintenance CLI parser (reads DATABASE_URL strictly from Settings)."""
    parser = argparse.ArgumentParser(
        prog="python -m app.workers.maintenance",
        description="Run OnTrack stalled-job reconciliation and database/storage cleanup sweeps.",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Run stalled-lease reclamation and orphaned-job reconciliation.",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Run all expired draft, orphan file, session, route usage, and idempotency sweeps.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Run both reconciliation and all cleanup sweeps.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON summary to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for scheduled/manual maintenance sweeps."""
    parser = build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    run_reconcile = bool(args.all or args.reconcile)
    run_cleanup = bool(args.all or args.cleanup)
    if not (run_reconcile or run_cleanup):
        parser.error("At least one of --reconcile, --cleanup, or --all is required.")

    core_settings: Settings | None = None
    try:
        core_settings = get_settings()
        summary = run_maintenance(
            run_reconcile=run_reconcile,
            run_cleanup=run_cleanup,
            core_settings=core_settings,
        )
    except Exception as exc:
        db_url = core_settings.database_url if core_settings is not None else None
        scrubbed = scrub_sensitive_text(f"{type(exc).__name__}: {exc}", database_url=db_url)
        print(f"Maintenance failed: {scrubbed}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(f"Maintenance completed: executed={','.join(summary['executed'])}")
    return 0


__all__ = [
    "build_cli_parser",
    "main",
    "run_maintenance",
    "scrub_sensitive_text",
]

if __name__ == "__main__":
    raise SystemExit(main())
