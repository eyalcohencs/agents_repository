"""Legacy user input readers (JSON, CSV, PostgreSQL) and validation (T-019)."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import create_engine, inspect, text

from app.contracts.common import DEFAULT_PREFERRED_LANGUAGE, UserRole

VALID_USER_TYPES: frozenset[str] = frozenset(role.value for role in UserRole)
VALID_LANGUAGES: frozenset[str] = frozenset({"he", "en"})

_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BASIC_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_POSTGRES_PREFIXES = (
    "postgresql+psycopg://",
    "postgresql+psycopg2://",
    "postgresql://",
    "postgres://",
)

SourceKind = Literal["json", "csv", "postgres"]


def normalize_postgres_url(raw_url: str) -> str:
    """Normalize PostgreSQL URLs to use the SQLAlchemy psycopg v3 driver."""
    if raw_url.startswith("postgresql+psycopg://"):
        return raw_url
    if raw_url.startswith("postgresql+psycopg2://"):
        return raw_url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    if raw_url.startswith("postgresql://"):
        return raw_url.replace("postgresql://", "postgresql+psycopg://", 1)
    if raw_url.startswith("postgres://"):
        return raw_url.replace("postgres://", "postgresql+psycopg://", 1)
    return raw_url


def is_postgres_url(value: str) -> bool:
    """Return True if ``value`` looks like a PostgreSQL connection URL."""
    return value.startswith(_POSTGRES_PREFIXES)


def scrub_database_url(url: str) -> str:
    """Redact credentials in a PostgreSQL URL for safe logging and CLI output."""
    if not is_postgres_url(url):
        return url
    parsed = urlsplit(url)
    if parsed.password is None:
        return url
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    user = parsed.username or ""
    netloc = f"{user}:***@{host}" if user else f"***@{host}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


@dataclass(frozen=True, slots=True)
class LegacyUserRecord:
    """Validated legacy user record ready for classification and migration."""

    row_number: int
    id: int
    username: str
    email: str
    first_name: str
    last_name: str
    password_hash: str
    user_type: str
    preferred_language: str
    created_at: datetime

    def __repr__(self) -> str:
        return (
            "LegacyUserRecord("
            f"row_number={self.row_number!r}, "
            f"id={self.id!r}, "
            f"username={self.username!r}, "
            f"email={self.email!r}, "
            f"user_type={self.user_type!r}, "
            f"preferred_language={self.preferred_language!r}, "
            "password_hash='<redacted>')"
        )


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """Structured validation error discovered in legacy input data."""

    row_number: int
    field: str
    code: str
    message: str
    user_id: int | None = None
    username: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_number": self.row_number,
            "field": self.field,
            "code": self.code,
            "message": self.message,
            "user_id": self.user_id,
            "username": self.username,
        }


@dataclass(frozen=True, slots=True)
class LoadedLegacyUsers:
    """Result of reading and validating legacy user rows from any supported source."""

    source_kind: SourceKind
    records: tuple[LegacyUserRecord, ...]
    issues: tuple[ValidationIssue, ...]
    total_rows_read: int

    @property
    def has_errors(self) -> bool:
        return len(self.issues) > 0


def _parse_positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            parsed = int(stripped)
        except ValueError:
            return None
        return parsed if parsed >= 1 else None
    return None


def _parse_required_text(raw: Any) -> str | None:
    if not isinstance(raw, str) or "\x00" in raw:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def _parse_created_at(raw: Any, fallback: datetime) -> tuple[datetime | None, str | None]:
    if raw is None:
        return fallback, None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=UTC), None
        return raw.astimezone(UTC), None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return fallback, None
        normalized = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None, f"Invalid ISO-8601 timestamp: {stripped!r}."
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC), None
        return parsed.astimezone(UTC), None
    return None, "created_at must be an ISO-8601 string or datetime."


def validate_legacy_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    source_kind: SourceKind,
    default_created_at: datetime | None = None,
) -> LoadedLegacyUsers:
    """Validate raw legacy user mappings, checking required fields, roles, and duplicates."""
    fallback_ts = default_created_at if default_created_at is not None else datetime.now(UTC)
    issues: list[ValidationIssue] = []
    valid_records: list[LegacyUserRecord] = []

    seen_ids: dict[int, int] = {}
    seen_usernames: dict[str, int] = {}
    seen_emails_lower: dict[str, int] = {}

    for index, row in enumerate(rows, start=1):
        row_issues_before = len(issues)

        user_id = _parse_positive_int(row.get("id"))
        if user_id is None:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="id",
                    code="INVALID_ID",
                    message="Legacy user id must be a positive integer.",
                )
            )

        username = _parse_required_text(row.get("username"))
        if username is None:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="username",
                    code="MISSING_FIELD",
                    message="username is required and must be a non-empty string.",
                    user_id=user_id,
                )
            )

        email = _parse_required_text(row.get("email"))
        if email is None:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="email",
                    code="MISSING_FIELD",
                    message="email is required and must be a non-empty string.",
                    user_id=user_id,
                    username=username,
                )
            )
        elif not _BASIC_EMAIL_RE.fullmatch(email):
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="email",
                    code="INVALID_EMAIL",
                    message=f"Invalid email address {email!r}.",
                    user_id=user_id,
                    username=username,
                )
            )

        first_name = _parse_required_text(row.get("first_name"))
        if first_name is None:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="first_name",
                    code="MISSING_FIELD",
                    message="first_name is required and must be a non-empty string.",
                    user_id=user_id,
                    username=username,
                )
            )

        last_name = _parse_required_text(row.get("last_name"))
        if last_name is None:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="last_name",
                    code="MISSING_FIELD",
                    message="last_name is required and must be a non-empty string.",
                    user_id=user_id,
                    username=username,
                )
            )

        raw_user_type = row.get("user_type")
        user_type: str | None = None
        if raw_user_type is None or (isinstance(raw_user_type, str) and not raw_user_type.strip()):
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="user_type",
                    code="MISSING_FIELD",
                    message="user_type is required (must be 'regular', 'system', or 'inactive').",
                    user_id=user_id,
                    username=username,
                )
            )
        elif isinstance(raw_user_type, str) and raw_user_type.strip() in VALID_USER_TYPES:
            user_type = raw_user_type.strip()
        else:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="user_type",
                    code="INVALID_USER_TYPE",
                    message=(
                        f"Invalid user_type {raw_user_type!r}; "
                        "expected 'regular', 'system', or 'inactive'."
                    ),
                    user_id=user_id,
                    username=username,
                )
            )

        raw_lang = row.get("preferred_language")
        preferred_language: str = DEFAULT_PREFERRED_LANGUAGE
        if raw_lang is not None and not (isinstance(raw_lang, str) and not raw_lang.strip()):
            if isinstance(raw_lang, str) and raw_lang.strip() in VALID_LANGUAGES:
                preferred_language = raw_lang.strip()
            else:
                issues.append(
                    ValidationIssue(
                        row_number=index,
                        field="preferred_language",
                        code="INVALID_LANGUAGE",
                        message=(
                            f"Invalid preferred_language {raw_lang!r}; expected 'he' or 'en'."
                        ),
                        user_id=user_id,
                        username=username,
                    )
                )

        created_at, created_at_err = _parse_created_at(row.get("created_at"), fallback_ts)
        if created_at_err is not None or created_at is None:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="created_at",
                    code="INVALID_CREATED_AT",
                    message=created_at_err or "Invalid created_at timestamp.",
                    user_id=user_id,
                    username=username,
                )
            )

        raw_hash = row.get("password_hash") if "password_hash" in row else row.get("password")
        if raw_hash is None:
            password_hash = ""
        elif isinstance(raw_hash, str):
            password_hash = raw_hash
        else:
            issues.append(
                ValidationIssue(
                    row_number=index,
                    field="password_hash",
                    code="INVALID_PASSWORD_HASH_TYPE",
                    message="password_hash must be a string or null.",
                    user_id=user_id,
                    username=username,
                )
            )
            password_hash = ""

        # Duplicate detection across identity fields.
        if user_id is not None:
            if user_id in seen_ids:
                issues.append(
                    ValidationIssue(
                        row_number=index,
                        field="id",
                        code="DUPLICATE_ID",
                        message=(
                            f"Duplicate user id {user_id} "
                            f"(first seen at row {seen_ids[user_id]})."
                        ),
                        user_id=user_id,
                        username=username,
                    )
                )
            else:
                seen_ids[user_id] = index

        if username is not None:
            if username in seen_usernames:
                issues.append(
                    ValidationIssue(
                        row_number=index,
                        field="username",
                        code="DUPLICATE_USERNAME",
                        message=(
                            f"Duplicate username {username!r} "
                            f"(first seen at row {seen_usernames[username]})."
                        ),
                        user_id=user_id,
                        username=username,
                    )
                )
            else:
                seen_usernames[username] = index

        if email is not None:
            email_lower = email.lower()
            if email_lower in seen_emails_lower:
                issues.append(
                    ValidationIssue(
                        row_number=index,
                        field="email",
                        code="DUPLICATE_EMAIL_CASE_INSENSITIVE",
                        message=(
                            f"Duplicate email {email!r} (case-insensitive collision with "
                            f"row {seen_emails_lower[email_lower]})."
                        ),
                        user_id=user_id,
                        username=username,
                    )
                )
            else:
                seen_emails_lower[email_lower] = index

        if (
            len(issues) == row_issues_before
            and user_id is not None
            and username is not None
            and email is not None
            and first_name is not None
            and last_name is not None
            and user_type is not None
            and created_at is not None
        ):
            valid_records.append(
                LegacyUserRecord(
                    row_number=index,
                    id=user_id,
                    username=username,
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                    password_hash=password_hash,
                    user_type=user_type,
                    preferred_language=preferred_language,
                    created_at=created_at,
                )
            )

    return LoadedLegacyUsers(
        source_kind=source_kind,
        records=tuple(valid_records),
        issues=tuple(issues),
        total_rows_read=len(rows),
    )


def read_legacy_users_json(
    path: Path,
    *,
    default_created_at: datetime | None = None,
) -> LoadedLegacyUsers:
    """Read legacy users from a JSON file (either a list or ``{"users": [...]}``)."""
    raw_data: Any = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict) and isinstance(raw_data.get("users"), list):
        items = raw_data["users"]
    elif isinstance(raw_data, list):
        items = raw_data
    else:
        raise ValueError("JSON input must be a list of user objects or {'users': [...]}.")

    rows: list[Mapping[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            raise ValueError(f"JSON user entry at row {idx} must be an object.")
        rows.append(item)

    return validate_legacy_rows(rows, source_kind="json", default_created_at=default_created_at)


def read_legacy_users_csv(
    path: Path,
    *,
    default_created_at: datetime | None = None,
) -> LoadedLegacyUsers:
    """Read legacy users from a UTF-8 CSV file with header row."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("CSV input file is empty or missing a header row.")
        rows: list[Mapping[str, Any]] = [dict(row) for row in reader]

    return validate_legacy_rows(rows, source_kind="csv", default_created_at=default_created_at)


def read_legacy_users_postgres(
    database_url: str,
    *,
    table_name: str = "users",
    default_created_at: datetime | None = None,
) -> LoadedLegacyUsers:
    """Read legacy users from a PostgreSQL table."""
    if not _SAFE_IDENTIFIER_RE.fullmatch(table_name):
        raise ValueError(f"Invalid SQL table identifier: {table_name!r}.")

    normalized_url = normalize_postgres_url(database_url)
    engine = create_engine(normalized_url, pool_pre_ping=True, hide_parameters=True)
    try:
        inspector = inspect(engine)
        column_info = inspector.get_columns(table_name)
        available_columns = {col["name"] for col in column_info}
        if not available_columns:
            raise ValueError(f"Legacy table {table_name!r} was not found or has no columns.")

        candidate_columns = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "password_hash",
            "password",
            "user_type",
            "preferred_language",
            "created_at",
        ]
        selected_columns = [col for col in candidate_columns if col in available_columns]
        if not selected_columns:
            raise ValueError(
                f"Legacy table {table_name!r} does not contain any recognizable user columns."
            )

        quoted_cols = ", ".join(f'"{col}"' for col in selected_columns)
        order_clause = ' ORDER BY "id" ASC' if "id" in available_columns else ""
        query = text(f'SELECT {quoted_cols} FROM "{table_name}"{order_clause}')

        with engine.connect() as conn:
            result = conn.execute(query)
            rows: list[Mapping[str, Any]] = [dict(row) for row in result.mappings().all()]
    finally:
        engine.dispose()

    return validate_legacy_rows(
        rows,
        source_kind="postgres",
        default_created_at=default_created_at,
    )


def load_legacy_users(
    source: str | Path,
    *,
    table_name: str = "users",
    default_created_at: datetime | None = None,
) -> LoadedLegacyUsers:
    """Auto-detect source type (PostgreSQL URL, JSON, or CSV) and load legacy users."""
    source_str = str(source)
    if is_postgres_url(source_str):
        return read_legacy_users_postgres(
            source_str,
            table_name=table_name,
            default_created_at=default_created_at,
        )

    path = Path(source_str)
    if not path.is_file():
        raise FileNotFoundError(f"Legacy user input file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".json":
        return read_legacy_users_json(path, default_created_at=default_created_at)
    if suffix == ".csv":
        return read_legacy_users_csv(path, default_created_at=default_created_at)

    raise ValueError(
        f"Unsupported input format for {path.name!r}; expected .json, .csv, or PostgreSQL URL."
    )


__all__ = [
    "LegacyUserRecord",
    "LoadedLegacyUsers",
    "SourceKind",
    "VALID_LANGUAGES",
    "VALID_USER_TYPES",
    "ValidationIssue",
    "is_postgres_url",
    "load_legacy_users",
    "normalize_postgres_url",
    "read_legacy_users_csv",
    "read_legacy_users_json",
    "read_legacy_users_postgres",
    "scrub_database_url",
    "validate_legacy_rows",
]
