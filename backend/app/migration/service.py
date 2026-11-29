"""Legacy user account inspection, transactional migration, and verification services (T-019)."""

from __future__ import annotations

import csv
import json
import os
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth.config import AuthSettings
from app.auth.passwords import needs_rehash
from app.auth.service import authenticate_user
from app.contracts.common import ErrorCode, UserRole
from app.contracts.schemas import LoginRequest
from app.core.errors import AppError
from app.core.models import User, UserSession
from app.migration.formats import (
    NON_ARGON2_STRONG_CATEGORIES,
    HashCategory,
    classify_password_hash,
    generate_locked_sentinel,
    is_locked_sentinel,
)
from app.migration.readers import (
    LegacyUserRecord,
    LoadedLegacyUsers,
    ValidationIssue,
    normalize_postgres_url,
)

ConflictPolicy = Literal["error", "skip"]

_SEQ_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_AUTO_LOGIN_PROBES = 5


class MigrationValidationError(ValueError):
    """Raised when legacy user input fails validation before migration."""

    def __init__(self, issues: Sequence[ValidationIssue]) -> None:
        self.issues: tuple[ValidationIssue, ...] = tuple(issues)
        super().__init__(
            f"Legacy input validation failed with {len(self.issues)} issue(s)."
        )


class MigrationConflictError(RuntimeError):
    """Raised when ``on_conflict='error'`` encounters existing users in the target database."""

    def __init__(self, conflicts: Sequence[str]) -> None:
        self.conflicts: tuple[str, ...] = tuple(conflicts)
        super().__init__(
            f"Target database has {len(self.conflicts)} conflicting user record(s): "
            + "; ".join(self.conflicts[:5])
        )


@dataclass(frozen=True, slots=True)
class ResetManifestEntry:
    """Support-assisted password reset record (strictly free of raw hashes/passwords)."""

    id: int
    username: str
    email: str
    user_type: str
    detected_format: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "user_type": self.user_type,
            "detected_format": self.detected_format,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class InspectionReport:
    """Aggregated summary of legacy user records, hash categories, roles, and issues."""

    source_kind: str
    total_rows: int
    valid_rows: int
    invalid_rows: int
    format_counts: dict[str, int]
    detected_format_counts: dict[str, int]
    role_counts: dict[str, int]
    compatible_count: int
    rehash_on_login_count: int
    reset_required_count: int
    reset_required_if_preserving_non_argon2: int
    issues: tuple[ValidationIssue, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "total_rows": self.total_rows,
            "valid_rows": self.valid_rows,
            "invalid_rows": self.invalid_rows,
            "format_counts": self.format_counts,
            "detected_format_counts": self.detected_format_counts,
            "role_counts": self.role_counts,
            "compatible_count": self.compatible_count,
            "rehash_on_login_count": self.rehash_on_login_count,
            "reset_required_count": self.reset_required_count,
            "reset_required_if_preserving_non_argon2": self.reset_required_if_preserving_non_argon2,
            "issues": [issue.to_dict() for issue in self.issues],
        }


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """Summary of a migration run (dry-run or committed)."""

    dry_run: bool
    on_conflict: ConflictPolicy
    preserve_non_argon2: bool
    total_input_rows: int
    migrated_count: int
    skipped_count: int
    compatible_kept_count: int
    argon2_rehash_queued_count: int
    non_argon2_preserved_count: int
    locked_for_reset_count: int
    sequence_value: int | None
    reset_manifest: tuple[ResetManifestEntry, ...]
    reset_report_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "on_conflict": self.on_conflict,
            "preserve_non_argon2": self.preserve_non_argon2,
            "total_input_rows": self.total_input_rows,
            "migrated_count": self.migrated_count,
            "skipped_count": self.skipped_count,
            "compatible_kept_count": self.compatible_kept_count,
            "argon2_rehash_queued_count": self.argon2_rehash_queued_count,
            "non_argon2_preserved_count": self.non_argon2_preserved_count,
            "locked_for_reset_count": self.locked_for_reset_count,
            "sequence_value": self.sequence_value,
            "reset_manifest_count": len(self.reset_manifest),
            "reset_report_path": self.reset_report_path,
        }


@dataclass(frozen=True, slots=True)
class CredentialProbe:
    """Synthetic credential verification case (password redacted from repr)."""

    username: str
    password: str
    expect_login_success: bool = True
    expect_rehash: bool = False
    expected_role: str | None = None

    def __repr__(self) -> str:
        return (
            f"CredentialProbe(username={self.username!r}, "
            f"expect_login_success={self.expect_login_success!r}, "
            f"expect_rehash={self.expect_rehash!r}, "
            f"expected_role={self.expected_role!r}, "
            "password='<redacted>')"
        )


@dataclass(frozen=True, slots=True)
class CredentialCheckResult:
    """Outcome of authenticating a single migrated user via ``authenticate_user()``."""

    username: str
    expected_login_success: bool
    actual_login_success: bool
    passed: bool
    status_code: int | None
    error_code: str | None
    rehashed_to_current_argon2id: bool
    role: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "username": self.username,
            "expected_login_success": self.expected_login_success,
            "actual_login_success": self.actual_login_success,
            "passed": self.passed,
            "status_code": self.status_code,
            "error_code": self.error_code,
            "rehashed_to_current_argon2id": self.rehashed_to_current_argon2id,
            "role": self.role,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Post-migration database integrity and real-auth verification summary."""

    ok: bool
    total_users: int
    role_counts: dict[str, int]
    hash_format_counts: dict[str, int]
    max_user_id: int
    sequence_last_value: int | None
    sequence_is_called: bool | None
    next_user_id: int | None
    sequence_ok: bool
    locked_sentinel_count: int
    unsafe_hash_count: int
    inactive_users_checked: int
    inactive_login_blocked_ok: bool
    locked_login_blocked_ok: bool
    credential_checks: tuple[CredentialCheckResult, ...]
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "total_users": self.total_users,
            "role_counts": self.role_counts,
            "hash_format_counts": self.hash_format_counts,
            "max_user_id": self.max_user_id,
            "sequence_last_value": self.sequence_last_value,
            "sequence_is_called": self.sequence_is_called,
            "next_user_id": self.next_user_id,
            "sequence_ok": self.sequence_ok,
            "locked_sentinel_count": self.locked_sentinel_count,
            "unsafe_hash_count": self.unsafe_hash_count,
            "inactive_users_checked": self.inactive_users_checked,
            "inactive_login_blocked_ok": self.inactive_login_blocked_ok,
            "locked_login_blocked_ok": self.locked_login_blocked_ok,
            "credential_checks": [check.to_dict() for check in self.credential_checks],
            "errors": list(self.errors),
        }


def inspect_legacy_users(loaded: LoadedLegacyUsers) -> InspectionReport:
    """Analyze loaded legacy users for hash formats, roles, and validation issues."""
    category_counts: Counter[str] = Counter()
    detected_counts: Counter[str] = Counter()
    role_counts: Counter[str] = Counter()

    compatible_count = 0
    rehash_on_login_count = 0
    reset_required_count = 0
    reset_if_preserving = 0

    for record in loaded.records:
        classification = classify_password_hash(record.password_hash)
        category_counts[classification.category.value] += 1
        detected_counts[classification.detected_format] += 1
        role_counts[record.user_type] += 1

        if classification.compatible_with_current_auth:
            compatible_count += 1
            if classification.needs_rehash_on_login:
                rehash_on_login_count += 1
        if classification.requires_reset_by_default:
            reset_required_count += 1
        if classification.category == HashCategory.INCOMPATIBLE:
            reset_if_preserving += 1

    return InspectionReport(
        source_kind=loaded.source_kind,
        total_rows=loaded.total_rows_read,
        valid_rows=len(loaded.records),
        invalid_rows=loaded.total_rows_read - len(loaded.records),
        format_counts=dict(sorted(category_counts.items())),
        detected_format_counts=dict(sorted(detected_counts.items())),
        role_counts=dict(sorted(role_counts.items())),
        compatible_count=compatible_count,
        rehash_on_login_count=rehash_on_login_count,
        reset_required_count=reset_required_count,
        reset_required_if_preserving_non_argon2=reset_if_preserving,
        issues=loaded.issues,
    )


_CSV_FORMULA_LEAD_CHARS = ("=", "+", "-", "@", "\t", "\r")
_CSV_FORMULA_STRIPPED_CHARS = ("=", "+", "-", "@")
_RESET_MANIFEST_MODE = 0o600


def _neutralize_csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula triggers (CWE-1236) in string CSV cells."""
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(" \t\r\n")
    if value[0] in _CSV_FORMULA_LEAD_CHARS or (
        stripped and stripped[0] in _CSV_FORMULA_STRIPPED_CHARS
    ):
        return f"'{value}"
    return value


def write_reset_manifest(entries: Sequence[ResetManifestEntry], path: Path) -> None:
    """Write support-assisted reset manifest as JSON or CSV with 0o600 permissions.

    Strictly omits raw hashes/passwords and neutralizes CSV formula injection (CWE-1236).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["id", "username", "email", "user_type", "detected_format", "reason"]

    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        _RESET_MANIFEST_MODE,
    )
    try:
        os.chmod(path, _RESET_MANIFEST_MODE)
        if path.suffix.lower() == ".csv":
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                fd = -1
                writer = csv.DictWriter(handle, fieldnames=fieldnames)
                writer.writeheader()
                for entry in entries:
                    safe_row = {
                        key: _neutralize_csv_cell(val)
                        for key, val in entry.to_dict().items()
                    }
                    writer.writerow(safe_row)
            return

        payload = {
            "count": len(entries),
            "accounts": [entry.to_dict() for entry in entries],
        }
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    finally:
        if fd != -1:
            os.close(fd)


def _prepare_migrated_password_hash(
    record: LegacyUserRecord,
    *,
    preserve_non_argon2: bool,
) -> tuple[str, HashCategory, ResetManifestEntry | None]:
    """Decide stored password_hash and optional reset manifest entry for a legacy user."""
    classification = classify_password_hash(record.password_hash)
    category = classification.category

    if category in (HashCategory.ARGON2ID_CURRENT, HashCategory.ARGON2_UPGRADEABLE):
        return record.password_hash.strip(), category, None

    if category in NON_ARGON2_STRONG_CATEGORIES and preserve_non_argon2:
        return record.password_hash.strip(), category, None

    sentinel = generate_locked_sentinel()
    entry = ResetManifestEntry(
        id=record.id,
        username=record.username,
        email=record.email,
        user_type=record.user_type,
        detected_format=classification.detected_format,
        reason=classification.reason,
    )
    return sentinel, category, entry


def migrate_users(
    db: Session,
    loaded: LoadedLegacyUsers,
    *,
    dry_run: bool = False,
    on_conflict: ConflictPolicy = "error",
    preserve_non_argon2: bool = False,
    reset_report_path: Path | None = None,
) -> MigrationResult:
    """Migrate validated legacy users transactionally into ``users`` with sequence sync."""
    if loaded.has_errors:
        raise MigrationValidationError(loaded.issues)

    existing_rows = db.execute(select(User.id, User.username, User.email)).all()
    existing_ids: set[int] = {int(row.id) for row in existing_rows}
    existing_usernames: set[str] = {str(row.username) for row in existing_rows}
    existing_emails_lower: set[str] = {str(row.email).lower() for row in existing_rows}

    records_to_insert: list[LegacyUserRecord] = []
    conflicts: list[str] = []
    skipped_count = 0

    for record in loaded.records:
        conflict_reasons: list[str] = []
        if record.id in existing_ids:
            conflict_reasons.append(f"id={record.id}")
        if record.username in existing_usernames:
            conflict_reasons.append(f"username={record.username!r}")
        if record.email.lower() in existing_emails_lower:
            conflict_reasons.append(f"email={record.email!r}")

        if conflict_reasons:
            if on_conflict == "skip":
                skipped_count += 1
                continue
            conflicts.append(
                f"row {record.row_number} ({', '.join(conflict_reasons)}) already exists"
            )
            continue

        records_to_insert.append(record)

    if conflicts:
        db.rollback()
        raise MigrationConflictError(conflicts)

    compatible_kept_count = 0
    argon2_rehash_queued_count = 0
    non_argon2_preserved_count = 0
    locked_for_reset_count = 0
    reset_entries: list[ResetManifestEntry] = []
    orm_users: list[User] = []

    for record in records_to_insert:
        stored_hash, category, reset_entry = _prepare_migrated_password_hash(
            record,
            preserve_non_argon2=preserve_non_argon2,
        )
        if reset_entry is not None:
            locked_for_reset_count += 1
            reset_entries.append(reset_entry)
        elif category == HashCategory.ARGON2ID_CURRENT:
            compatible_kept_count += 1
        elif category == HashCategory.ARGON2_UPGRADEABLE:
            compatible_kept_count += 1
            argon2_rehash_queued_count += 1
        else:
            non_argon2_preserved_count += 1

        orm_users.append(
            User(
                id=record.id,
                username=record.username,
                email=record.email,
                first_name=record.first_name,
                last_name=record.last_name,
                password_hash=stored_hash,
                user_type=record.user_type,
                preferred_language=record.preferred_language,
                created_at=record.created_at,
            )
        )

    sequence_value: int | None = None
    if dry_run:
        db.rollback()
    else:
        try:
            if orm_users:
                db.add_all(orm_users)
                db.flush()

            # Mandatory sequence sync inside the migration transaction so subsequent
            # register_user() inserts never collide on users_pkey.
            raw_seq: Any = db.execute(
                text(
                    "SELECT setval("
                    "pg_get_serial_sequence('users', 'id'), "
                    "COALESCE((SELECT MAX(id) FROM users), 1), "
                    "true)"
                )
            ).scalar_one()
            sequence_value = int(raw_seq)
            db.commit()
        except Exception:
            db.rollback()
            raise

    resolved_report_path: str | None = None
    if reset_report_path is not None:
        write_reset_manifest(reset_entries, reset_report_path)
        resolved_report_path = str(reset_report_path)

    return MigrationResult(
        dry_run=dry_run,
        on_conflict=on_conflict,
        preserve_non_argon2=preserve_non_argon2,
        total_input_rows=loaded.total_rows_read,
        migrated_count=len(orm_users),
        skipped_count=skipped_count,
        compatible_kept_count=compatible_kept_count,
        argon2_rehash_queued_count=argon2_rehash_queued_count,
        non_argon2_preserved_count=non_argon2_preserved_count,
        locked_for_reset_count=locked_for_reset_count,
        sequence_value=sequence_value,
        reset_manifest=tuple(reset_entries),
        reset_report_path=resolved_report_path,
    )


def migrate_users_to_database(
    database_url: str,
    loaded: LoadedLegacyUsers,
    *,
    dry_run: bool = False,
    on_conflict: ConflictPolicy = "error",
    preserve_non_argon2: bool = False,
    reset_report_path: Path | None = None,
) -> MigrationResult:
    """Open a SQLAlchemy session against ``database_url`` and run ``migrate_users``."""
    engine = create_engine(
        normalize_postgres_url(database_url),
        pool_pre_ping=True,
        hide_parameters=True,
    )
    session_factory = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    try:
        with session_factory() as db:
            return migrate_users(
                db,
                loaded,
                dry_run=dry_run,
                on_conflict=on_conflict,
                preserve_non_argon2=preserve_non_argon2,
                reset_report_path=reset_report_path,
            )
    finally:
        engine.dispose()


def _parse_qualified_sequence(raw_seq: str) -> tuple[str, str]:
    """Parse ``schema.sequence`` returned by ``pg_get_serial_sequence`` safely."""
    parts = [part.strip().strip('"') for part in raw_seq.split(".")]
    if len(parts) == 1:
        schema_name, seq_name = "public", parts[0]
    elif len(parts) == 2:
        schema_name, seq_name = parts[0], parts[1]
    else:
        raise ValueError(f"Unexpected sequence name format: {raw_seq!r}")

    if not _SEQ_IDENT_RE.fullmatch(schema_name) or not _SEQ_IDENT_RE.fullmatch(seq_name):
        raise ValueError(f"Unsafe sequence identifier: {raw_seq!r}")
    return schema_name, seq_name


def _read_users_sequence_state(db: Session) -> tuple[int | None, bool | None]:
    """Read ``(last_value, is_called)`` of the ``users.id`` sequence."""
    seq_name_raw: Any = db.execute(
        text("SELECT pg_get_serial_sequence('users', 'id')")
    ).scalar_one()
    if not isinstance(seq_name_raw, str) or not seq_name_raw:
        return None, None
    schema_name, seq_name = _parse_qualified_sequence(seq_name_raw)
    row = db.execute(
        text(f'SELECT last_value, is_called FROM "{schema_name}"."{seq_name}"')
    ).one()
    return int(row[0]), bool(row[1])


def _assert_login_rejected(
    db: Session,
    username: str,
    password: str,
    auth_settings: AuthSettings,
) -> tuple[bool, int | None, str | None]:
    """Verify ``authenticate_user`` rejects login with ``401 INVALID_CREDENTIALS``."""
    try:
        result = authenticate_user(
            db,
            LoginRequest(username=username, password=password),
            auth_settings,
        )
    except AppError as exc:
        return (
            exc.status_code == 401 and exc.code == ErrorCode.INVALID_CREDENTIALS.value,
            exc.status_code,
            exc.code,
        )
    # Unexpected login success: clean up created session immediately.
    db.execute(delete(UserSession).where(UserSession.session_id == result.response.session_id))
    db.commit()
    return False, 200, None


def load_credential_probes(path: Path) -> tuple[CredentialProbe, ...]:
    """Load synthetic credential verification probes from JSON."""
    raw_data: Any = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict) and isinstance(raw_data.get("credentials"), list):
        items = raw_data["credentials"]
    elif isinstance(raw_data, list):
        items = raw_data
    else:
        raise ValueError(
            "Credentials JSON must be a list of objects or {'credentials': [...]}."
        )

    probes: list[CredentialProbe] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Credential probe at index {idx} must be an object.")
        username = item.get("username")
        password = item.get("password")
        if not isinstance(username, str) or not username.strip():
            raise ValueError(f"Credential probe at index {idx} requires a non-empty username.")
        if not isinstance(password, str):
            raise ValueError(f"Credential probe at index {idx} requires a string password.")
        expected_role = item.get("expected_role")
        if expected_role is not None and not isinstance(expected_role, str):
            raise ValueError(f"Credential probe at index {idx} expected_role must be a string.")
        probes.append(
            CredentialProbe(
                username=username.strip(),
                password=password,
                expect_login_success=bool(item.get("expect_login_success", True)),
                expect_rehash=bool(item.get("expect_rehash", False)),
                expected_role=expected_role,
            )
        )
    return tuple(probes)


def verify_migrated_users(
    db: Session,
    *,
    credentials: Sequence[CredentialProbe] = (),
    auth_settings: AuthSettings | None = None,
) -> VerificationReport:
    """Verify migrated DB counts, roles, sequence state, locked/inactive blocks, and auth."""
    resolved_auth_settings = auth_settings if auth_settings is not None else AuthSettings()
    users = list(db.execute(select(User).order_by(User.id.asc())).scalars().all())

    role_counts: Counter[str] = Counter()
    hash_format_counts: Counter[str] = Counter()
    locked_users: list[User] = []
    inactive_users: list[User] = []
    unsafe_hash_count = 0
    errors: list[str] = []

    for user in users:
        role_counts[user.user_type] += 1
        classification = classify_password_hash(user.password_hash)
        hash_format_counts[classification.category.value] += 1
        if is_locked_sentinel(user.password_hash):
            locked_users.append(user)
        elif classification.category == HashCategory.INCOMPATIBLE:
            unsafe_hash_count += 1
            errors.append(
                f"User id={user.id} username={user.username!r} has an unsafe "
                f"non-sentinel hash ({classification.detected_format})."
            )
        if user.user_type == UserRole.INACTIVE.value:
            inactive_users.append(user)

    max_user_id = max((user.id for user in users), default=0)
    seq_last_value, seq_is_called = _read_users_sequence_state(db)
    next_user_id: int | None = None
    if seq_last_value is not None and seq_is_called is not None:
        next_user_id = seq_last_value + 1 if seq_is_called else seq_last_value

    if not users:
        sequence_ok = True
    else:
        sequence_ok = next_user_id is not None and next_user_id > max_user_id
        if not sequence_ok:
            errors.append(
                f"users_id_seq is out of sync: next_user_id={next_user_id} <= "
                f"max_user_id={max_user_id}."
            )

    locked_login_blocked_ok = True
    for locked_user in locked_users[:_MAX_AUTO_LOGIN_PROBES]:
        rejected, status_code, error_code = _assert_login_rejected(
            db,
            locked_user.username,
            "LockedAccountProbe!1",
            resolved_auth_settings,
        )
        if not rejected:
            locked_login_blocked_ok = False
            errors.append(
                f"Locked user {locked_user.username!r} was not rejected with "
                f"401 INVALID_CREDENTIALS (got status={status_code}, code={error_code})."
            )

    inactive_login_blocked_ok = True
    inactive_checked = 0
    for inactive_user in inactive_users[:_MAX_AUTO_LOGIN_PROBES]:
        inactive_checked += 1
        rejected, status_code, error_code = _assert_login_rejected(
            db,
            inactive_user.username,
            "InactiveAccountProbe!1",
            resolved_auth_settings,
        )
        if not rejected:
            inactive_login_blocked_ok = False
            errors.append(
                f"Inactive user {inactive_user.username!r} was not rejected with "
                f"401 INVALID_CREDENTIALS (got status={status_code}, code={error_code})."
            )

    credential_results: list[CredentialCheckResult] = []
    for probe in credentials:
        pre_user = db.execute(
            select(User).where(User.username == probe.username)
        ).scalar_one_or_none()
        pre_hash = pre_user.password_hash if pre_user is not None else None

        try:
            login_result = authenticate_user(
                db,
                LoginRequest(username=probe.username, password=probe.password),
                resolved_auth_settings,
            )
        except AppError as exc:
            actual_success = False
            passed = (
                not probe.expect_login_success
                and exc.status_code == 401
                and exc.code == ErrorCode.INVALID_CREDENTIALS.value
            )
            detail = (
                "Login rejected with 401 INVALID_CREDENTIALS as expected."
                if passed
                else (
                    f"Unexpected auth rejection: status={exc.status_code}, code={exc.code}."
                )
            )
            if not passed:
                errors.append(f"Credential check failed for {probe.username!r}: {detail}")
            credential_results.append(
                CredentialCheckResult(
                    username=probe.username,
                    expected_login_success=probe.expect_login_success,
                    actual_login_success=actual_success,
                    passed=passed,
                    status_code=exc.status_code,
                    error_code=exc.code,
                    rehashed_to_current_argon2id=False,
                    role=pre_user.user_type if pre_user is not None else None,
                    detail=detail,
                )
            )
            continue

        # Clean up only the probe session while keeping any Argon2id rehash committed.
        db.execute(
            delete(UserSession).where(
                UserSession.session_id == login_result.response.session_id
            )
        )
        db.commit()

        post_user = db.execute(
            select(User).where(User.username == probe.username)
        ).scalar_one()
        is_current_argon2id = not needs_rehash(post_user.password_hash)
        rehashed = (
            pre_hash is not None
            and post_user.password_hash != pre_hash
            and is_current_argon2id
        )

        failure_reasons: list[str] = []
        if not probe.expect_login_success:
            failure_reasons.append("expected login failure but login succeeded")
        if not is_current_argon2id:
            failure_reasons.append("stored hash is not current Argon2id after login")
        if probe.expect_rehash and not rehashed:
            failure_reasons.append("expected on-login rehash to Argon2id did not occur")
        if probe.expected_role is not None and post_user.user_type != probe.expected_role:
            failure_reasons.append(
                f"expected role {probe.expected_role!r}, got {post_user.user_type!r}"
            )

        passed = len(failure_reasons) == 0
        detail = (
            "Login verified" + (" and rehashed to current Argon2id." if rehashed else ".")
            if passed
            else "; ".join(failure_reasons) + "."
        )
        if not passed:
            errors.append(f"Credential check failed for {probe.username!r}: {detail}")

        credential_results.append(
            CredentialCheckResult(
                username=probe.username,
                expected_login_success=probe.expect_login_success,
                actual_login_success=True,
                passed=passed,
                status_code=200,
                error_code=None,
                rehashed_to_current_argon2id=rehashed,
                role=post_user.user_type,
                detail=detail,
            )
        )

    ok = (
        unsafe_hash_count == 0
        and sequence_ok
        and locked_login_blocked_ok
        and inactive_login_blocked_ok
        and all(result.passed for result in credential_results)
        and len(errors) == 0
    )

    return VerificationReport(
        ok=ok,
        total_users=len(users),
        role_counts=dict(sorted(role_counts.items())),
        hash_format_counts=dict(sorted(hash_format_counts.items())),
        max_user_id=max_user_id,
        sequence_last_value=seq_last_value,
        sequence_is_called=seq_is_called,
        next_user_id=next_user_id,
        sequence_ok=sequence_ok,
        locked_sentinel_count=len(locked_users),
        unsafe_hash_count=unsafe_hash_count,
        inactive_users_checked=inactive_checked,
        inactive_login_blocked_ok=inactive_login_blocked_ok,
        locked_login_blocked_ok=locked_login_blocked_ok,
        credential_checks=tuple(credential_results),
        errors=tuple(errors),
    )


def verify_migrated_database(
    database_url: str,
    *,
    credentials: Sequence[CredentialProbe] = (),
    auth_settings: AuthSettings | None = None,
) -> VerificationReport:
    """Open a SQLAlchemy session against ``database_url`` and run ``verify_migrated_users``."""
    engine = create_engine(
        normalize_postgres_url(database_url),
        pool_pre_ping=True,
        hide_parameters=True,
    )
    session_factory = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    try:
        with session_factory() as db:
            return verify_migrated_users(
                db,
                credentials=credentials,
                auth_settings=auth_settings,
            )
    finally:
        engine.dispose()


__all__ = [
    "ConflictPolicy",
    "CredentialCheckResult",
    "CredentialProbe",
    "InspectionReport",
    "MigrationConflictError",
    "MigrationResult",
    "MigrationValidationError",
    "ResetManifestEntry",
    "VerificationReport",
    "inspect_legacy_users",
    "load_credential_probes",
    "migrate_users",
    "migrate_users_to_database",
    "verify_migrated_database",
    "verify_migrated_users",
    "write_reset_manifest",
]
