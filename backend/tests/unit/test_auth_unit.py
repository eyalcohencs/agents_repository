"""Comprehensive unit tests for T-010 auth, multi-tab sessions, RBAC, contribution, and CSRF."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher, Type
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from starlette.types import Message, Receive, Scope, Send

from app.auth import (
    AuthenticatedSession,
    AuthSettings,
    CSRFMiddleware,
    auth_router,
    current_session,
    current_user,
    get_auth_settings,
    hash_password,
    needs_rehash,
    normalize_origin,
    require_admin,
    users_router,
    verify_password,
)
from app.auth.config import build_same_origin
from app.auth.dependencies import (
    generate_session_token,
    hash_session_token,
    resolve_authenticated_session,
)
from app.auth.passwords import (
    DUMMY_PASSWORD_HASH,
    verify_password_constant_time,
)
from app.auth.service import (
    authenticate_user,
    logout_session,
    register_user,
)
from app.contracts.common import ContributionLevelKey, ErrorCode, UploadStatus, UserRole
from app.contracts.schemas import LoginRequest, RegisterRequest
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.errors import AppError, register_error_handlers
from app.core.models import Upload, User, UserSession
from app.users import (
    ContributionLevelSchema,
    count_active_uploads,
    derive_contribution_level,
    get_user_contribution_level,
)

# ---------------------------------------------------------------------------
# Minimal in-memory SQLAlchemy Session double for fast isolated unit tests
# ---------------------------------------------------------------------------


class _FakeDiag:
    def __init__(self, constraint_name: str | None) -> None:
        self.constraint_name = constraint_name


class _FakePgOrig(Exception):
    def __init__(
        self,
        message: str,
        *,
        sqlstate: str = "23505",
        constraint_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.diag = _FakeDiag(constraint_name)


class _FakeResult:
    def __init__(
        self,
        *,
        rows: list[Any] | None = None,
        scalar: Any = None,
        rowcount: int = 0,
    ) -> None:
        self._rows = rows or []
        self._scalar = scalar
        self.rowcount = rowcount

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar


class InMemoryAuthDB:
    """In-memory database session double modeling users, sessions, and uploads."""

    def __init__(self) -> None:
        self.users: list[User] = []
        self.sessions: dict[str, UserSession] = {}
        self.uploads: list[SimpleNamespace] = []
        self._pending: list[object] = []
        self._next_user_id = 1
        self.injected_integrity_error: IntegrityError | None = None
        self.rolled_back = False

    def add(self, obj: object) -> None:
        self._pending.append(obj)

    def rollback(self) -> None:
        self._pending.clear()
        self.rolled_back = True

    def refresh(self, _obj: object) -> None:
        return None

    def commit(self) -> None:
        if self.injected_integrity_error is not None:
            exc = self.injected_integrity_error
            self.injected_integrity_error = None
            raise exc

        for obj in list(self._pending):
            if isinstance(obj, User):
                if obj not in self.users:
                    for existing in self.users:
                        if existing.username == obj.username:
                            raise IntegrityError(
                                "INSERT INTO users ...",
                                {},
                                _FakePgOrig(
                                    "duplicate key value violates unique constraint",
                                    constraint_name="users_username_key",
                                ),
                            )
                        if existing.email.lower() == obj.email.lower():
                            raise IntegrityError(
                                "INSERT INTO users ...",
                                {},
                                _FakePgOrig(
                                    "duplicate key value violates unique constraint",
                                    constraint_name="uq_users_email_lower",
                                ),
                            )
                    if obj.id is None:
                        obj.id = self._next_user_id
                        self._next_user_id += 1
                    self.users.append(obj)
            elif isinstance(obj, UserSession):
                self.sessions[obj.token_hash] = obj
        self._pending.clear()

    def execute(self, stmt: Any) -> _FakeResult:
        compiled = stmt.compile()
        sql = str(compiled)
        params = dict(compiled.params)

        # 1. COUNT(*) FROM uploads WHERE user_id = :u AND status = 'ACTIVE'
        if "FROM uploads" in sql and "count(" in sql.lower():
            user_id = params.get("user_id_1")
            status_val = params.get("status_1")
            count = sum(
                1
                for up in self.uploads
                if up.user_id == user_id and up.status == status_val
            )
            return _FakeResult(scalar=count)

        # 2. JOIN sessions + users lookup by token_hash
        if "FROM sessions JOIN users" in sql:
            token_hash = str(params.get("token_hash_1") or "")
            sess = self.sessions.get(token_hash)
            if sess is None:
                return _FakeResult(rows=[])
            user = next((u for u in self.users if u.id == sess.user_id), None)
            if user is None:
                return _FakeResult(rows=[])
            return _FakeResult(rows=[(sess, user)])

        # 3. UPDATE sessions SET revoked_at = :now WHERE token_hash = :h AND revoked_at IS NULL
        if sql.startswith("UPDATE sessions"):
            token_hash = str(params.get("token_hash_1") or "")
            revoked_at = params.get("revoked_at")
            sess = self.sessions.get(token_hash)
            if sess is not None and sess.revoked_at is None:
                sess.revoked_at = revoked_at
                return _FakeResult(rowcount=1)
            return _FakeResult(rowcount=0)

        # 4. SELECT FROM sessions WHERE token_hash = :h
        if "FROM sessions" in sql:
            token_hash = str(params.get("token_hash_1") or "")
            sess = self.sessions.get(token_hash)
            return _FakeResult(scalar=sess)

        # 5. SELECT FROM users (by username or lower(email))
        if "FROM users" in sql:
            if "lower(users.email)" in sql.lower():
                email_lower = next(iter(params.values()))
                found = next(
                    (u for u in self.users if u.email.lower() == str(email_lower).lower()),
                    None,
                )
                return _FakeResult(scalar=found.id if found is not None else None)
            if "users.username" in sql:
                username = next(iter(params.values()))
                found = next((u for u in self.users if u.username == username), None)
                if "users.password_hash" not in sql:
                    return _FakeResult(scalar=found.id if found is not None else None)
                return _FakeResult(scalar=found)

        raise AssertionError(f"Unexpected SQL in InMemoryAuthDB: {sql!r} params={params!r}")


def _build_test_app(
    db: InMemoryAuthDB,
    *,
    cookie_secure: bool = False,
    session_ttl_days: int = 7,
    csrf_allowed_origins: tuple[str, ...] = (),
    enable_csrf: bool = False,
) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)

    core_settings = Settings(
        _env_file=None,
        app_env="test",
        cookie_secure=cookie_secure,
    )
    auth_settings = AuthSettings(
        _env_file=None,
        session_ttl_days=session_ttl_days,
        csrf_allowed_origins=csrf_allowed_origins,
    )

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: core_settings
    app.dependency_overrides[get_auth_settings] = lambda: auth_settings

    app.include_router(auth_router)
    app.include_router(users_router)

    @app.get("/api/test-admin")
    def admin_only(admin: User = Depends(require_admin)) -> dict[str, Any]:  # noqa: B008
        return {"admin_id": admin.id, "username": admin.username}

    @app.get("/api/test-user")
    def user_only(user: User = Depends(current_user)) -> dict[str, Any]:  # noqa: B008
        return {"user_id": user.id}

    @app.put("/api/test-put")
    def put_probe() -> dict[str, bool]:
        return {"ok": True}

    @app.delete("/api/test-delete")
    def delete_probe() -> dict[str, bool]:
        return {"ok": True}

    if enable_csrf:
        app.add_middleware(CSRFMiddleware, auth_settings=auth_settings)

    return app


def _seed_user(
    db: InMemoryAuthDB,
    *,
    username: str = "Alice",
    email: str = "alice@example.com",
    password: str = "Aa1@test",
    user_type: str = UserRole.REGULAR.value,
    preferred_language: str = "he",
) -> User:
    user = User(
        username=username,
        email=email,
        first_name="Alice",
        last_name="Rider",
        password_hash=hash_password(password),
        user_type=user_type,
        preferred_language=preferred_language,
    )
    db.add(user)
    db.commit()
    return user


# ---------------------------------------------------------------------------
# 1. AuthSettings & Origin Normalization
# ---------------------------------------------------------------------------


def test_auth_settings_defaults_and_origin_parsing() -> None:
    defaults = AuthSettings(_env_file=None)
    assert defaults.session_ttl_days == 7
    assert defaults.session_ttl == timedelta(days=7)
    assert defaults.session_cookie_name == "ontrack_session"
    assert defaults.csrf_allowed_origins == ()

    csv_settings = AuthSettings(
        _env_file=None,
        csrf_allowed_origins=(
            "HTTPS://App.Example.com:443, http://localhost:4200, https://app.example.com"
        ),
    )
    assert csv_settings.csrf_allowed_origins == (
        "https://app.example.com",
        "http://localhost:4200",
    )

    json_settings = AuthSettings(
        _env_file=None,
        csrf_allowed_origins='["https://one.example.com", "http://two.example.com:80"]',
    )
    assert json_settings.csrf_allowed_origins == (
        "https://one.example.com",
        "http://two.example.com",
    )


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"session_ttl_days": True},
        {"session_ttl_days": 0},
        {"session_ttl_days": 366},
        {"session_cookie_name": "bad;cookie"},
        {"session_cookie_name": "has space"},
        {"csrf_allowed_origins": "null"},
        {"csrf_allowed_origins": "*"},
        {"csrf_allowed_origins": "https://app.example.com/path"},
        {"csrf_allowed_origins": "https://user@app.example.com"},
        {"csrf_allowed_origins": "javascript:alert(1)"},
    ],
)
def test_auth_settings_rejects_invalid_values(bad_kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AuthSettings(_env_file=None, **bad_kwargs)


def test_normalize_origin_and_same_origin_helpers() -> None:
    assert normalize_origin("https://example.com:443") == "https://example.com"
    assert normalize_origin("http://example.com:80") == "http://example.com"
    assert normalize_origin("http://[::1]:4200") == "http://[::1]:4200"
    assert normalize_origin("http://[::1]") == "http://[::1]"
    assert normalize_origin("http://[::1]:80") == "http://[::1]"
    assert normalize_origin("https://[::1]:443") == "https://[::1]"
    assert normalize_origin("http://[::1].evil.com") is None
    assert normalize_origin("http://[::1]evil") is None
    assert normalize_origin("http://[::1]]") is None
    assert normalize_origin("http://[invalid") is None
    assert normalize_origin("https://bad]") is None
    assert normalize_origin("http://[1:2:3]") is None
    assert normalize_origin("null") is None
    assert normalize_origin("NULL") is None
    assert normalize_origin("*") is None
    assert normalize_origin("https://example.com/") is None
    assert normalize_origin("https://example.com?a=1") is None
    assert normalize_origin("https://example.com#frag") is None
    assert normalize_origin("https://example.com:") is None
    assert normalize_origin("https://example.com:0") is None
    assert normalize_origin("https://example.com:70000") is None
    assert normalize_origin("https://example.com\r\nX-Test: 1") is None
    assert build_same_origin("https", "example.com:443") == "https://example.com"
    assert build_same_origin("https", "evil.com/path") is None
    assert build_same_origin("https", "user@evil.com") is None


# ---------------------------------------------------------------------------
# 2. Argon2id Password Hashing
# ---------------------------------------------------------------------------


def test_argon2id_hashing_salting_verify_and_rehash() -> None:
    h1 = hash_password("Aa1@secret")
    h2 = hash_password("Aa1@secret")

    assert h1.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert h1 != h2
    assert "Aa1@secret" not in h1

    assert verify_password(h1, "Aa1@secret") is True
    assert verify_password(h1, "Aa1@wrong!") is False
    assert verify_password("not-a-valid-hash", "Aa1@secret") is False
    assert verify_password("", "Aa1@secret") is False
    assert needs_rehash(h1) is False
    assert needs_rehash(DUMMY_PASSWORD_HASH) is False
    assert needs_rehash("corrupt") is True

    weak_hasher = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1, type=Type.ID)
    weak_hash = weak_hasher.hash("Aa1@secret")
    assert verify_password(weak_hash, "Aa1@secret") is True
    assert needs_rehash(weak_hash) is True


def test_verify_password_constant_time_runs_dummy_on_malformed_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _spy_dummy(password: str) -> None:
        nonlocal called
        called = True
        assert password == "Aa1@test"

    monkeypatch.setattr("app.auth.passwords.verify_dummy_password", _spy_dummy)
    assert verify_password_constant_time("malformed-hash", "Aa1@test") is False
    assert called is True


# ---------------------------------------------------------------------------
# 3. Contribution Level (AC-100..AC-103)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("active_count", "expected_level", "expected_key", "expected_next", "expected_to_next"),
    [
        (0, "Explorer", ContributionLevelKey.EXPLORER, "Adventurer", 6),
        (5, "Explorer", ContributionLevelKey.EXPLORER, "Adventurer", 1),
        (6, "Adventurer", ContributionLevelKey.ADVENTURER, "Trailblazer", 4),
        (9, "Adventurer", ContributionLevelKey.ADVENTURER, "Trailblazer", 1),
        (10, "Trailblazer", ContributionLevelKey.TRAILBLAZER, "Trail Master", 10),
        (19, "Trailblazer", ContributionLevelKey.TRAILBLAZER, "Trail Master", 1),
        (20, "Trail Master", ContributionLevelKey.TRAIL_MASTER, None, None),
        (35, "Trail Master", ContributionLevelKey.TRAIL_MASTER, None, None),
    ],
)
def test_derive_contribution_level_boundaries(
    active_count: int,
    expected_level: str,
    expected_key: ContributionLevelKey,
    expected_next: str | None,
    expected_to_next: int | None,
) -> None:
    info = derive_contribution_level(active_count)
    assert isinstance(info, ContributionLevelSchema)
    assert info.level == expected_level
    assert info.badge_key == expected_key
    assert info.active_count == active_count
    assert info.next_level == expected_next
    assert info.tracks_to_next == expected_to_next


def test_derive_contribution_level_rejects_negative_and_bool() -> None:
    with pytest.raises(ValueError):
        derive_contribution_level(-1)
    with pytest.raises(ValueError):
        derive_contribution_level(True)


def test_contribution_db_helper_counts_strictly_active_uploads() -> None:
    db = InMemoryAuthDB()
    user = _seed_user(db)
    for status_val in (
        UploadStatus.ACTIVE.value,
        UploadStatus.ACTIVE.value,
        UploadStatus.ACTIVE.value,
        UploadStatus.ACTIVE.value,
        UploadStatus.ACTIVE.value,
        UploadStatus.DRAFT.value,
        UploadStatus.PENDING.value,
        UploadStatus.PROCESSING.value,
        UploadStatus.RETRY.value,
        UploadStatus.TECHNICAL_FAILED.value,
        UploadStatus.REJECTED.value,
    ):
        db.uploads.append(SimpleNamespace(user_id=user.id, status=status_val))
    # Another user's ACTIVE uploads must not count
    db.uploads.append(SimpleNamespace(user_id=user.id + 99, status=UploadStatus.ACTIVE.value))

    assert count_active_uploads(db, user.id) == 5  # type: ignore[arg-type]
    level = get_user_contribution_level(db, user.id)  # type: ignore[arg-type]
    assert level.level == "Explorer"
    assert level.active_count == 5
    assert level.tracks_to_next == 1


# ---------------------------------------------------------------------------
# 4. Registration (AC-2..AC-5, AC-111)
# ---------------------------------------------------------------------------


def test_register_success_forces_regular_hashes_argon2id_and_defaults_he() -> None:
    db = InMemoryAuthDB()
    app = _build_test_app(db)

    with TestClient(app) as client:
        resp = client.post(
            "/api/auth/register",
            json={
                "first_name": "Eyal",
                "last_name": "Cohen",
                "email": "eyal@example.com",
                "username": "EyalRider",
                "password": "Aa1@password",
            },
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body == {
        "status": "succeed",
        "user_id": 1,
        "username": "EyalRider",
        "user_type": "regular",
        "preferred_language": "he",
    }
    assert "Aa1@password" not in resp.text
    assert "$argon2id$" not in resp.text
    assert len(db.users) == 1
    assert db.users[0].user_type == UserRole.REGULAR.value
    assert db.users[0].password_hash.startswith("$argon2id$")
    assert verify_password(db.users[0].password_hash, "Aa1@password") is True


def test_register_accepts_english_preferred_language() -> None:
    db = InMemoryAuthDB()
    app = _build_test_app(db)

    with TestClient(app) as client:
        resp = client.post(
            "/api/auth/register",
            json={
                "first_name": "Dana",
                "last_name": "Levi",
                "email": "dana@example.com",
                "username": "DanaTrail",
                "password": "Aa1@password",
                "preferred_language": "en",
            },
        )

    assert resp.status_code == 201
    assert resp.json()["preferred_language"] == "en"
    assert db.users[0].preferred_language == "en"


@pytest.mark.parametrize(
    "overrides",
    [
        {"first_name": "A" * 17},
        {"username": "user123"},
        {"password": "Aa1"},
        {"password": "Aa1@" + "x" * 13},
        {"password": "aa1@test"},
        {"password": "Aa@@test"},
        {"password": "Aa1#test"},
        {"user_type": "system"},
    ],
)
def test_register_rejects_invalid_fr001_inputs(overrides: dict[str, Any]) -> None:
    db = InMemoryAuthDB()
    app = _build_test_app(db)
    payload: dict[str, Any] = {
        "first_name": "Alice",
        "last_name": "Rider",
        "email": "alice@example.com",
        "username": "Alice",
        "password": "Aa1@password",
    }
    payload.update(overrides)

    with TestClient(app) as client:
        resp = client.post("/api/auth/register", json=payload)

    assert resp.status_code == 422
    assert resp.json()["code"] == ErrorCode.VALIDATION_ERROR.value


def test_register_distinguishes_duplicate_username_and_case_insensitive_email() -> None:
    db = InMemoryAuthDB()
    _seed_user(db, username="Alice", email="alice@example.com")
    app = _build_test_app(db)

    with TestClient(app) as client:
        dup_user = client.post(
            "/api/auth/register",
            json={
                "first_name": "Alice",
                "last_name": "Two",
                "email": "different@example.com",
                "username": "Alice",
                "password": "Aa1@password",
            },
        )
        dup_email = client.post(
            "/api/auth/register",
            json={
                "first_name": "Bob",
                "last_name": "Two",
                "email": "ALICE@example.com",
                "username": "BobRider",
                "password": "Aa1@password",
            },
        )

    assert dup_user.status_code == 409
    assert dup_user.json()["code"] == ErrorCode.USERNAME_TAKEN.value
    assert dup_email.status_code == 409
    assert dup_email.json()["code"] == ErrorCode.EMAIL_TAKEN.value


def test_register_fallback_and_non_unique_integrity_error() -> None:
    db = InMemoryAuthDB()
    _seed_user(db, username="Alice", email="alice@example.com")

    # Constraint name omitted by driver -> falls back to post-rollback DB check.
    db.injected_integrity_error = IntegrityError(
        "INSERT", {}, _FakePgOrig("unique failure", sqlstate="23505", constraint_name=None)
    )
    with pytest.raises(AppError) as exc_info:
        register_user(
            db,  # type: ignore[arg-type]
            RegisterRequest(
                first_name="Bob",
                last_name="Two",
                email="ALICE@example.com",
                username="BobRider",
                password="Aa1@password",
            ),
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == ErrorCode.EMAIL_TAKEN.value
    assert db.rolled_back is True

    # Non-23505 IntegrityError (e.g. CHECK constraint 23514) must propagate rather than mask as 409.
    db.injected_integrity_error = IntegrityError(
        "INSERT", {}, _FakePgOrig("check violation", sqlstate="23514", constraint_name="ck_other")
    )
    with pytest.raises(IntegrityError):
        register_user(
            db,  # type: ignore[arg-type]
            RegisterRequest(
                first_name="Carl",
                last_name="Two",
                email="carl@example.com",
                username="CarlRider",
                password="Aa1@password",
            ),
        )


# ---------------------------------------------------------------------------
# 5. Login, Anti-Enumeration, Cookie Flags, & Inactive Blocking (AC-5, AC-8)
# ---------------------------------------------------------------------------


def test_login_sets_secure_httponly_cookie_hashes_token_and_exposes_no_secrets() -> None:
    db = InMemoryAuthDB()
    user = _seed_user(db, username="Alice", password="Aa1@password", preferred_language="en")
    for _ in range(6):
        db.uploads.append(SimpleNamespace(user_id=user.id, status=UploadStatus.ACTIVE.value))
    app = _build_test_app(db, cookie_secure=True, session_ttl_days=10)

    with TestClient(app) as client:
        resp = client.post(
            "/api/auth/login",
            json={"username": "Alice", "password": "Aa1@password"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["user"] == {
        "id": user.id,
        "username": "Alice",
        "first_name": "Alice",
        "last_name": "Rider",
        "email": "alice@example.com",
        "user_type": "regular",
        "preferred_language": "en",
    }
    assert body["preferred_language"] == "en"
    assert body["contribution_level"] == {
        "level": "Adventurer",
        "badge_key": "adventurer",
        "active_count": 6,
        "next_level": "Trailblazer",
        "tracks_to_next": 4,
    }
    uuid.UUID(body["session_id"])

    set_cookie = resp.headers["set-cookie"]
    assert "ontrack_session=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie or "SameSite=Lax" in set_cookie
    assert "Path=/" in set_cookie
    assert "Secure" in set_cookie
    assert "Max-Age=864000" in set_cookie

    raw_cookie = resp.cookies["ontrack_session"]
    expected_hash = hashlib.sha256(raw_cookie.encode("utf-8")).hexdigest()
    assert expected_hash in db.sessions
    assert raw_cookie not in db.sessions
    assert raw_cookie not in resp.text
    assert expected_hash not in resp.text
    assert user.password_hash not in resp.text
    assert "password_hash" not in resp.text
    assert "token_hash" not in resp.text


def test_login_anti_enumeration_identical_error_and_constant_time_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = InMemoryAuthDB()
    _seed_user(db, username="ActiveUser", email="active@example.com", password="Aa1@password")
    _seed_user(
        db,
        username="InactiveUser",
        email="inactive@example.com",
        password="Aa1@password",
        user_type=UserRole.INACTIVE.value,
    )
    app = _build_test_app(db)

    work_calls: list[str] = []
    real_dummy = __import__(
        "app.auth.service", fromlist=["verify_dummy_password"]
    ).verify_dummy_password
    real_ct = __import__(
        "app.auth.service", fromlist=["verify_password_constant_time"]
    ).verify_password_constant_time

    def _spy_dummy(pw: str) -> None:
        work_calls.append("dummy")
        real_dummy(pw)

    def _spy_ct(h: str | None, pw: str) -> bool:
        work_calls.append("verify")
        return bool(real_ct(h, pw))

    monkeypatch.setattr("app.auth.service.verify_dummy_password", _spy_dummy)
    monkeypatch.setattr("app.auth.service.verify_password_constant_time", _spy_ct)

    with TestClient(app) as client:
        r_unknown = client.post(
            "/api/auth/login", json={"username": "NoSuchUser", "password": "Aa1@password"}
        )
        r_wrong_pw = client.post(
            "/api/auth/login", json={"username": "ActiveUser", "password": "Wrong1@password"}
        )
        r_inactive = client.post(
            "/api/auth/login", json={"username": "InactiveUser", "password": "Aa1@password"}
        )

    assert r_unknown.status_code == 401
    assert r_wrong_pw.status_code == 401
    assert r_inactive.status_code == 401
    assert r_unknown.json() == r_wrong_pw.json() == r_inactive.json()
    assert r_unknown.json()["code"] == ErrorCode.INVALID_CREDENTIALS.value
    assert "set-cookie" not in r_unknown.headers
    assert "set-cookie" not in r_wrong_pw.headers
    assert "set-cookie" not in r_inactive.headers
    assert work_calls == ["dummy", "verify", "verify"]


def test_login_transparently_rehashes_outdated_argon2_params() -> None:
    db = InMemoryAuthDB()
    weak_hasher = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1, type=Type.ID)
    weak_hash = weak_hasher.hash("Aa1@password")
    user = User(
        username="LegacyArgon",
        email="legacy@example.com",
        first_name="Leg",
        last_name="Acy",
        password_hash=weak_hash,
        user_type=UserRole.REGULAR.value,
        preferred_language="he",
    )
    db.add(user)
    db.commit()

    auth_settings = AuthSettings(_env_file=None)
    authenticate_user(
        db,  # type: ignore[arg-type]
        LoginRequest(username="LegacyArgon", password="Aa1@password"),
        auth_settings,
    )
    assert user.password_hash != weak_hash
    assert needs_rehash(user.password_hash) is False


# ---------------------------------------------------------------------------
# 6. Logout & Multi-Tab Supersession (AC-10, AC-11)
# ---------------------------------------------------------------------------


def test_logout_revokes_matching_session_and_handles_already_revoked() -> None:
    db = InMemoryAuthDB()
    _seed_user(db, username="Alice", password="Aa1@password")
    app = _build_test_app(db)

    with TestClient(app) as client:
        login_resp = client.post(
            "/api/auth/login", json={"username": "Alice", "password": "Aa1@password"}
        )
        session_id = login_resp.json()["session_id"]
        raw_token = login_resp.cookies["ontrack_session"]

        # First logout with matching expected_session_id revokes & clears cookie
        logout_1 = client.post(
            "/api/auth/logout", json={"expected_session_id": session_id}
        )
        assert logout_1.status_code == 200
        assert logout_1.json() == {"revoked": True, "reason": "revoked"}
        assert "ontrack_session=" in logout_1.headers["set-cookie"]

        # Replaying revoked cookie against /api/auth/me returns 401 SESSION_REVOKED
        client.cookies.set("ontrack_session", raw_token)
        me_resp = client.get("/api/auth/me")
        assert me_resp.status_code == 401
        assert me_resp.json()["code"] == ErrorCode.SESSION_REVOKED.value

        # Retrying logout on already-revoked session (matching or omitted body)
        logout_2 = client.post(
            "/api/auth/logout",
            json={"expected_session_id": session_id},
        )
        assert logout_2.status_code == 200
        assert logout_2.json() == {"revoked": False, "reason": "already_revoked"}
        assert "ontrack_session=" in logout_2.headers["set-cookie"]


def test_logout_without_body_revokes_active_session() -> None:
    db = InMemoryAuthDB()
    _seed_user(db, username="Alice", password="Aa1@password")
    app = _build_test_app(db)

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "Alice", "password": "Aa1@password"})
        resp = client.post("/api/auth/logout")

    assert resp.status_code == 200
    assert resp.json() == {"revoked": True, "reason": "revoked"}
    assert "ontrack_session=" in resp.headers["set-cookie"]


def test_logout_superseded_multi_tab_preserves_fresh_session_and_cookie() -> None:
    db = InMemoryAuthDB()
    _seed_user(db, username="Alice", password="Aa1@password")
    app = _build_test_app(db)

    with TestClient(app) as client:
        # Tab A logs in -> S1
        login_a = client.post(
            "/api/auth/login", json={"username": "Alice", "password": "Aa1@password"}
        )
        stale_session_id = login_a.json()["session_id"]

        # Tab B logs in freshly -> S2 (overwrites browser cookie)
        login_b = client.post(
            "/api/auth/login", json={"username": "Alice", "password": "Aa1@password"}
        )
        fresh_session_id = login_b.json()["session_id"]
        assert fresh_session_id != stale_session_id

        # Tab A's stale logout retry sends old expected_session_id=S1 with cookie S2
        stale_logout = client.post(
            "/api/auth/logout",
            json={"expected_session_id": stale_session_id},
        )
        assert stale_logout.status_code == 200
        assert stale_logout.json() == {"revoked": False, "reason": "superseded"}
        assert "set-cookie" not in stale_logout.headers

        # Tab B's fresh session S2 remains active!
        me_resp = client.get("/api/auth/me")
        assert me_resp.status_code == 200
        assert me_resp.json()["session_id"] == fresh_session_id


def test_logout_missing_unknown_and_expired_sessions_return_401() -> None:
    db = InMemoryAuthDB()
    user = _seed_user(db)
    app = _build_test_app(db)

    with TestClient(app) as client:
        r_missing = client.post("/api/auth/logout")
        client.cookies.set("ontrack_session", "unknown-opaque-token")
        r_unknown = client.post("/api/auth/logout")

    assert r_missing.status_code == 401
    assert r_missing.json()["code"] == ErrorCode.UNAUTHORIZED.value
    assert r_unknown.status_code == 401
    assert r_unknown.json()["code"] == ErrorCode.UNAUTHORIZED.value

    raw_expired = generate_session_token()
    now = datetime.now(UTC)
    db.add(
        UserSession(
            token_hash=hash_session_token(raw_expired),
            session_id=uuid.uuid4(),
            user_id=user.id,
            created_at=now - timedelta(days=2),
            expires_at=now - timedelta(seconds=1),
        )
    )
    db.commit()

    with pytest.raises(AppError) as exc_info:
        logout_session(db, raw_expired, now=now)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == ErrorCode.SESSION_EXPIRED.value


# ---------------------------------------------------------------------------
# 7. Live Session Verification, /api/auth/me, RBAC, & Preferences
# ---------------------------------------------------------------------------


def test_auth_me_rbac_live_role_and_inactive_enforcement() -> None:
    db = InMemoryAuthDB()
    user = _seed_user(db, username="Alice", password="Aa1@password")
    # Give Alice 25 ACTIVE uploads (Trail Master) — must STILL get 403 on admin endpoints (AC-103)!
    for _ in range(25):
        db.uploads.append(SimpleNamespace(user_id=user.id, status=UploadStatus.ACTIVE.value))
    app = _build_test_app(db)

    with TestClient(app) as client:
        # Unauthenticated -> 401 UNAUTHORIZED
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/test-admin").status_code == 401

        login_resp = client.post(
            "/api/auth/login", json={"username": "Alice", "password": "Aa1@password"}
        )
        sid = login_resp.json()["session_id"]

        me_resp = client.get("/api/auth/me")
        assert me_resp.status_code == 200
        me_body = me_resp.json()
        assert me_body["session_id"] == sid
        assert me_body["contribution_level"] == {
            "level": "Trail Master",
            "badge_key": "trail_master",
            "active_count": 25,
            "next_level": None,
            "tracks_to_next": None,
        }
        assert "password_hash" not in me_resp.text
        assert "token_hash" not in me_resp.text

        # Regular Trail Master is denied admin route with 403 FORBIDDEN (AC-13, AC-103)
        admin_denied = client.get("/api/test-admin")
        assert admin_denied.status_code == 403
        assert admin_denied.json()["code"] == ErrorCode.FORBIDDEN.value

        # Promote to system in DB -> immediate effect on next request without re-login
        user.user_type = UserRole.SYSTEM.value
        admin_ok = client.get("/api/test-admin")
        assert admin_ok.status_code == 200
        assert admin_ok.json() == {"admin_id": user.id, "username": "Alice"}

        # Deactivate user in DB -> existing active session denied 403 ACCOUNT_INACTIVE (AC-8)
        user.user_type = UserRole.INACTIVE.value
        inactive_me = client.get("/api/auth/me")
        assert inactive_me.status_code == 403
        assert inactive_me.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value
        assert client.get("/api/test-admin").status_code == 403


def test_session_expiration_returns_401_session_expired() -> None:
    db = InMemoryAuthDB()
    user = _seed_user(db)
    raw = generate_session_token()
    base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    db.add(
        UserSession(
            token_hash=hash_session_token(raw),
            session_id=uuid.uuid4(),
            user_id=user.id,
            created_at=base,
            expires_at=base + timedelta(hours=1),
        )
    )
    db.commit()

    valid = resolve_authenticated_session(
        db, raw, now=base + timedelta(minutes=59)  # type: ignore[arg-type]
    )
    assert isinstance(valid, AuthenticatedSession)
    assert valid.user.id == user.id

    with pytest.raises(AppError) as exc_info:
        resolve_authenticated_session(
            db, raw, now=base + timedelta(hours=1)  # type: ignore[arg-type]
        )
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == ErrorCode.SESSION_EXPIRED.value


def test_patch_me_preferences_persists_language_and_validates_input() -> None:
    db = InMemoryAuthDB()
    user = _seed_user(db, username="Alice", password="Aa1@password", preferred_language="he")
    app = _build_test_app(db)

    with TestClient(app) as client:
        unauth = client.patch("/api/me/preferences", json={"preferred_language": "en"})
        assert unauth.status_code == 401

        client.post("/api/auth/login", json={"username": "Alice", "password": "Aa1@password"})
        patch_en = client.patch("/api/me/preferences", json={"preferred_language": "en"})
        assert patch_en.status_code == 200
        assert patch_en.json() == {"preferred_language": "en"}
        assert user.preferred_language == "en"

        # Reflected immediately on GET /api/auth/me
        assert client.get("/api/auth/me").json()["preferred_language"] == "en"

        # Invalid language & extra fields rejected with 422
        bad_lang = client.patch("/api/me/preferences", json={"preferred_language": "fr"})
        assert bad_lang.status_code == 422
        assert bad_lang.json()["code"] == ErrorCode.VALIDATION_ERROR.value

        extra_field = client.patch(
            "/api/me/preferences", json={"preferred_language": "he", "user_type": "system"}
        )
        assert extra_field.status_code == 422


# ---------------------------------------------------------------------------
# 8. CSRF Middleware (Standalone ASGI)
# ---------------------------------------------------------------------------


def test_csrf_allows_safe_methods_and_valid_unsafe_same_origin_and_allowed_origin() -> None:
    db = InMemoryAuthDB()
    _seed_user(db, username="Alice", password="Aa1@password")
    app = _build_test_app(
        db,
        enable_csrf=True,
        csrf_allowed_origins=("http://localhost:4200",),
    )

    with TestClient(app, base_url="http://testserver") as client:
        # Safe method GET requires neither Origin nor X-Requested-With
        assert client.get("/api/auth/me").status_code == 401  # passed CSRF, hit auth

        # Same-origin POST with X-Requested-With succeeds
        ok_same = client.post(
            "/api/auth/login",
            json={"username": "Alice", "password": "Aa1@password"},
            headers={"Origin": "http://testserver", "X-Requested-With": "XMLHttpRequest"},
        )
        assert ok_same.status_code == 200

        # Configured allowed origin works across PATCH, PUT, DELETE
        for method, path, body in (
            ("PATCH", "/api/me/preferences", {"preferred_language": "en"}),
            ("PUT", "/api/test-put", None),
            ("DELETE", "/api/test-delete", None),
        ):
            resp = client.request(
                method,
                path,
                json=body,
                headers={"Origin": "http://localhost:4200", "X-Requested-With": "OnTrack"},
            )
            assert resp.status_code == 200

        # Reverse proxy X-Forwarded-Proto: https matches https://app.example.com
        ok_proxy = client.put(
            "/api/test-put",
            headers={
                "Host": "app.example.com",
                "X-Forwarded-Proto": "https",
                "Origin": "https://app.example.com",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        assert ok_proxy.status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        # Missing X-Requested-With
        {"Origin": "http://testserver"},
        # Blank X-Requested-With
        {"Origin": "http://testserver", "X-Requested-With": "   "},
        # Missing Origin
        {"X-Requested-With": "XMLHttpRequest"},
        # Origin: null
        {"Origin": "null", "X-Requested-With": "XMLHttpRequest"},
        # Prefix spoofed origin
        {
            "Host": "app.example.com",
            "X-Forwarded-Proto": "https",
            "Origin": "https://app.example.com.attacker.com",
            "X-Requested-With": "XMLHttpRequest",
        },
        # Userinfo spoofed origin
        {
            "Host": "app.example.com",
            "X-Forwarded-Proto": "https",
            "Origin": "https://app.example.com@attacker.com",
            "X-Requested-With": "XMLHttpRequest",
        },
        # Path / trailing slash in Origin
        {"Origin": "http://testserver/", "X-Requested-With": "XMLHttpRequest"},
        # Wrong port
        {"Origin": "http://testserver:8443", "X-Requested-With": "XMLHttpRequest"},
        # Scheme mismatch behind HTTPS proxy (HTTP origin rejected)
        {
            "Host": "app.example.com",
            "X-Forwarded-Proto": "https",
            "Origin": "http://app.example.com",
            "X-Requested-With": "XMLHttpRequest",
        },
        # Malformed X-Forwarded-Proto
        {
            "Host": "app.example.com",
            "X-Forwarded-Proto": "https, http",
            "Origin": "https://app.example.com",
            "X-Requested-With": "XMLHttpRequest",
        },
        # Unlisted cross-origin
        {"Origin": "https://evil.example.com", "X-Requested-With": "XMLHttpRequest"},
        # Malformed bracketed IPv6 Origin (must return 403, never 500)
        {"Origin": "http://[invalid", "X-Requested-With": "XMLHttpRequest"},
        {"Origin": "https://bad]", "X-Requested-With": "XMLHttpRequest"},
        {"Origin": "http://[1:2:3]", "X-Requested-With": "XMLHttpRequest"},
        # Trailing netloc junk after IPv6 literal
        {"Origin": "http://[::1].evil.com", "X-Requested-With": "XMLHttpRequest"},
        {"Origin": "http://[::1]evil", "X-Requested-With": "XMLHttpRequest"},
        {"Origin": "http://[::1]]", "X-Requested-With": "XMLHttpRequest"},
        # Malformed bracketed IPv6 Host (must return 403, never 500)
        {
            "Host": "[bad",
            "Origin": "https://allowed.example.com",
            "X-Requested-With": "XMLHttpRequest",
        },
        {
            "Host": "[::1].evil.com",
            "Origin": "http://[::1]",
            "X-Requested-With": "XMLHttpRequest",
        },
    ],
)
def test_csrf_rejects_invalid_unsafe_requests(headers: dict[str, str]) -> None:
    db = InMemoryAuthDB()
    app = _build_test_app(
        db,
        enable_csrf=True,
        csrf_allowed_origins=("https://allowed.example.com",),
    )

    with TestClient(app, base_url="http://testserver") as client:
        for method, path in (
            ("POST", "/api/auth/login"),
            ("PUT", "/api/test-put"),
            ("PATCH", "/api/me/preferences"),
            ("DELETE", "/api/test-delete"),
        ):
            resp = client.request(method, path, headers=headers)
            assert resp.status_code == 403
            assert resp.json()["code"] == ErrorCode.CSRF_VALIDATION_FAILED.value


def test_csrf_asgi_rejects_duplicate_headers_and_https_downgrade() -> None:
    downstream_called = False

    async def _inner(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal downstream_called
        downstream_called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = CSRFMiddleware(_inner, allowed_origins=())

    async def _run(scope: Scope) -> tuple[int, dict[str, Any] | None]:
        messages: list[Message] = []

        async def _receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(message: Message) -> None:
            messages.append(message)

        await middleware(scope, _receive, _send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        body_bytes = b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.response.body"
        )
        parsed = json.loads(body_bytes.decode("utf-8")) if body_bytes.startswith(b"{") else None
        return int(start["status"]), parsed

    # 1. Duplicate Origin header -> 403
    status_dup_origin, body_dup_origin = asyncio.run(
        _run(
            {
                "type": "http",
                "scheme": "https",
                "method": "POST",
                "path": "/api/auth/login",
                "headers": [
                    (b"host", b"app.example.com"),
                    (b"origin", b"https://app.example.com"),
                    (b"origin", b"https://evil.example.com"),
                    (b"x-requested-with", b"XMLHttpRequest"),
                ],
            }
        )
    )
    assert status_dup_origin == 403
    assert body_dup_origin is not None
    assert body_dup_origin["code"] == ErrorCode.CSRF_VALIDATION_FAILED.value

    # 2. Duplicate Host header -> 403
    status_dup_host, _ = asyncio.run(
        _run(
            {
                "type": "http",
                "scheme": "https",
                "method": "POST",
                "path": "/api/auth/login",
                "headers": [
                    (b"host", b"app.example.com"),
                    (b"host", b"evil.example.com"),
                    (b"origin", b"https://app.example.com"),
                    (b"x-requested-with", b"XMLHttpRequest"),
                ],
            }
        )
    )
    assert status_dup_host == 403

    # 3. Direct HTTPS scope cannot be downgraded to HTTP by spoofed X-Forwarded-Proto: http
    status_downgrade, _ = asyncio.run(
        _run(
            {
                "type": "http",
                "scheme": "https",
                "method": "POST",
                "path": "/api/auth/login",
                "headers": [
                    (b"host", b"app.example.com"),
                    (b"x-forwarded-proto", b"http"),
                    (b"origin", b"http://app.example.com"),
                    (b"x-requested-with", b"XMLHttpRequest"),
                ],
            }
        )
    )
    assert status_downgrade == 403
    assert downstream_called is False


def test_csrf_constructor_rejects_invalid_origin_and_exports_work() -> None:
    async def _noop(scope: Scope, receive: Receive, send: Send) -> None:
        return None

    with pytest.raises(ValueError):
        CSRFMiddleware(_noop, allowed_origins=["null"])

    assert auth_router is not None
    assert users_router is not None
    assert current_session is not None
    assert Upload is not None
