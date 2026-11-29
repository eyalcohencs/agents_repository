"""Unit tests for legacy user migration tooling (T-019)."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from argon2 import PasswordHasher, Type

from app.auth.passwords import hash_password, verify_password_constant_time
from app.migration.cli import main as cli_main
from app.migration.formats import (
    LOCKED_SENTINEL_PREFIX,
    HashCategory,
    classify_password_hash,
    generate_locked_sentinel,
    is_locked_sentinel,
)
from app.migration.legacy_hashes import (
    hash_django_pbkdf2_sha256,
    hash_werkzeug_pbkdf2_sha256,
    hash_werkzeug_scrypt,
    verify_legacy_kdf,
    verify_legacy_pbkdf2_sha256,
    verify_legacy_scrypt,
)
from app.migration.readers import (
    LegacyUserRecord,
    load_legacy_users,
    normalize_postgres_url,
    scrub_database_url,
    validate_legacy_rows,
)
from app.migration.service import (
    CredentialProbe,
    ResetManifestEntry,
    inspect_legacy_users,
    write_reset_manifest,
)


def _ab64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=").replace("+", ".")


def _make_passlib_pbkdf2_sha256(password: str, rounds: int = 29_000) -> str:
    salt = b"0123456789abcdef"
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds, dklen=32)
    return f"$pbkdf2-sha256${rounds}${_ab64_encode(salt)}${_ab64_encode(digest)}"


def _make_mcf_scrypt(password: str, ln: int = 14, r: int = 8, p: int = 1) -> str:
    salt = b"saltsaltsaltsalt"
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=1 << ln,
        r=r,
        p=p,
        dklen=32,
    )
    return f"$scrypt$ln={ln},r={r},p={p}${_ab64_encode(salt)}${_ab64_encode(digest)}"


# ---------------------------------------------------------------------------
# Hash format classifier & locked sentinels
# ---------------------------------------------------------------------------


def test_classify_argon2id_current_and_upgradeable_variants() -> None:
    current = hash_password("StrongPass1@")
    current_cls = classify_password_hash(current)
    assert current_cls.category == HashCategory.ARGON2ID_CURRENT
    assert current_cls.detected_format == "argon2id_current"
    assert current_cls.compatible_with_current_auth is True
    assert current_cls.needs_rehash_on_login is False
    assert current_cls.requires_reset_by_default is False
    assert current_cls.params["memory_cost"] == 65_536
    assert current_cls.params["time_cost"] == 3
    assert current_cls.params["parallelism"] == 4

    weak_id = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID).hash(
        "WeakArgon1@"
    )
    weak_cls = classify_password_hash(weak_id)
    assert weak_cls.category == HashCategory.ARGON2_UPGRADEABLE
    assert weak_cls.detected_format == "argon2id_weak_params"
    assert weak_cls.compatible_with_current_auth is True
    assert weak_cls.needs_rehash_on_login is True
    assert weak_cls.requires_reset_by_default is False

    argon2i = PasswordHasher(time_cost=2, memory_cost=16384, parallelism=2, type=Type.I).hash(
        "Argon2iPass1@"
    )
    argon2i_cls = classify_password_hash(argon2i)
    assert argon2i_cls.category == HashCategory.ARGON2_UPGRADEABLE
    assert argon2i_cls.detected_format == "argon2i"
    assert argon2i_cls.compatible_with_current_auth is True
    assert argon2i_cls.needs_rehash_on_login is True

    argon2d = PasswordHasher(time_cost=2, memory_cost=16384, parallelism=2, type=Type.D).hash(
        "Argon2dPass1@"
    )
    argon2d_cls = classify_password_hash(argon2d)
    assert argon2d_cls.category == HashCategory.ARGON2_UPGRADEABLE
    assert argon2d_cls.detected_format == "argon2d"
    assert argon2d_cls.compatible_with_current_auth is True
    assert argon2d_cls.needs_rehash_on_login is True


def test_classify_strong_non_argon2_kdfs() -> None:
    werkzeug_pbkdf2 = hash_werkzeug_pbkdf2_sha256("Legacy1@", iterations=10_000)
    wp_cls = classify_password_hash(werkzeug_pbkdf2)
    assert wp_cls.category == HashCategory.LEGACY_PBKDF2_SHA256
    assert wp_cls.detected_format == "werkzeug_pbkdf2_sha256"
    assert wp_cls.is_strong_kdf is True
    assert wp_cls.compatible_with_current_auth is False
    assert wp_cls.requires_reset_by_default is True
    assert wp_cls.params["iterations"] == 10_000

    django_pbkdf2 = hash_django_pbkdf2_sha256("Legacy1@", iterations=15_000)
    dp_cls = classify_password_hash(django_pbkdf2)
    assert dp_cls.category == HashCategory.LEGACY_PBKDF2_SHA256
    assert dp_cls.detected_format == "django_pbkdf2_sha256"
    assert dp_cls.params["iterations"] == 15_000

    passlib_pbkdf2 = _make_passlib_pbkdf2_sha256("Legacy1@", rounds=12_000)
    pp_cls = classify_password_hash(passlib_pbkdf2)
    assert pp_cls.category == HashCategory.LEGACY_PBKDF2_SHA256
    assert pp_cls.detected_format == "passlib_pbkdf2_sha256"
    assert pp_cls.params["iterations"] == 12_000

    werkzeug_scrypt = hash_werkzeug_scrypt("Legacy1@", n=1024, r=8, p=1)
    ws_cls = classify_password_hash(werkzeug_scrypt)
    assert ws_cls.category == HashCategory.LEGACY_SCRYPT
    assert ws_cls.detected_format == "werkzeug_scrypt"
    assert ws_cls.params["n"] == 1024

    mcf_scrypt = _make_mcf_scrypt("Legacy1@", ln=10, r=8, p=1)
    ms_cls = classify_password_hash(mcf_scrypt)
    assert ms_cls.category == HashCategory.LEGACY_SCRYPT
    assert ms_cls.detected_format == "scrypt_mcf"
    assert ms_cls.params["n"] == 1024

    bcrypt_sample = "$2b$12$" + "a" * 53
    bc_cls = classify_password_hash(bcrypt_sample)
    assert bc_cls.category == HashCategory.LEGACY_BCRYPT
    assert bc_cls.detected_format == "bcrypt"
    assert bc_cls.params["cost"] == 12
    assert bc_cls.requires_reset_by_default is True


@pytest.mark.parametrize(
    ("raw_hash", "expected_format"),
    [
        (None, "empty"),
        ("", "empty"),
        ("   ", "empty"),
        ("hunter2", "plaintext_or_unknown"),
        (hashlib.md5(b"secret").hexdigest(), "md5_hex"),
        (hashlib.sha1(b"secret").hexdigest(), "sha1_hex"),
        (hashlib.sha256(b"secret").hexdigest(), "sha256_hex"),
        (hashlib.sha512(b"secret").hexdigest(), "sha512_hex"),
        ("md5$salt$deadbeef", "weak_prefixed_hash"),
        ("{SHA}deadbeef", "weak_prefixed_hash"),
        ("$argon2id$v=19$m=65536,t=3,p=4$!!!notb64$bad", "malformed_argon2"),
        ("$argon2id$truncated", "malformed_argon2"),
        ("pbkdf2:sha256:0$salt$deadbeef", "malformed_pbkdf2"),
        ("scrypt:3:8:1$salt$deadbeef", "malformed_scrypt"),
        ("$2b$12$too_short", "malformed_bcrypt"),
        ("$2b$99$" + "a" * 53, "malformed_bcrypt"),
        (f"{LOCKED_SENTINEL_PREFIX}{'0' * 32}", "locked_sentinel"),
    ],
)
def test_classify_incompatible_and_malformed_hashes(
    raw_hash: str | None,
    expected_format: str,
) -> None:
    cls = classify_password_hash(raw_hash)
    assert cls.category == HashCategory.INCOMPATIBLE
    assert cls.detected_format == expected_format
    assert cls.compatible_with_current_auth is False
    assert cls.requires_reset_by_default is True
    if raw_hash and raw_hash.strip():
        assert raw_hash.strip() not in cls.reason


def test_locked_sentinel_format_uniqueness_and_constant_time_rejection() -> None:
    s1 = generate_locked_sentinel()
    s2 = generate_locked_sentinel()
    assert s1 != s2
    assert is_locked_sentinel(s1) is True
    assert is_locked_sentinel(hash_password("ValidPass1@")) is False
    assert re.fullmatch(r"^!RESET_REQUIRED![0-9a-f]{32}$", s1) is not None
    assert verify_password_constant_time(s1, "anything") is False
    assert verify_password_constant_time(s1, s1) is False


# ---------------------------------------------------------------------------
# Pure-stdlib legacy KDF verifiers
# ---------------------------------------------------------------------------


def test_stdlib_legacy_pbkdf2_and_scrypt_verifiers() -> None:
    secret = "TrailRunner1@"
    wrong = "WrongPass1@"

    wp = hash_werkzeug_pbkdf2_sha256(secret, iterations=5_000)
    dp = hash_django_pbkdf2_sha256(secret, iterations=5_000)
    pp = _make_passlib_pbkdf2_sha256(secret, rounds=5_000)
    ws = hash_werkzeug_scrypt(secret, n=1024, r=8, p=1)
    ms = _make_mcf_scrypt(secret, ln=10, r=8, p=1)

    for candidate in (wp, dp, pp):
        assert verify_legacy_pbkdf2_sha256(candidate, secret) is True
        assert verify_legacy_pbkdf2_sha256(candidate, wrong) is False
        assert verify_legacy_kdf(candidate, secret) is True
        assert verify_legacy_kdf(candidate, wrong) is False

    for candidate in (ws, ms):
        assert verify_legacy_scrypt(candidate, secret) is True
        assert verify_legacy_scrypt(candidate, wrong) is False
        assert verify_legacy_kdf(candidate, secret) is True
        assert verify_legacy_kdf(candidate, wrong) is False

    # DoS guardrail & malformed inputs safely return False.
    assert verify_legacy_pbkdf2_sha256("pbkdf2:sha256:999999999$salt$" + "a" * 64, secret) is False
    assert verify_legacy_scrypt("scrypt:1048576:8:1$salt$" + "a" * 64, secret) is False
    assert verify_legacy_kdf("plaintext_not_a_hash", secret) is False
    assert verify_legacy_kdf("$2b$12$" + "a" * 53, secret) is False


# ---------------------------------------------------------------------------
# Input readers, validation, and secret redaction
# ---------------------------------------------------------------------------


def test_validate_legacy_rows_detects_duplicates_case_insensitive_email_and_bad_roles() -> None:
    rows = [
        {
            "id": 10,
            "username": "alice",
            "email": "Alice@Example.COM",
            "first_name": "Alice",
            "last_name": "Rider",
            "password_hash": hash_password("Pass1@Alice"),
            "user_type": "regular",
            "preferred_language": "en",
            "created_at": "2024-01-15T10:30:00Z",
        },
        {
            "id": 10,  # duplicate id
            "username": "alice",  # duplicate username
            "email": "alice@example.com",  # case-insensitive duplicate email
            "first_name": "Alicia",
            "last_name": "Clone",
            "password_hash": "plain_pw",
            "user_type": "regular",
        },
        {
            "id": 20,
            "username": "badrole",
            "email": "badrole@example.com",
            "first_name": "Bad",
            "last_name": "Role",
            "password_hash": "plain_pw",
            "user_type": "superuser",  # invalid role
            "preferred_language": "fr",  # invalid language
            "created_at": "not-a-timestamp",  # invalid created_at
        },
        {
            "id": True,  # invalid bool id
            "username": "",
            "email": "not-an-email",
            "first_name": "",
            "last_name": "Missing",
            "user_type": "",
        },
    ]

    loaded = validate_legacy_rows(rows, source_kind="json")
    assert loaded.has_errors is True
    assert loaded.total_rows_read == 4
    assert len(loaded.records) == 1
    assert loaded.records[0].id == 10
    assert loaded.records[0].preferred_language == "en"
    assert loaded.records[0].created_at == datetime(2024, 1, 15, 10, 30, tzinfo=UTC)

    codes = {issue.code for issue in loaded.issues}
    assert "DUPLICATE_ID" in codes
    assert "DUPLICATE_USERNAME" in codes
    assert "DUPLICATE_EMAIL_CASE_INSENSITIVE" in codes
    assert "INVALID_USER_TYPE" in codes
    assert "INVALID_LANGUAGE" in codes
    assert "INVALID_CREATED_AT" in codes
    assert "INVALID_ID" in codes
    assert "MISSING_FIELD" in codes
    assert "INVALID_EMAIL" in codes


def test_json_and_csv_readers_preserve_defaults_and_redact_repr(tmp_path: Path) -> None:
    raw_hash = hash_password("SecretTrail1@")
    json_file = tmp_path / "legacy.json"
    json_file.write_text(
        json.dumps(
            {
                "users": [
                    {
                        "id": 42,
                        "username": "dana",
                        "email": "dana@example.com",
                        "first_name": "Dana",
                        "last_name": "Cohen",
                        "password_hash": raw_hash,
                        "user_type": "system",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded_json = load_legacy_users(json_file)
    assert loaded_json.has_errors is False
    assert len(loaded_json.records) == 1
    rec = loaded_json.records[0]
    assert rec.id == 42
    assert rec.preferred_language == "he"
    assert rec.user_type == "system"
    assert raw_hash not in repr(rec)
    assert "<redacted>" in repr(rec)

    probe = CredentialProbe(username="dana", password="SecretTrail1@")
    assert "SecretTrail1@" not in repr(probe)
    assert "<redacted>" in repr(probe)

    csv_file = tmp_path / "legacy.csv"
    with csv_file.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "id",
                "username",
                "email",
                "first_name",
                "last_name",
                "password",
                "user_type",
                "preferred_language",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "id": "55",
                "username": "noam",
                "email": "noam@example.com",
                "first_name": "Noam",
                "last_name": "Levi",
                "password": hashlib.md5(b"oldpass").hexdigest(),
                "user_type": "inactive",
                "preferred_language": "",
            }
        )

    loaded_csv = load_legacy_users(csv_file)
    assert loaded_csv.has_errors is False
    assert loaded_csv.source_kind == "csv"
    assert loaded_csv.records[0].id == 55
    assert loaded_csv.records[0].preferred_language == "he"
    assert loaded_csv.records[0].user_type == "inactive"


def test_url_normalization_and_credential_scrubbing() -> None:
    assert (
        normalize_postgres_url("postgres://user:secret@localhost:5432/legacy")
        == "postgresql+psycopg://user:secret@localhost:5432/legacy"
    )
    scrubbed = scrub_database_url("postgresql+psycopg://admin:SuperSecret99@db.local:5432/ontrack")
    assert "SuperSecret99" not in scrubbed
    assert "admin:***@db.local:5432/ontrack" in scrubbed


def test_reset_manifest_and_cli_inspect_leak_zero_hashes(tmp_path: Path) -> None:
    plaintext_secret = "PlaintextSecret99!"
    md5_secret = hashlib.md5(b"md5secret").hexdigest()
    argon2_secret = hash_password("ArgonSecret1@")

    input_file = tmp_path / "legacy_users.json"
    input_file.write_text(
        json.dumps(
            [
                {
                    "id": 1,
                    "username": "u_argon",
                    "email": "argon@example.com",
                    "first_name": "A",
                    "last_name": "User",
                    "password_hash": argon2_secret,
                    "user_type": "regular",
                },
                {
                    "id": 2,
                    "username": "u_plain",
                    "email": "plain@example.com",
                    "first_name": "P",
                    "last_name": "User",
                    "password_hash": plaintext_secret,
                    "user_type": "regular",
                },
                {
                    "id": 3,
                    "username": "u_md5",
                    "email": "md5@example.com",
                    "first_name": "M",
                    "last_name": "User",
                    "password_hash": md5_secret,
                    "user_type": "system",
                },
            ]
        ),
        encoding="utf-8",
    )

    loaded = load_legacy_users(input_file)
    report = inspect_legacy_users(loaded)
    assert report.total_rows == 3
    assert report.compatible_count == 1
    assert report.reset_required_count == 2
    assert report.role_counts == {"regular": 2, "system": 1}

    # CLI inspect output (text & json) must never contain any hash or plaintext password.
    for extra_args in ([], ["--json"]):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        code = cli_main(
            ["inspect", "--input", str(input_file), *extra_args],
            stdout=out_buf,
            stderr=err_buf,
        )
        assert code == 0
        combined = out_buf.getvalue() + err_buf.getvalue()
        assert plaintext_secret not in combined
        assert md5_secret not in combined
        assert argon2_secret not in combined

    # Reset manifest JSON & CSV must strictly contain only safe identity/reason columns.
    entries = [
        ResetManifestEntry(
            id=2,
            username="u_plain",
            email="plain@example.com",
            user_type="regular",
            detected_format="plaintext_or_unknown",
            reason="Unrecognized or plaintext password format; support-assisted reset required.",
        )
    ]
    json_report = tmp_path / "reset.json"
    csv_report = tmp_path / "reset.csv"
    write_reset_manifest(entries, json_report)
    write_reset_manifest(entries, csv_report)

    json_text = json_report.read_text(encoding="utf-8")
    csv_text = csv_report.read_text(encoding="utf-8")
    for text_content in (json_text, csv_text):
        assert plaintext_secret not in text_content
        assert "password_hash" not in text_content
        assert "u_plain" in text_content

    parsed_json = json.loads(json_text)
    assert parsed_json["count"] == 1
    assert set(parsed_json["accounts"][0].keys()) == {
        "id",
        "username",
        "email",
        "user_type",
        "detected_format",
        "reason",
    }

    with csv_report.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == [
            "id",
            "username",
            "email",
            "user_type",
            "detected_format",
            "reason",
        ]


def test_legacy_user_record_is_frozen() -> None:
    rec = LegacyUserRecord(
        row_number=1,
        id=1,
        username="frozen",
        email="frozen@example.com",
        first_name="F",
        last_name="R",
        password_hash="x",
        user_type="regular",
        preferred_language="he",
        created_at=datetime.now(UTC),
    )
    with pytest.raises(AttributeError):
        rec.username = "mutated"  # type: ignore[misc]


def test_classify_argon2_rejects_memory_cost_below_8_times_parallelism() -> None:
    # RFC 9106 requires memory_cost >= 8 * parallelism; argon2-cffi raises VerificationError
    # on m=8,p=4, so migration must classify it as INCOMPATIBLE and flag for reset.
    invalid_mp = (
        "$argon2id$v=19$m=8,t=1,p=4$"
        "AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    )
    cls = classify_password_hash(invalid_mp)
    assert cls.category == HashCategory.INCOMPATIBLE
    assert cls.detected_format == "malformed_argon2"
    assert cls.compatible_with_current_auth is False
    assert cls.requires_reset_by_default is True

    # Current cost params but shorter hash_len must still be classified as upgradeable.
    short_digest = PasswordHasher(
        time_cost=3,
        memory_cost=65_536,
        parallelism=4,
        hash_len=16,
        salt_len=16,
        type=Type.ID,
    ).hash("ShortDigest1@")
    short_cls = classify_password_hash(short_digest)
    assert short_cls.category == HashCategory.ARGON2_UPGRADEABLE
    assert short_cls.compatible_with_current_auth is True
    assert short_cls.needs_rehash_on_login is True


def test_classify_additional_legacy_kdf_variants_and_boundaries() -> None:
    # Werkzeug PBKDF2 without explicit iterations defaults to 260_000.
    secret = "DefaultIter1@"
    salt = "fixedsalt"
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        secret.encode("utf-8"),
        salt.encode("utf-8"),
        260_000,
        dklen=32,
    ).hex()
    werkzeug_default = f"pbkdf2:sha256${salt}${digest}"
    wd_cls = classify_password_hash(werkzeug_default)
    assert wd_cls.category == HashCategory.LEGACY_PBKDF2_SHA256
    assert wd_cls.detected_format == "werkzeug_pbkdf2_sha256"
    assert wd_cls.params["iterations"] == 260_000
    assert verify_legacy_pbkdf2_sha256(werkzeug_default, secret) is True
    assert verify_legacy_pbkdf2_sha256(werkzeug_default, "WrongPass1@") is False

    # Unsupported PBKDF2 digest (sha1) -> INCOMPATIBLE.
    sha1_pbkdf2 = f"pbkdf2:sha1:10000$salt${'a' * 40}"
    assert classify_password_hash(sha1_pbkdf2).category == HashCategory.INCOMPATIBLE

    # Bcrypt $2a$/$2y$ variants and cost boundaries (4..31 valid; 3, 32, $2$ invalid).
    for valid_bcrypt, expected_cost in (
        ("$2a$04$" + "a" * 53, 4),
        ("$2y$31$" + "b" * 53, 31),
    ):
        bc_cls = classify_password_hash(valid_bcrypt)
        assert bc_cls.category == HashCategory.LEGACY_BCRYPT
        assert bc_cls.params["cost"] == expected_cost

    for invalid_bcrypt in (
        "$2b$03$" + "a" * 53,
        "$2b$32$" + "a" * 53,
        "$2$12$" + "a" * 53,
    ):
        bad_cls = classify_password_hash(invalid_bcrypt)
        assert bad_cls.category == HashCategory.INCOMPATIBLE
        assert bad_cls.detected_format == "malformed_bcrypt"

    # MCF scrypt using standard base64 (+ and = padding) instead of passlib ab64.
    std_salt = b"\xfb\xff\xfe\xfd\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a\x0b\x0c"
    std_digest = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=std_salt,
        n=1024,
        r=8,
        p=1,
        dklen=32,
    )
    std_mcf = (
        f"$scrypt$ln=10,r=8,p=1$"
        f"{base64.b64encode(std_salt).decode('ascii')}$"
        f"{base64.b64encode(std_digest).decode('ascii')}"
    )
    assert "+" in std_mcf and "=" in std_mcf
    mcf_cls = classify_password_hash(std_mcf)
    assert mcf_cls.category == HashCategory.LEGACY_SCRYPT
    assert verify_legacy_scrypt(std_mcf, secret) is True
    assert verify_legacy_scrypt(std_mcf, "WrongPass1@") is False


def test_readers_reject_sql_injection_table_name_and_handle_timestamps_and_types() -> None:
    from app.migration.readers import read_legacy_users_postgres

    with pytest.raises(ValueError, match="Invalid SQL table identifier"):
        read_legacy_users_postgres(
            "postgresql://u:p@localhost:5432/db",
            table_name="users; DROP TABLE users;--",
        )

    rows = [
        {
            "id": 0,
            "username": "zero_id",
            "email": "zero@example.com",
            "first_name": "Zero",
            "last_name": "Id",
            "password_hash": 999888777,
            "user_type": "regular",
        },
        {
            "id": -5,
            "username": "neg_id",
            "email": "neg@example.com",
            "first_name": "Neg",
            "last_name": "Id",
            "password_hash": "plain",
            "user_type": "regular",
        },
        {
            "id": " 77 ",
            "username": "tz_user",
            "email": "tz@example.com",
            "first_name": "נועה",
            "last_name": "כהן",
            "password_hash": hash_password("TzPass1@"),
            "user_type": "regular",
            "created_at": "2024-06-01T15:00:00+03:00",
        },
        {
            "id": 78,
            "username": "naive_tz_user",
            "email": "naive@example.com",
            "first_name": "Dan",
            "last_name": "Bar",
            "password_hash": hash_password("NaivePass1@"),
            "user_type": "regular",
            "created_at": "2024-06-01T12:00:00",
        },
    ]
    loaded = validate_legacy_rows(rows, source_kind="json")
    assert loaded.has_errors is True
    assert len(loaded.records) == 2
    assert loaded.records[0].id == 77
    assert loaded.records[0].first_name == "נועה"
    assert loaded.records[0].last_name == "כהן"
    assert loaded.records[0].created_at == datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
    assert loaded.records[1].created_at == datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
    assert any(issue.code == "INVALID_PASSWORD_HASH_TYPE" for issue in loaded.issues)
    assert all("999888777" not in issue.message for issue in loaded.issues)


def test_cli_scrubs_raw_and_normalized_database_url_on_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    input_file = tmp_path / "one_user.json"
    input_file.write_text(
        json.dumps(
            [
                {
                    "id": 1,
                    "username": "alice",
                    "email": "alice@example.com",
                    "first_name": "Alice",
                    "last_name": "Test",
                    "password_hash": hash_password("AlicePass1@"),
                    "user_type": "regular",
                }
            ]
        ),
        encoding="utf-8",
    )

    raw_url = "postgres://admin:TopSecretUrl99@db.local:5432/ontrack"
    normalized_url = normalize_postgres_url(raw_url)

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(f"Connection failed for {normalized_url}")

    monkeypatch.setattr("app.migration.cli.migrate_users_to_database", _boom)

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = cli_main(
        ["migrate", "--input", str(input_file), "--database-url", raw_url],
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code == 1
    combined = out_buf.getvalue() + err_buf.getvalue()
    assert "TopSecretUrl99" not in combined
    assert "admin:***@db.local:5432/ontrack" in combined


def test_cli_hides_sqlalchemy_parameters_and_unquoted_db_password_on_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from sqlalchemy.exc import IntegrityError

    argon2_secret = hash_password("SecretArgonPass1@")
    input_file = tmp_path / "one_user_sqla.json"
    input_file.write_text(
        json.dumps(
            [
                {
                    "id": 1,
                    "username": "alice",
                    "email": "alice@example.com",
                    "first_name": "Alice",
                    "last_name": "Test",
                    "password_hash": argon2_secret,
                    "user_type": "regular",
                }
            ]
        ),
        encoding="utf-8",
    )

    encoded_url = "postgres://admin:Top%23Secret%2F99@db.local:5432/ontrack"

    def _raise_sqla(*_args: object, **_kwargs: object) -> object:
        raise IntegrityError(
            "INSERT INTO users (password_hash) VALUES (:password_hash)",
            {"password_hash": argon2_secret},
            RuntimeError(
                "duplicate key on connection Top#Secret/99 "
                f"[parameters: {{'password_hash': '{argon2_secret}'}}]"
            ),
        )

    monkeypatch.setattr("app.migration.cli.migrate_users_to_database", _raise_sqla)

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = cli_main(
        ["migrate", "--input", str(input_file), "--database-url", encoded_url],
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code == 1
    combined = out_buf.getvalue() + err_buf.getvalue()
    assert argon2_secret not in combined
    assert "Top%23Secret%2F99" not in combined
    assert "Top#Secret/99" not in combined
    assert "[parameters: <redacted>]" in combined


def test_readers_reject_nul_bytes_in_required_text_fields() -> None:
    rows = [
        {
            "id": 1,
            "username": "alice\x00null",
            "email": "alice@example.com",
            "first_name": "Alice",
            "last_name": "Rider",
            "password_hash": hash_password("Valid1@Pass"),
            "user_type": "regular",
        },
        {
            "id": 2,
            "username": "bob",
            "email": "bob\x00@example.com",
            "first_name": "Bob\x00",
            "last_name": "\x00Smith",
            "password_hash": hash_password("Valid1@Pass"),
            "user_type": "regular",
        },
    ]
    loaded = validate_legacy_rows(rows, source_kind="json")
    assert loaded.has_errors is True
    assert loaded.records == ()
    fields = {issue.field for issue in loaded.issues}
    assert {"username", "email", "first_name", "last_name"}.issubset(fields)


def test_write_reset_manifest_neutralizes_csv_formula_injection_and_sets_0600_mode(
    tmp_path: Path,
) -> None:
    import os
    import stat

    entries = [
        ResetManifestEntry(
            id=1,
            username="=CMD|' /C calc'!A0",
            email="+evil@example.com",
            user_type="regular",
            detected_format="plaintext_or_unknown",
            reason="@SUM(1+1)",
        ),
        ResetManifestEntry(
            id=2,
            username="-2+3",
            email="  =HYPERLINK(\"http://evil\")@example.com",
            user_type="regular",
            detected_format="md5_hex",
            reason="\t=1+1",
        ),
        ResetManifestEntry(
            id=3,
            username="\r+1+1",
            email="normal@example.com",
            user_type="system",
            detected_format="empty",
            reason="Missing or empty password hash; support-assisted reset required.",
        ),
    ]

    csv_path = tmp_path / "reset_formula.csv"
    json_path = tmp_path / "reset_perms.json"
    # Pre-create with permissive 0o644 to verify write_reset_manifest tightens mode to 0o600.
    csv_path.write_text("old", encoding="utf-8")
    json_path.write_text("old", encoding="utf-8")
    os.chmod(csv_path, 0o644)
    os.chmod(json_path, 0o644)

    write_reset_manifest(entries, csv_path)
    write_reset_manifest(entries, json_path)

    assert stat.S_IMODE(csv_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(json_path.stat().st_mode) == 0o600

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 3
    assert rows[0]["username"] == "'=CMD|' /C calc'!A0"
    assert rows[0]["email"] == "'+evil@example.com"
    assert rows[0]["reason"] == "'@SUM(1+1)"
    assert rows[1]["username"] == "'-2+3"
    assert rows[1]["email"] == "'  =HYPERLINK(\"http://evil\")@example.com"
    assert rows[1]["reason"] == "'\t=1+1"
    assert rows[2]["username"] == "'\r+1+1"
    assert rows[2]["email"] == "normal@example.com"
    assert rows[2]["reason"].startswith("Missing")


def test_verify_legacy_scrypt_caps_parallelism_p_at_16() -> None:
    secret = "ScryptCap1@"
    excessive_werkzeug = f"scrypt:1024:8:17$salt${'a' * 64}"
    salt_b64 = _ab64_encode(b"saltsaltsaltsalt")
    digest_b64 = _ab64_encode(b"a" * 32)
    excessive_mcf = f"$scrypt$ln=10,r=8,p=17${salt_b64}${digest_b64}"
    assert verify_legacy_scrypt(excessive_werkzeug, secret) is False
    assert verify_legacy_scrypt(excessive_mcf, secret) is False


def test_create_engine_passes_hide_parameters_true(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.migration import readers as readers_mod
    from app.migration import service as service_mod

    observed_calls: list[dict[str, object]] = []

    def _fake_create_engine(_url: str, **kwargs: object) -> object:
        observed_calls.append(dict(kwargs))
        raise RuntimeError("stop-after-capture")

    monkeypatch.setattr(readers_mod, "create_engine", _fake_create_engine)
    monkeypatch.setattr(service_mod, "create_engine", _fake_create_engine)

    with pytest.raises(RuntimeError, match="stop-after-capture"):
        readers_mod.read_legacy_users_postgres("postgresql://u:p@localhost:5432/db")

    empty_loaded = validate_legacy_rows([], source_kind="json")
    with pytest.raises(RuntimeError, match="stop-after-capture"):
        service_mod.migrate_users_to_database("postgresql://u:p@localhost:5432/db", empty_loaded)

    with pytest.raises(RuntimeError, match="stop-after-capture"):
        service_mod.verify_migrated_database("postgresql://u:p@localhost:5432/db")

    assert len(observed_calls) == 3
    assert all(call.get("hide_parameters") is True for call in observed_calls)
