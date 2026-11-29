"""Real-PostgreSQL Testcontainers integration tests for T-019 (Legacy User Migration).

Verifies end-to-end migration against a live PostGIS/pgRouting PostgreSQL database migrated
via Alembic ``upgrade head``:
- Exact preservation of legacy IDs, usernames, emails, names, roles (``regular``, ``system``,
  ``inactive``), ``preferred_language`` (default ``'he'`` / explicit ``'en'``), and ``created_at``.
- Mandatory ``users_id_seq`` synchronization inside the migration transaction so subsequent
  ``register_user()`` inserts succeed without colliding on ``users_pkey``.
- Real ``authenticate_user()`` logins and automatic on-login Argon2id rehash from weaker
  ``$argon2id$`` and legacy ``$argon2i$`` / ``$argon2d$`` hashes to current parameters
  (``m=65536,t=3,p=4``).
- Locked reset sentinels for incompatible/non-Argon2 hashes and ``inactive`` users rejected
  with ``401 INVALID_CREDENTIALS``.
- ``--dry-run`` leaving DB untouched, idempotent rerun with ``--on-conflict skip``, atomic
  rollback on ``--on-conflict error`` (including case-insensitive email collisions),
  ``--preserve-non-argon2``, CSV & legacy PostgreSQL source reading, and CLI ``inspect`` /
  ``migrate`` / ``verify`` with zero secret or hash leakage.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from argon2 import PasswordHasher, Type, extract_parameters
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth.config import AuthSettings
from app.auth.passwords import (
    ARGON2_MEMORY_COST,
    ARGON2_PARALLELISM,
    ARGON2_TIME_COST,
    hash_password,
    needs_rehash,
)
from app.auth.service import authenticate_user, register_user
from app.contracts.common import ErrorCode, UserRole
from app.contracts.schemas import LoginRequest, RegisterRequest
from app.core.errors import AppError
from app.core.models import User
from app.migration.cli import main as cli_main
from app.migration.formats import is_locked_sentinel
from app.migration.legacy_hashes import (
    hash_werkzeug_pbkdf2_sha256,
    hash_werkzeug_scrypt,
    verify_legacy_kdf,
)
from app.migration.readers import load_legacy_users
from app.migration.service import (
    CredentialProbe,
    MigrationConflictError,
    migrate_users,
    verify_migrated_users,
)
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def migration_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Run Alembic ``upgrade head`` on the Testcontainers PostgreSQL database."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(migration_db_engine: Engine) -> sessionmaker[Session]:
    """Truncate user/session tables before each test for clean isolation."""
    with migration_db_engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE sessions, users RESTART IDENTITY CASCADE"))
    return sessionmaker(
        bind=migration_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _synthetic_legacy_fixture() -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Build a synthetic legacy user dataset spanning all roles and hash formats."""
    passwords = {
        "current_user": "CurrentPass1@",
        "weak_argon2id_user": "WeakArgonPass1@",
        "argon2i_admin": "AdminArgon2i1@",
        "argon2d_user": "LegacyArgon2d1@",
        "inactive_valid_hash": "InactiveValid1@",
        "pbkdf2_user": "LegacyPbkdf21@",
        "scrypt_user": "LegacyScrypt1@",
        "plaintext_user": "PlaintextLeak99!",
        "md5_user": "UnsaltedMd5Pass1!",
    }
    weak_id_hasher = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
    argon2i_hasher = PasswordHasher(time_cost=2, memory_cost=16384, parallelism=2, type=Type.I)
    argon2d_hasher = PasswordHasher(time_cost=2, memory_cost=16384, parallelism=2, type=Type.D)

    rows: list[dict[str, Any]] = [
        {
            "id": 101,
            "username": "current_user",
            "email": "Current@Example.com",
            "first_name": "Noa",
            "last_name": "Cohen",
            "password_hash": hash_password(passwords["current_user"]),
            "user_type": "regular",
            "preferred_language": "en",
            "created_at": "2023-05-01T08:00:00Z",
        },
        {
            "id": 250,
            "username": "weak_argon2id_user",
            "email": "weak@example.com",
            "first_name": "Avi",
            "last_name": "Mizrahi",
            "password_hash": weak_id_hasher.hash(passwords["weak_argon2id_user"]),
            "user_type": "regular",
            # Omitted preferred_language -> defaults to 'he'
            "created_at": "2023-06-15T12:30:00+00:00",
        },
        {
            "id": 505,
            "username": "argon2i_admin",
            "email": "admin@example.com",
            "first_name": "Tamar",
            "last_name": "Levi",
            "password_hash": argon2i_hasher.hash(passwords["argon2i_admin"]),
            "user_type": "system",
            "preferred_language": "he",
            "created_at": "2022-01-10T09:15:00Z",
        },
        {
            "id": 612,
            "username": "argon2d_user",
            "email": "argon2d@example.com",
            "first_name": "Yoni",
            "last_name": "Shapira",
            "password_hash": argon2d_hasher.hash(passwords["argon2d_user"]),
            "user_type": "regular",
            "preferred_language": "en",
            "created_at": "2022-09-20T14:00:00Z",
        },
        {
            "id": 777,
            "username": "inactive_valid_hash",
            "email": "inactive@example.com",
            "first_name": "Eli",
            "last_name": "Ben",
            "password_hash": hash_password(passwords["inactive_valid_hash"]),
            "user_type": "inactive",
            "preferred_language": "he",
            "created_at": "2021-11-05T11:00:00Z",
        },
        {
            "id": 888,
            "username": "pbkdf2_user",
            "email": "pbkdf2@example.com",
            "first_name": "Maya",
            "last_name": "Tal",
            "password_hash": hash_werkzeug_pbkdf2_sha256(
                passwords["pbkdf2_user"], iterations=5_000
            ),
            "user_type": "regular",
            "created_at": "2021-07-07T07:07:07Z",
        },
        {
            "id": 910,
            "username": "scrypt_user",
            "email": "scrypt@example.com",
            "first_name": "Omer",
            "last_name": "Gal",
            "password_hash": hash_werkzeug_scrypt(passwords["scrypt_user"], n=1024, r=8, p=1),
            "user_type": "regular",
            "created_at": "2021-08-08T08:08:08Z",
        },
        {
            "id": 990,
            "username": "plaintext_user",
            "email": "plain@example.com",
            "first_name": "Plain",
            "last_name": "Legacy",
            "password_hash": passwords["plaintext_user"],
            "user_type": "regular",
            "created_at": "2020-02-02T02:02:02Z",
        },
        {
            "id": 1024,
            "username": "md5_user",
            "email": "md5@example.com",
            "first_name": "Old",
            "last_name": "Digest",
            "password_hash": hashlib.md5(passwords["md5_user"].encode("utf-8")).hexdigest(),
            "user_type": "regular",
            "created_at": "2019-03-03T03:03:03Z",
        },
    ]
    return rows, passwords


def test_full_migration_preserves_fields_syncs_sequence_and_rehashes_on_login(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    rows, passwords = _synthetic_legacy_fixture()
    input_path = tmp_path / "legacy_users.json"
    input_path.write_text(json.dumps({"users": rows}), encoding="utf-8")
    reset_report_path = tmp_path / "reset_manifest.json"

    loaded = load_legacy_users(input_path)
    assert loaded.has_errors is False

    with db_session_factory() as db:
        result = migrate_users(
            db,
            loaded,
            reset_report_path=reset_report_path,
        )

    assert result.dry_run is False
    assert result.migrated_count == 9
    assert result.skipped_count == 0
    assert result.compatible_kept_count == 5  # current, weak_id, argon2i, argon2d, inactive
    assert result.argon2_rehash_queued_count == 3  # weak_id, argon2i, argon2d
    assert result.non_argon2_preserved_count == 0
    assert result.locked_for_reset_count == 4  # pbkdf2, scrypt, plaintext, md5
    assert result.sequence_value == 1024
    assert len(result.reset_manifest) == 4

    # Verify reset manifest contains zero raw hashes or plaintext passwords.
    manifest_text = reset_report_path.read_text(encoding="utf-8")
    for raw_row in rows:
        assert str(raw_row["password_hash"]) not in manifest_text
    for pwd in passwords.values():
        assert pwd not in manifest_text
    manifest_data = json.loads(manifest_text)
    assert manifest_data["count"] == 4
    assert {acct["username"] for acct in manifest_data["accounts"]} == {
        "pbkdf2_user",
        "scrypt_user",
        "plaintext_user",
        "md5_user",
    }

    auth_settings = AuthSettings()

    with db_session_factory() as db:
        # 1. Exact ID, role, language, and timestamp preservation.
        users_by_name = {
            u.username: u for u in db.execute(select(User)).scalars().all()
        }
        assert users_by_name["current_user"].id == 101
        assert users_by_name["current_user"].preferred_language == "en"
        assert users_by_name["current_user"].created_at == datetime(2023, 5, 1, 8, 0, tzinfo=UTC)

        assert users_by_name["weak_argon2id_user"].id == 250
        assert users_by_name["weak_argon2id_user"].preferred_language == "he"

        assert users_by_name["argon2i_admin"].id == 505
        assert users_by_name["argon2i_admin"].user_type == UserRole.SYSTEM.value

        assert users_by_name["inactive_valid_hash"].id == 777
        assert users_by_name["inactive_valid_hash"].user_type == UserRole.INACTIVE.value

        # Incompatible/non-Argon2 accounts must NEVER store raw legacy hashes.
        for locked_name in ("pbkdf2_user", "scrypt_user", "plaintext_user", "md5_user"):
            stored = users_by_name[locked_name].password_hash
            assert is_locked_sentinel(stored) is True
            assert passwords[locked_name] not in stored

        # 2. Sequence sync: register_user() MUST succeed with new id > 1024.
        reg = register_user(
            db,
            RegisterRequest(
                first_name="Fresh",
                last_name="Rider",
                email="fresh.rider@example.com",
                username="FreshRider",
                password="FreshPassword1@",
            ),
        )
        assert reg.user_id > 1024

        # 3. Real authenticate_user() auto-upgrades weaker Argon2id, $argon2i$, and $argon2d$.
        for upgrade_username, expected_role in (
            ("weak_argon2id_user", UserRole.REGULAR),
            ("argon2i_admin", UserRole.SYSTEM),
            ("argon2d_user", UserRole.REGULAR),
        ):
            before_hash = users_by_name[upgrade_username].password_hash
            assert needs_rehash(before_hash) is True

            login_res = authenticate_user(
                db,
                LoginRequest(username=upgrade_username, password=passwords[upgrade_username]),
                auth_settings,
            )
            assert login_res.response.user.user_type == expected_role

            refreshed = db.execute(
                select(User).where(User.username == upgrade_username)
            ).scalar_one()
            assert refreshed.password_hash != before_hash
            assert needs_rehash(refreshed.password_hash) is False
            upgraded_params = extract_parameters(refreshed.password_hash)
            assert upgraded_params.type == Type.ID
            assert upgraded_params.memory_cost == ARGON2_MEMORY_COST
            assert upgraded_params.time_cost == ARGON2_TIME_COST
            assert upgraded_params.parallelism == ARGON2_PARALLELISM

            # Second login with upgraded hash continues to succeed.
            second_login = authenticate_user(
                db,
                LoginRequest(username=upgrade_username, password=passwords[upgrade_username]),
                auth_settings,
            )
            assert second_login.response.user.username == upgrade_username

        # 4. Current Argon2id user logs in without unnecessary rehash.
        current_before = users_by_name["current_user"].password_hash
        authenticate_user(
            db,
            LoginRequest(username="current_user", password=passwords["current_user"]),
            auth_settings,
        )
        current_after = db.execute(
            select(User).where(User.username == "current_user")
        ).scalar_one().password_hash
        assert current_after == current_before

        # 5. Locked reset accounts AND inactive user rejected with 401 INVALID_CREDENTIALS.
        for blocked_name in (
            "inactive_valid_hash",
            "pbkdf2_user",
            "scrypt_user",
            "plaintext_user",
            "md5_user",
        ):
            with pytest.raises(AppError) as exc_info:
                authenticate_user(
                    db,
                    LoginRequest(username=blocked_name, password=passwords[blocked_name]),
                    auth_settings,
                )
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == ErrorCode.INVALID_CREDENTIALS.value


def test_dry_run_leaves_database_untouched(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    rows, _passwords = _synthetic_legacy_fixture()
    input_path = tmp_path / "legacy_dry_run.json"
    input_path.write_text(json.dumps(rows), encoding="utf-8")
    reset_csv = tmp_path / "dry_run_reset.csv"

    loaded = load_legacy_users(input_path)
    with db_session_factory() as db:
        result = migrate_users(
            db,
            loaded,
            dry_run=True,
            reset_report_path=reset_csv,
        )

    assert result.dry_run is True
    assert result.migrated_count == 9
    assert result.locked_for_reset_count == 4
    assert result.sequence_value is None
    assert reset_csv.is_file()

    with db_session_factory() as db:
        count = db.execute(text("SELECT COUNT(*) FROM users")).scalar_one()
        assert count == 0


def test_idempotent_rerun_and_conflict_atomicity(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    rows, passwords = _synthetic_legacy_fixture()
    input_path = tmp_path / "legacy_rerun.json"
    input_path.write_text(json.dumps(rows[:3]), encoding="utf-8")
    loaded = load_legacy_users(input_path)

    with db_session_factory() as db:
        first = migrate_users(db, loaded)
        assert first.migrated_count == 3

        # Rehash weak_argon2id_user via login before rerun.
        authenticate_user(
            db,
            LoginRequest(username="weak_argon2id_user", password=passwords["weak_argon2id_user"]),
            AuthSettings(),
        )
        rehashed = db.execute(
            select(User.password_hash).where(User.username == "weak_argon2id_user")
        ).scalar_one()

        # Idempotent rerun with --on-conflict skip skips all 3 and keeps upgraded hash intact.
        rerun = migrate_users(db, loaded, on_conflict="skip")
        assert rerun.migrated_count == 0
        assert rerun.skipped_count == 3
        after_rerun_hash = db.execute(
            select(User.password_hash).where(User.username == "weak_argon2id_user")
        ).scalar_one()
        assert after_rerun_hash == rehashed

        # Mixing a brand-new row with a case-insensitive email collision under on_conflict='error'
        # must fail atomically without inserting the brand-new row.
        mixed_file = tmp_path / "mixed_conflict.json"
        mixed_file.write_text(
            json.dumps(
                [
                    {
                        "id": 9999,
                        "username": "brand_new_user",
                        "email": "brandnew@example.com",
                        "first_name": "Brand",
                        "last_name": "New",
                        "password_hash": hash_password("BrandNew1@"),
                        "user_type": "regular",
                    },
                    {
                        "id": 9998,
                        "username": "email_collider",
                        "email": "CURRENT@EXAMPLE.COM",  # collides case-insensitively with id=101
                        "first_name": "Email",
                        "last_name": "Collider",
                        "password_hash": hash_password("Collider1@"),
                        "user_type": "regular",
                    },
                ]
            ),
            encoding="utf-8",
        )
        mixed_loaded = load_legacy_users(mixed_file)
        with pytest.raises(MigrationConflictError):
            migrate_users(db, mixed_loaded, on_conflict="error")

        # Verify atomic rollback: brand_new_user was NOT inserted.
        brand_new = db.execute(
            select(User).where(User.username == "brand_new_user")
        ).scalar_one_or_none()
        assert brand_new is None

        # With skip, brand_new_user is inserted and email_collider is skipped.
        skip_result = migrate_users(db, mixed_loaded, on_conflict="skip")
        assert skip_result.migrated_count == 1
        assert skip_result.skipped_count == 1
        assert skip_result.sequence_value == 9999


def test_preserve_non_argon2_flag_keeps_strong_kdfs_but_locks_incompatible(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    rows, passwords = _synthetic_legacy_fixture()
    subset = [r for r in rows if r["username"] in ("pbkdf2_user", "scrypt_user", "md5_user")]
    input_path = tmp_path / "non_argon2.json"
    input_path.write_text(json.dumps(subset), encoding="utf-8")

    loaded = load_legacy_users(input_path)
    with db_session_factory() as db:
        result = migrate_users(db, loaded, preserve_non_argon2=True)
        assert result.migrated_count == 3
        assert result.non_argon2_preserved_count == 2
        assert result.locked_for_reset_count == 1

        pbkdf2_row = db.execute(select(User).where(User.username == "pbkdf2_user")).scalar_one()
        scrypt_row = db.execute(select(User).where(User.username == "scrypt_user")).scalar_one()
        md5_row = db.execute(select(User).where(User.username == "md5_user")).scalar_one()

        assert verify_legacy_kdf(pbkdf2_row.password_hash, passwords["pbkdf2_user"]) is True
        assert verify_legacy_kdf(scrypt_row.password_hash, passwords["scrypt_user"]) is True
        assert is_locked_sentinel(md5_row.password_hash) is True


def test_csv_and_legacy_postgres_source_readers_end_to_end(
    postgres_db_url: str,
    migration_db_engine: Engine,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    # 1. Read from CSV and migrate.
    csv_path = tmp_path / "legacy_users.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "id",
                "username",
                "email",
                "first_name",
                "last_name",
                "password_hash",
                "user_type",
                "preferred_language",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "id": "300",
                "username": "csv_user",
                "email": "csv@example.com",
                "first_name": "Csv",
                "last_name": "User",
                "password_hash": hash_password("CsvPass1@"),
                "user_type": "regular",
                "preferred_language": "he",
            }
        )

    csv_loaded = load_legacy_users(csv_path)
    with db_session_factory() as db:
        csv_res = migrate_users(db, csv_loaded)
        assert csv_res.migrated_count == 1

    # 2. Read from a separate legacy PostgreSQL table (using 'password' column & no language col).
    with migration_db_engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS legacy_users_src"))
        conn.execute(
            text(
                """
                CREATE TABLE legacy_users_src (
                    id BIGINT PRIMARY KEY,
                    username TEXT NOT NULL,
                    email TEXT NOT NULL,
                    first_name TEXT NOT NULL,
                    last_name TEXT NOT NULL,
                    password TEXT NOT NULL,
                    user_type TEXT NOT NULL
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO legacy_users_src
                    (id, username, email, first_name, last_name, password, user_type)
                VALUES
                    (:id, :username, :email, :first_name, :last_name, :password, :user_type)
                """
            ),
            {
                "id": 450,
                "username": "pg_legacy_user",
                "email": "pglegacy@example.com",
                "first_name": "Pg",
                "last_name": "Legacy",
                "password": hash_password("PgLegacy1@"),
                "user_type": "system",
            },
        )

    try:
        pg_loaded = load_legacy_users(postgres_db_url, table_name="legacy_users_src")
        assert pg_loaded.source_kind == "postgres"
        assert pg_loaded.has_errors is False
        with db_session_factory() as db:
            pg_res = migrate_users(db, pg_loaded)
            assert pg_res.migrated_count == 1
            assert pg_res.sequence_value == 450
            migrated = db.execute(
                select(User).where(User.username == "pg_legacy_user")
            ).scalar_one()
            assert migrated.id == 450
            assert migrated.user_type == UserRole.SYSTEM.value
            assert migrated.preferred_language == "he"
    finally:
        with migration_db_engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS legacy_users_src"))


def test_cli_inspect_migrate_verify_end_to_end_and_zero_leakage(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    rows, passwords = _synthetic_legacy_fixture()
    input_path = tmp_path / "cli_legacy.json"
    input_path.write_text(json.dumps(rows), encoding="utf-8")
    reset_path = tmp_path / "cli_reset_report.json"

    creds_path = tmp_path / "cli_creds.json"
    creds_path.write_text(
        json.dumps(
            [
                {
                    "username": "current_user",
                    "password": passwords["current_user"],
                    "expect_login_success": True,
                    "expect_rehash": False,
                    "expected_role": "regular",
                },
                {
                    "username": "weak_argon2id_user",
                    "password": passwords["weak_argon2id_user"],
                    "expect_login_success": True,
                    "expect_rehash": True,
                    "expected_role": "regular",
                },
                {
                    "username": "argon2i_admin",
                    "password": passwords["argon2i_admin"],
                    "expect_login_success": True,
                    "expect_rehash": True,
                    "expected_role": "system",
                },
                {
                    "username": "inactive_valid_hash",
                    "password": passwords["inactive_valid_hash"],
                    "expect_login_success": False,
                },
                {
                    "username": "plaintext_user",
                    "password": passwords["plaintext_user"],
                    "expect_login_success": False,
                },
            ]
        ),
        encoding="utf-8",
    )

    all_secrets = [str(r["password_hash"]) for r in rows] + list(passwords.values())

    # 1. inspect
    inspect_out, inspect_err = io.StringIO(), io.StringIO()
    assert (
        cli_main(
            ["inspect", "--input", str(input_path), "--json"],
            stdout=inspect_out,
            stderr=inspect_err,
        )
        == 0
    )
    inspect_payload = json.loads(inspect_out.getvalue())
    assert inspect_payload["total_rows"] == 9
    assert inspect_payload["compatible_count"] == 5
    assert inspect_payload["rehash_on_login_count"] == 3
    assert inspect_payload["reset_required_count"] == 4

    # 2. migrate
    migrate_out, migrate_err = io.StringIO(), io.StringIO()
    assert (
        cli_main(
            [
                "migrate",
                "--input",
                str(input_path),
                "--database-url",
                postgres_db_url,
                "--reset-report",
                str(reset_path),
                "--json",
            ],
            stdout=migrate_out,
            stderr=migrate_err,
        )
        == 0
    )
    migrate_payload = json.loads(migrate_out.getvalue())
    assert migrate_payload["migrated_count"] == 9
    assert migrate_payload["locked_for_reset_count"] == 4
    assert migrate_payload["sequence_value"] == 1024

    # 3. verify
    verify_out, verify_err = io.StringIO(), io.StringIO()
    assert (
        cli_main(
            [
                "verify",
                "--database-url",
                postgres_db_url,
                "--credentials",
                str(creds_path),
                "--json",
            ],
            stdout=verify_out,
            stderr=verify_err,
        )
        == 0
    )
    verify_payload = json.loads(verify_out.getvalue())
    assert verify_payload["ok"] is True
    assert verify_payload["total_users"] == 9
    assert verify_payload["sequence_ok"] is True
    assert verify_payload["next_user_id"] == 1025
    assert verify_payload["locked_sentinel_count"] == 4
    assert verify_payload["unsafe_hash_count"] == 0
    assert verify_payload["inactive_login_blocked_ok"] is True
    assert verify_payload["locked_login_blocked_ok"] is True

    checks_by_user = {c["username"]: c for c in verify_payload["credential_checks"]}
    assert checks_by_user["weak_argon2id_user"]["rehashed_to_current_argon2id"] is True
    assert checks_by_user["argon2i_admin"]["rehashed_to_current_argon2id"] is True
    assert checks_by_user["current_user"]["rehashed_to_current_argon2id"] is False
    assert checks_by_user["inactive_valid_hash"]["passed"] is True
    assert checks_by_user["plaintext_user"]["passed"] is True

    # 4. Zero hash/password leakage across every CLI output and reset manifest.
    combined_outputs = (
        inspect_out.getvalue()
        + inspect_err.getvalue()
        + migrate_out.getvalue()
        + migrate_err.getvalue()
        + verify_out.getvalue()
        + verify_err.getvalue()
        + reset_path.read_text(encoding="utf-8")
    )
    for secret in all_secrets:
        assert secret not in combined_outputs

    # 5. Verify direct verify_migrated_users() detects tampered unsafe hashes.
    with db_session_factory() as db:
        bad_user = db.execute(select(User).where(User.username == "md5_user")).scalar_one()
        bad_user.password_hash = hashlib.md5(b"tampered").hexdigest()
        db.commit()

        tampered_report = verify_migrated_users(
            db,
            credentials=(
                CredentialProbe(username="current_user", password=passwords["current_user"]),
            ),
        )
        assert tampered_report.ok is False
        assert tampered_report.unsafe_hash_count == 1


def test_qa_edge_cases_inactive_upgradeable_validation_sequence_desync_and_text_cli(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Verify QA edge cases:
    - Hebrew UTF-8 names & exact email casing preserved.
    - Inactive user with upgradeable $argon2i$ hash is rejected (401 INVALID_CREDENTIALS)
      and neither rehashed nor granted a session.
    - Invalid input (bad role / case-insensitive duplicate email) fails cleanly without
      mutating DB and leaks zero hashes in CLI error output.
    - dry-run with on_conflict='error' still detects conflicts without mutating DB.
    - verify detects out-of-sync users_id_seq and exits non-zero in text & JSON CLI modes.
    - Empty legacy dataset migrates and verifies cleanly.
    """
    from app.core.models import UserSession
    from app.migration.service import MigrationValidationError

    # 1. Empty dataset on empty DB succeeds cleanly.
    empty_file = tmp_path / "empty.json"
    empty_file.write_text("[]", encoding="utf-8")
    with db_session_factory() as db:
        empty_res = migrate_users(db, load_legacy_users(empty_file))
        assert empty_res.migrated_count == 0
        empty_verify = verify_migrated_users(db)
        assert empty_verify.ok is True
        assert empty_verify.total_users == 0

    # 2. Invalid input (bad role + case-insensitive duplicate email) must not mutate DB
    #    and must never leak raw passwords/hashes in CLI stderr.
    leaked_pw = "DoNotLeakThisHash99!"
    bad_file = tmp_path / "invalid_legacy.json"
    bad_file.write_text(
        json.dumps(
            [
                {
                    "id": 11,
                    "username": "dup1",
                    "email": "Dup@Example.com",
                    "first_name": "First",
                    "last_name": "One",
                    "password_hash": leaked_pw,
                    "user_type": "regular",
                },
                {
                    "id": 12,
                    "username": "dup2",
                    "email": "dup@example.com",
                    "first_name": "Second",
                    "last_name": "Two",
                    "password_hash": leaked_pw,
                    "user_type": "admin_invalid_role",
                },
            ]
        ),
        encoding="utf-8",
    )
    bad_loaded = load_legacy_users(bad_file)
    assert bad_loaded.has_errors is True
    with db_session_factory() as db:
        with pytest.raises(MigrationValidationError):
            migrate_users(db, bad_loaded)
        assert db.execute(text("SELECT COUNT(*) FROM users")).scalar_one() == 0

    val_out, val_err = io.StringIO(), io.StringIO()
    assert (
        cli_main(
            [
                "migrate",
                "--input",
                str(bad_file),
                "--database-url",
                postgres_db_url,
                "--json",
            ],
            stdout=val_out,
            stderr=val_err,
        )
        == 1
    )
    assert leaked_pw not in (val_out.getvalue() + val_err.getvalue())
    err_payload = json.loads(val_err.getvalue())
    assert err_payload["error"] == "VALIDATION_ERROR"

    # 3. Hebrew names, email casing, and inactive user with upgradeable $argon2i$ hash.
    inactive_pw = "InactiveArgon2i1@"
    argon2i_hash = PasswordHasher(
        time_cost=2, memory_cost=16384, parallelism=2, type=Type.I
    ).hash(inactive_pw)
    hebrew_file = tmp_path / "hebrew_and_inactive.json"
    hebrew_file.write_text(
        json.dumps(
            [
                {
                    "id": 700,
                    "username": "hebrew_inactive",
                    "email": "Noa.Cohen@Example.IL",
                    "first_name": "נועה",
                    "last_name": "כהן",
                    "password_hash": argon2i_hash,
                    "user_type": "inactive",
                    "preferred_language": "he",
                    "created_at": "2023-03-10T10:00:00Z",
                }
            ]
        ),
        encoding="utf-8",
    )

    # Run CLI migrate in text mode (non-JSON) and confirm zero secret leakage.
    mig_out, mig_err = io.StringIO(), io.StringIO()
    assert (
        cli_main(
            [
                "migrate",
                "--input",
                str(hebrew_file),
                "--database-url",
                postgres_db_url,
            ],
            stdout=mig_out,
            stderr=mig_err,
        )
        == 0
    )
    assert argon2i_hash not in (mig_out.getvalue() + mig_err.getvalue())
    assert inactive_pw not in (mig_out.getvalue() + mig_err.getvalue())

    with db_session_factory() as db:
        migrated = db.execute(select(User).where(User.id == 700)).scalar_one()
        assert migrated.email == "Noa.Cohen@Example.IL"
        assert migrated.first_name == "נועה"
        assert migrated.last_name == "כהן"

        # Inactive user with upgradeable hash must be rejected AND NOT rehashed or given session.
        with pytest.raises(AppError) as exc_info:
            authenticate_user(
                db,
                LoginRequest(username="hebrew_inactive", password=inactive_pw),
                AuthSettings(),
            )
        assert exc_info.value.status_code == 401
        assert exc_info.value.code == ErrorCode.INVALID_CREDENTIALS.value

        db.refresh(migrated)
        assert migrated.password_hash == argon2i_hash
        session_count = db.execute(select(UserSession)).scalars().all()
        assert len(session_count) == 0

        # 4. dry_run=True with on_conflict='error' still detects conflicts.
        with pytest.raises(MigrationConflictError):
            migrate_users(
                db,
                load_legacy_users(hebrew_file),
                dry_run=True,
                on_conflict="error",
            )

        # 5. Manually desync users_id_seq behind max_user_id and verify detection.
        db.execute(text("SELECT setval(pg_get_serial_sequence('users', 'id'), 10, true)"))
        db.commit()

        desync_report = verify_migrated_users(db)
        assert desync_report.ok is False
        assert desync_report.sequence_ok is False
        assert desync_report.next_user_id == 11
        assert desync_report.max_user_id == 700

    # CLI verify in text mode exits 1 on desynced sequence and leaks zero secrets.
    ver_out, ver_err = io.StringIO(), io.StringIO()
    assert (
        cli_main(
            ["verify", "--database-url", postgres_db_url],
            stdout=ver_out,
            stderr=ver_err,
        )
        == 1
    )
    assert "FAILED" in ver_out.getvalue()
    assert argon2i_hash not in (ver_out.getvalue() + ver_err.getvalue())
