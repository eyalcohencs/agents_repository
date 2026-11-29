"""Command-line interface for legacy user inspection, migration, and verification (T-019)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO
from urllib.parse import unquote, urlsplit

from sqlalchemy.exc import StatementError

from app.migration.readers import (
    is_postgres_url,
    load_legacy_users,
    normalize_postgres_url,
    scrub_database_url,
)
from app.migration.service import (
    ConflictPolicy,
    InspectionReport,
    MigrationConflictError,
    MigrationResult,
    MigrationValidationError,
    VerificationReport,
    inspect_legacy_users,
    load_credential_probes,
    migrate_users_to_database,
    verify_migrated_database,
)


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for ``python -m app.migration``."""
    parser = argparse.ArgumentParser(
        prog="python -m app.migration",
        description="Inspect, migrate, and verify legacy OnTrack user accounts.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser(
        "inspect",
        help="Inspect legacy user records, hash formats, roles, and validation issues.",
    )
    inspect_parser.add_argument(
        "--input",
        required=True,
        help="Input source path (.json or .csv) or legacy PostgreSQL URL.",
    )
    inspect_parser.add_argument(
        "--table",
        default="users",
        help="Legacy PostgreSQL table name when --input is a PostgreSQL URL (default: users).",
    )
    inspect_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )

    migrate_parser = subparsers.add_parser(
        "migrate",
        help="Transactionally migrate legacy user accounts into the OnTrack v2 database.",
    )
    migrate_parser.add_argument(
        "--input",
        required=True,
        help="Input source path (.json or .csv) or legacy PostgreSQL URL.",
    )
    migrate_parser.add_argument(
        "--database-url",
        required=True,
        help="Target OnTrack v2 PostgreSQL database URL.",
    )
    migrate_parser.add_argument(
        "--table",
        default="users",
        help="Legacy PostgreSQL table name when --input is a PostgreSQL URL (default: users).",
    )
    migrate_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and compute migration actions without writing to the database.",
    )
    migrate_parser.add_argument(
        "--reset-report",
        type=Path,
        default=None,
        help="Optional output path (.json or .csv) for the support-assisted reset manifest.",
    )
    migrate_parser.add_argument(
        "--on-conflict",
        choices=("error", "skip"),
        default="error",
        help="Behavior when an id, username, or email already exists in target DB.",
    )
    migrate_parser.add_argument(
        "--preserve-non-argon2",
        action="store_true",
        help=(
            "Preserve strong non-Argon2 KDF hashes (PBKDF2-SHA256, scrypt, bcrypt) instead of "
            "locking them for support-assisted reset."
        ),
    )
    migrate_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )

    verify_parser = subparsers.add_parser(
        "verify",
        help="Verify migrated users, sequence sync, locked/inactive blocks, and real auth.",
    )
    verify_parser.add_argument(
        "--database-url",
        required=True,
        help="Target OnTrack v2 PostgreSQL database URL.",
    )
    verify_parser.add_argument(
        "--credentials",
        type=Path,
        default=None,
        help="Optional JSON file of synthetic credential probes for authenticate_user() checks.",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )

    return parser


def _format_inspect_text(report: InspectionReport) -> str:
    lines = [
        f"Legacy User Inspection ({report.source_kind})",
        f"  Total rows: {report.total_rows}",
        f"  Valid rows: {report.valid_rows}",
        f"  Invalid rows: {report.invalid_rows}",
        f"  Compatible with current Argon2id auth: {report.compatible_count}",
        f"  Auto-rehash on login (Argon2 upgradeable): {report.rehash_on_login_count}",
        f"  Support-assisted reset required (default): {report.reset_required_count}",
        f"  Roles: {json.dumps(report.role_counts, sort_keys=True)}",
        f"  Hash categories: {json.dumps(report.format_counts, sort_keys=True)}",
        f"  Detected formats: {json.dumps(report.detected_format_counts, sort_keys=True)}",
    ]
    if report.issues:
        lines.append(f"  Validation issues ({len(report.issues)}):")
        for issue in report.issues:
            lines.append(
                f"    - row {issue.row_number} [{issue.code}] ({issue.field}): {issue.message}"
            )
    return "\n".join(lines) + "\n"


def _format_migrate_text(result: MigrationResult) -> str:
    mode = "DRY-RUN" if result.dry_run else "COMMITTED"
    lines = [
        f"Legacy User Migration ({mode})",
        f"  Total input rows: {result.total_input_rows}",
        f"  Migrated: {result.migrated_count}",
        f"  Skipped (conflict): {result.skipped_count}",
        f"  Compatible Argon2 kept: {result.compatible_kept_count}",
        f"  Argon2 rehash-on-login queued: {result.argon2_rehash_queued_count}",
        f"  Non-Argon2 KDFs preserved: {result.non_argon2_preserved_count}",
        f"  Locked for support-assisted reset: {result.locked_for_reset_count}",
        f"  Sequence synced to: {result.sequence_value}",
    ]
    if result.reset_report_path is not None:
        lines.append(f"  Reset manifest written to: {result.reset_report_path}")
    return "\n".join(lines) + "\n"


def _format_verify_text(report: VerificationReport) -> str:
    status = "PASSED" if report.ok else "FAILED"
    lines = [
        f"Migrated User Verification ({status})",
        f"  Total users: {report.total_users}",
        f"  Roles: {json.dumps(report.role_counts, sort_keys=True)}",
        f"  Hash categories: {json.dumps(report.hash_format_counts, sort_keys=True)}",
        f"  Max user id: {report.max_user_id}",
        f"  Sequence next id: {report.next_user_id} (ok={report.sequence_ok})",
        (
            f"  Locked sentinels: {report.locked_sentinel_count} "
            f"(blocked_ok={report.locked_login_blocked_ok})"
        ),
        f"  Unsafe non-sentinel hashes: {report.unsafe_hash_count}",
        (
            f"  Inactive users checked: {report.inactive_users_checked} "
            f"(blocked_ok={report.inactive_login_blocked_ok})"
        ),
        f"  Credential checks: {len(report.credential_checks)}",
    ]
    for check in report.credential_checks:
        marker = "PASS" if check.passed else "FAIL"
        lines.append(
            f"    - [{marker}] {check.username}: {check.detail} "
            f"(rehashed={check.rehashed_to_current_argon2id})"
        )
    if report.errors:
        lines.append(f"  Errors ({len(report.errors)}):")
        for err in report.errors:
            lines.append(f"    - {err}")
    return "\n".join(lines) + "\n"


_PG_CREDENTIAL_URL_RE = re.compile(
    r"(postgres(?:ql)?(?:\+[A-Za-z0-9_]+)?://[^:@/\s]*:)([^@/\s]+)(@)"
)
_SQLALCHEMY_PARAMS_RE = re.compile(r"\[parameters:.*?\]", re.DOTALL)


def _scrub_error_text(message: str, urls: Sequence[str]) -> str:
    cleaned = _SQLALCHEMY_PARAMS_RE.sub("[parameters: <redacted>]", message)
    for raw_url in urls:
        if not raw_url:
            continue
        candidates = [raw_url]
        if is_postgres_url(raw_url):
            normalized = normalize_postgres_url(raw_url)
            if normalized != raw_url:
                candidates.append(normalized)
        for candidate in candidates:
            if candidate in cleaned:
                cleaned = cleaned.replace(candidate, scrub_database_url(candidate))
        if is_postgres_url(raw_url):
            parsed_pw = urlsplit(raw_url).password
            if parsed_pw:
                if parsed_pw in cleaned:
                    cleaned = cleaned.replace(parsed_pw, "***")
                unquoted_pw = unquote(parsed_pw)
                if unquoted_pw and unquoted_pw in cleaned:
                    cleaned = cleaned.replace(unquoted_pw, "***")
    return _PG_CREDENTIAL_URL_RE.sub(r"\1***\3", cleaned)


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint for ``python -m app.migration``."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    sensitive_urls: list[str] = []
    if hasattr(args, "input") and isinstance(args.input, str):
        sensitive_urls.append(args.input)
    if hasattr(args, "database_url") and isinstance(args.database_url, str):
        sensitive_urls.append(args.database_url)

    try:
        if args.command == "inspect":
            loaded = load_legacy_users(args.input, table_name=args.table)
            report = inspect_legacy_users(loaded)
            if args.as_json:
                out.write(json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n")
            else:
                out.write(_format_inspect_text(report))
            return 1 if report.issues else 0

        if args.command == "migrate":
            loaded = load_legacy_users(args.input, table_name=args.table)
            on_conflict: ConflictPolicy = args.on_conflict
            result = migrate_users_to_database(
                args.database_url,
                loaded,
                dry_run=bool(args.dry_run),
                on_conflict=on_conflict,
                preserve_non_argon2=bool(args.preserve_non_argon2),
                reset_report_path=args.reset_report,
            )
            if args.as_json:
                out.write(json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n")
            else:
                out.write(_format_migrate_text(result))
            return 0

        if args.command == "verify":
            probes = (
                load_credential_probes(args.credentials)
                if args.credentials is not None
                else ()
            )
            verify_report = verify_migrated_database(
                args.database_url,
                credentials=probes,
            )
            if args.as_json:
                out.write(
                    json.dumps(verify_report.to_dict(), indent=2, ensure_ascii=False) + "\n"
                )
            else:
                out.write(_format_verify_text(verify_report))
            return 0 if verify_report.ok else 1

        parser.error(f"Unknown command: {args.command}")
        return 2
    except MigrationValidationError as exc:
        if getattr(args, "as_json", False):
            err.write(
                json.dumps(
                    {
                        "error": "VALIDATION_ERROR",
                        "message": str(exc),
                        "issues": [issue.to_dict() for issue in exc.issues],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n"
            )
        else:
            err.write(f"Error: {exc}\n")
            for issue in exc.issues:
                err.write(
                    f"  - row {issue.row_number} [{issue.code}] ({issue.field}): {issue.message}\n"
                )
        return 1
    except MigrationConflictError as exc:
        if getattr(args, "as_json", False):
            err.write(
                json.dumps(
                    {
                        "error": "CONFLICT",
                        "message": str(exc),
                        "conflicts": list(exc.conflicts),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n"
            )
        else:
            err.write(f"Error: {exc}\n")
        return 1
    except StatementError as exc:
        raw_driver_msg = (
            str(exc.orig)
            if exc.orig is not None
            else f"{type(exc).__name__}: database statement failed"
        )
        safe_message = _scrub_error_text(raw_driver_msg, sensitive_urls)
        err.write(f"Error: {safe_message}\n")
        return 1
    except Exception as exc:
        safe_message = _scrub_error_text(str(exc), sensitive_urls)
        err.write(f"Error: {safe_message}\n")
        return 1


__all__ = ["build_parser", "main"]
