"""Real-PostgreSQL Testcontainers integration tests for T-010 (Auth, Sessions, RBAC & CSRF).

Independently verifies every T-010 acceptance criterion against a live PostGIS/pgRouting
PostgreSQL database migrated via Alembic ``upgrade head`` with zero mocked DB, Argon2id,
session, or CSRF layers:

- AC-2 & AC-3: Strict registration validation, forced ``regular`` role, language defaults.
- AC-4: Distinct ``USERNAME_TAKEN`` vs case-insensitive ``EMAIL_TAKEN`` + concurrent race safety.
- AC-5: Salted Argon2id password hashes persisted and zero secret/hash leakage across endpoints.
- AC-8: Anti-enumeration login (unknown, wrong password, inactive) + active session block on
  deactivation (``403 ACCOUNT_INACTIVE``).
- AC-9: Configurable session TTL and expired session rejection (``401 SESSION_EXPIRED``).
- AC-10: Server-side logout revocation persisted across DB reconnect / fresh app instance.
- AC-11: Multi-tab ``expected_session_id`` supersession safety, idempotent already-revoked
  handling, and strict cookie attributes (``HttpOnly; SameSite=Lax; Path=/`` + ``Secure``).
- AC-13 & AC-70: Live per-request RBAC (``require_admin``) and immediate role-downgrade effect.
- AC-100..AC-103: ``ACTIVE``-only ``contribution_level`` derivation, exact boundary transitions,
  ``Trail Master`` terminal state, and isolation from admin RBAC.
- AC-111: ``PATCH /api/me/preferences`` persistence across logout/fresh login + validation.
- CSRF Middleware: ``X-Requested-With`` and strict ``Origin`` enforcement across unsafe methods.
"""

from __future__ import annotations

from collections.abc import Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Annotated, Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth import (
    AuthSettings,
    CSRFMiddleware,
    auth_router,
    current_user,
    get_auth_settings,
    require_admin,
    users_router,
    verify_password,
)
from app.contracts.common import ErrorCode, UploadStatus, UserRole
from app.core.config import Settings
from app.core.models import Upload, User, UserSession
from app.main import create_app
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}
HTTPS_SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "https://testserver",
    "X-Requested-With": "XMLHttpRequest",
}


@pytest.fixture(autouse=True)
def _clear_auth_settings_cache() -> Generator[None, None, None]:
    """Ensure cached AuthSettings never leak across tests."""
    get_auth_settings.cache_clear()
    yield
    get_auth_settings.cache_clear()


@pytest.fixture(scope="module")
def auth_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Run Alembic ``upgrade head`` on the Testcontainers PostgreSQL database."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(auth_db_engine: Engine) -> sessionmaker[Session]:
    """Truncate auth/upload tables before each test for clean isolation."""
    with auth_db_engine.begin() as conn:
        conn.execute(
            text(
                """
                TRUNCATE TABLE
                    uploads,
                    sessions,
                    users
                RESTART IDENTITY CASCADE
                """
            )
        )
    return sessionmaker(
        bind=auth_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _build_test_app(
    database_url: str,
    *,
    cookie_secure: bool = False,
    auth_settings: AuthSettings | None = None,
    allowed_origins: Iterable[str] | None = None,
) -> FastAPI:
    """Create a real FastAPI app wired with T-010 routers, RBAC probes, and CSRFMiddleware."""
    settings = Settings(
        app_env="test",
        database_url=database_url,
        cookie_secure=cookie_secure,
    )
    resolved_auth_settings = auth_settings if auth_settings is not None else AuthSettings()
    app = create_app(settings=settings)
    app.dependency_overrides[get_auth_settings] = lambda: resolved_auth_settings
    app.include_router(auth_router)
    app.include_router(users_router)

    @app.get("/api/test/admin-only")
    def _admin_only_probe(
        admin: Annotated[User, Depends(require_admin)],
    ) -> dict[str, Any]:
        return {"admin_id": admin.id, "username": admin.username, "role": admin.user_type}

    @app.delete("/api/test/csrf-probe")
    def _delete_csrf_probe(
        user: Annotated[User, Depends(current_user)],
    ) -> dict[str, Any]:
        return {"deleted_by": user.username}

    app.add_middleware(
        CSRFMiddleware,
        allowed_origins=allowed_origins,
        auth_settings=resolved_auth_settings,
    )
    return app


def _register_payload(
    *,
    username: str = "AliceTrail",
    email: str = "alice@example.com",
    password: str = "Trail1@Pass",
    first_name: str = "Alice",
    last_name: str = "Rider",
    preferred_language: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "first_name": first_name,
        "last_name": last_name,
        "email": email,
        "username": username,
        "password": password,
    }
    if preferred_language is not None:
        payload["preferred_language"] = preferred_language
    return payload


def _insert_upload(
    db: Session,
    *,
    user_id: int,
    status: str,
    suffix: str,
) -> Upload:
    upload = Upload(
        id=uuid4(),
        user_id=user_id,
        filename=f"track_{suffix}.gpx",
        original_ref=f"uploads/track_{suffix}.gpx",
        file_sha256=f"sha_{suffix}_{uuid4().hex}",
        normalized_fingerprint=f"fp_{suffix}_{uuid4().hex}",
        status=status,
        overall_difficulty=2 if status != UploadStatus.DRAFT.value else None,
        rejection_code=(
            "QUALITY_RULE_FAILED" if status == UploadStatus.REJECTED.value else None
        ),
    )
    db.add(upload)
    return upload


# ---------------------------------------------------------------------------
# AC-2 & AC-3: Registration validation, forced role & language defaults
# ---------------------------------------------------------------------------


def test_ac2_ac3_registration_validation_and_success(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_test_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        invalid_cases: list[tuple[str, dict[str, Any]]] = [
            ("17-char first_name", _register_payload(first_name="A" * 17)),
            ("17-char last_name", _register_payload(last_name="B" * 17)),
            ("blank first_name", _register_payload(first_name="   ")),
            ("digits in username", _register_payload(username="user123")),
            ("too short username", _register_payload(username="abc")),
            ("3-char password", _register_payload(password="Aa1")),
            ("17-char password", _register_payload(password="Aa1@5678901234567")),
            ("password missing uppercase", _register_payload(password="trail1@pass")),
            ("password missing lowercase", _register_payload(password="TRAIL1@PASS")),
            ("password missing digit", _register_payload(password="Trail@Pass")),
            ("password missing special", _register_payload(password="Trail1Pass")),
            ("password with disallowed #", _register_payload(password="Trail1#Pass")),
            ("NUL char in username", _register_payload(username="Alice\x00Trail")),
            (
                "extra privilege-escalation field",
                {**_register_payload(), "user_type": "system"},
            ),
        ]

        for label, body in invalid_cases:
            resp = client.post("/api/auth/register", json=body, headers=SAME_ORIGIN_HEADERS)
            assert resp.status_code == 422, f"Expected 422 for {label}, got {resp.status_code}"
            err = resp.json()
            assert err["code"] == ErrorCode.VALIDATION_ERROR.value
            assert isinstance(err.get("details"), list) and len(err["details"]) >= 1

        # AC-3: Valid registration with default preferred_language ('he')
        resp_he = client.post(
            "/api/auth/register",
            json=_register_payload(username="AliceTrail", email="alice@example.com"),
            headers=SAME_ORIGIN_HEADERS,
        )
        assert resp_he.status_code == 201
        data_he = resp_he.json()
        assert data_he["status"] == "succeed"
        assert isinstance(data_he["user_id"], int)
        assert data_he["username"] == "AliceTrail"
        assert data_he["user_type"] == UserRole.REGULAR.value
        assert data_he["preferred_language"] == "he"

        # AC-3: Valid registration with explicit preferred_language ('en')
        resp_en = client.post(
            "/api/auth/register",
            json=_register_payload(
                username="BobRider",
                email="bob@example.com",
                preferred_language="en",
            ),
            headers=SAME_ORIGIN_HEADERS,
        )
        assert resp_en.status_code == 201
        data_en = resp_en.json()
        assert data_en["status"] == "succeed"
        assert data_en["user_type"] == UserRole.REGULAR.value
        assert data_en["preferred_language"] == "en"

        # Verify persisted DB rows directly
        with db_session_factory() as db:
            alice = db.execute(
                select(User).where(User.username == "AliceTrail")
            ).scalar_one()
            bob = db.execute(select(User).where(User.username == "BobRider")).scalar_one()
            assert alice.user_type == UserRole.REGULAR.value
            assert alice.preferred_language == "he"
            assert bob.user_type == UserRole.REGULAR.value
            assert bob.preferred_language == "en"

        # Verify newly registered user can immediately sign in
        login_resp = client.post(
            "/api/auth/login",
            json={"username": "AliceTrail", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_resp.status_code == 200
        assert login_resp.json()["user"]["username"] == "AliceTrail"
        assert login_resp.json()["preferred_language"] == "he"


# ---------------------------------------------------------------------------
# AC-4: Duplicate username vs case-insensitive duplicate email + concurrency
# ---------------------------------------------------------------------------


def test_ac4_duplicate_username_email_and_concurrent_race(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_test_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        first = client.post(
            "/api/auth/register",
            json=_register_payload(username="AliceDup", email="alice.dup@example.com"),
            headers=SAME_ORIGIN_HEADERS,
        )
        assert first.status_code == 201

        # Exact duplicate username -> 409 USERNAME_TAKEN
        dup_user = client.post(
            "/api/auth/register",
            json=_register_payload(username="AliceDup", email="different@example.com"),
            headers=SAME_ORIGIN_HEADERS,
        )
        assert dup_user.status_code == 409
        assert dup_user.json()["code"] == ErrorCode.USERNAME_TAKEN.value

        # Case-insensitive duplicate email -> 409 EMAIL_TAKEN
        dup_email = client.post(
            "/api/auth/register",
            json=_register_payload(username="AliceOther", email="ALICE.DUP@Example.COM"),
            headers=SAME_ORIGIN_HEADERS,
        )
        assert dup_email.status_code == 409
        assert dup_email.json()["code"] == ErrorCode.EMAIL_TAKEN.value

        # Concurrent duplicate username race -> exactly one 201 and one 409 USERNAME_TAKEN
        barrier_user = Barrier(2)

        def _register_race(payload: dict[str, Any], barrier: Barrier) -> tuple[int, dict[str, Any]]:
            barrier.wait(timeout=10)
            resp = client.post("/api/auth/register", json=payload, headers=SAME_ORIGIN_HEADERS)
            return resp.status_code, resp.json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                _register_race,
                _register_payload(username="RaceUser", email="race.u1@example.com"),
                barrier_user,
            )
            f2 = pool.submit(
                _register_race,
                _register_payload(username="RaceUser", email="race.u2@example.com"),
                barrier_user,
            )
            results_user = [f1.result(), f2.result()]

        statuses_user = sorted(status for status, _ in results_user)
        assert statuses_user == [201, 409]
        conflict_user_body = next(body for status, body in results_user if status == 409)
        assert conflict_user_body["code"] == ErrorCode.USERNAME_TAKEN.value

        # Concurrent case-insensitive duplicate email race -> one 201 and one 409 EMAIL_TAKEN
        barrier_email = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f3 = pool.submit(
                _register_race,
                _register_payload(username="RaceEmailOne", email="race.mail@example.com"),
                barrier_email,
            )
            f4 = pool.submit(
                _register_race,
                _register_payload(username="RaceEmailTwo", email="RACE.MAIL@EXAMPLE.COM"),
                barrier_email,
            )
            results_email = [f3.result(), f4.result()]

        statuses_email = sorted(status for status, _ in results_email)
        assert statuses_email == [201, 409]
        conflict_email_body = next(body for status, body in results_email if status == 409)
        assert conflict_email_body["code"] == ErrorCode.EMAIL_TAKEN.value

    with db_session_factory() as db:
        count = db.execute(select(User)).scalars().all()
        assert len(count) == 3  # AliceDup + 1 RaceUser winner + 1 RaceEmail winner


# ---------------------------------------------------------------------------
# AC-5: Real Argon2id hashing, unique salts, and zero secret/hash leakage
# ---------------------------------------------------------------------------


def test_ac5_argon2id_hashing_salting_and_zero_secret_leakage(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    plaintext_pw = "SamePw1@Test"
    app = _build_test_app(postgres_db_url)

    with TestClient(app, base_url="http://testserver") as client:
        reg1 = client.post(
            "/api/auth/register",
            json=_register_payload(
                username="SaltOne",
                email="salt1@example.com",
                password=plaintext_pw,
            ),
            headers=SAME_ORIGIN_HEADERS,
        )
        reg2 = client.post(
            "/api/auth/register",
            json=_register_payload(
                username="SaltTwo",
                email="salt2@example.com",
                password=plaintext_pw,
            ),
            headers=SAME_ORIGIN_HEADERS,
        )
        assert reg1.status_code == 201
        assert reg2.status_code == 201

        login = client.post(
            "/api/auth/login",
            json={"username": "SaltOne", "password": plaintext_pw},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login.status_code == 200
        raw_cookie = client.cookies.get("ontrack_session")
        assert raw_cookie is not None and len(raw_cookie) >= 32

        me = client.get("/api/auth/me")
        assert me.status_code == 200

        prefs = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert prefs.status_code == 200

        with db_session_factory() as db:
            u1 = db.execute(select(User).where(User.username == "SaltOne")).scalar_one()
            u2 = db.execute(select(User).where(User.username == "SaltTwo")).scalar_one()
            sess = db.execute(
                select(UserSession).where(UserSession.user_id == u1.id)
            ).scalar_one()

            # Real salted Argon2id hashes (non-plaintext, unique per user)
            assert u1.password_hash.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
            assert u2.password_hash.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
            assert u1.password_hash != u2.password_hash
            assert plaintext_pw not in u1.password_hash
            assert verify_password(u1.password_hash, plaintext_pw) is True
            assert verify_password(u1.password_hash, "Wrong1@Pass") is False

            # Opaque token stored strictly as SHA-256 hash, never plaintext
            assert sess.token_hash != raw_cookie
            assert len(sess.token_hash) == 64

            # Zero leakage of secrets or secret field names across all responses
            forbidden_substrings = (
                "password_hash",
                "token_hash",
                "password",
                u1.password_hash,
                sess.token_hash,
                raw_cookie,
                plaintext_pw,
            )
            for label, resp in (
                ("register", reg1),
                ("login", login),
                ("me", me),
                ("preferences", prefs),
            ):
                body_text = resp.text
                for secret in forbidden_substrings:
                    assert secret not in body_text, (
                        f"Leaked forbidden value {secret!r} in {label} response"
                    )


# ---------------------------------------------------------------------------
# AC-8: Anti-enumeration login & immediate block of deactivated active session
# ---------------------------------------------------------------------------


def test_ac8_anti_enumeration_login_and_inactive_session_rejection(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_test_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        # Register an active user and a second user who will be marked inactive
        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(
                    username="ActiveUser",
                    email="active@example.com",
                    password="Valid1@User",
                ),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(
                    username="InactiveUser",
                    email="inactive@example.com",
                    password="Valid1@User",
                ),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )

        with db_session_factory() as db, db.begin():
            inactive_row = db.execute(
                select(User).where(User.username == "InactiveUser")
            ).scalar_one()
            inactive_row.user_type = UserRole.INACTIVE.value

        # (a) Unknown user, (b) wrong password, (c) inactive user with CORRECT password
        resp_unknown = client.post(
            "/api/auth/login",
            json={"username": "NoSuchAccount", "password": "Valid1@User"},
            headers=SAME_ORIGIN_HEADERS,
        )
        resp_wrong_pw = client.post(
            "/api/auth/login",
            json={"username": "ActiveUser", "password": "Wrong1@User"},
            headers=SAME_ORIGIN_HEADERS,
        )
        resp_inactive = client.post(
            "/api/auth/login",
            json={"username": "InactiveUser", "password": "Valid1@User"},
            headers=SAME_ORIGIN_HEADERS,
        )

        for resp in (resp_unknown, resp_wrong_pw, resp_inactive):
            assert resp.status_code == 401
            assert "set-cookie" not in {k.lower() for k in resp.headers}

        assert resp_unknown.json() == resp_wrong_pw.json() == resp_inactive.json()
        assert resp_unknown.json()["code"] == ErrorCode.INVALID_CREDENTIALS.value

        # Now log in as ActiveUser, verify session works, then deactivate account live in DB
        login = client.post(
            "/api/auth/login",
            json={"username": "ActiveUser", "password": "Valid1@User"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login.status_code == 200
        assert client.get("/api/auth/me").status_code == 200

        with db_session_factory() as db, db.begin():
            active_row = db.execute(
                select(User).where(User.username == "ActiveUser")
            ).scalar_one()
            active_row.user_type = UserRole.INACTIVE.value

        me_after = client.get("/api/auth/me")
        assert me_after.status_code == 403
        assert me_after.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value

        prefs_after = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert prefs_after.status_code == 403
        assert prefs_after.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value


# ---------------------------------------------------------------------------
# AC-9: Configurable session TTL and expired session rejection
# ---------------------------------------------------------------------------


def test_ac9_configurable_ttl_and_expired_session_rejected(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    custom_auth_settings = AuthSettings(session_ttl_days=3)
    app = _build_test_app(postgres_db_url, auth_settings=custom_auth_settings)

    with TestClient(app, base_url="http://testserver") as client:
        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(username="ExpireUser", email="expire@example.com"),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        login = client.post(
            "/api/auth/login",
            json={"username": "ExpireUser", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login.status_code == 200
        session_id = UUID(login.json()["session_id"])

        # Confirm configured 3-day TTL was persisted in PostgreSQL
        with db_session_factory() as db:
            sess = db.execute(
                select(UserSession).where(UserSession.session_id == session_id)
            ).scalar_one()
            delta = sess.expires_at - sess.created_at
            assert delta == timedelta(days=3)

        assert client.get("/api/auth/me").status_code == 200

        # Force session expiration in DB (keeping expires_at > created_at constraint valid)
        past = datetime.now(UTC) - timedelta(seconds=5)
        with db_session_factory() as db, db.begin():
            sess = db.execute(
                select(UserSession).where(UserSession.session_id == session_id)
            ).scalar_one()
            sess.created_at = past - timedelta(hours=1)
            sess.expires_at = past

        me_expired = client.get("/api/auth/me")
        assert me_expired.status_code == 401
        assert me_expired.json()["code"] == ErrorCode.SESSION_EXPIRED.value

        prefs_expired = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert prefs_expired.status_code == 401
        assert prefs_expired.json()["code"] == ErrorCode.SESSION_EXPIRED.value

        logout_expired = client.post("/api/auth/logout", headers=SAME_ORIGIN_HEADERS)
        assert logout_expired.status_code == 401
        assert logout_expired.json()["code"] == ErrorCode.SESSION_EXPIRED.value


# ---------------------------------------------------------------------------
# AC-10: Server-side session revocation on logout surviving restart/reconnect
# ---------------------------------------------------------------------------


def test_ac10_server_side_logout_revocation_persists_across_app_restart(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app1 = _build_test_app(postgres_db_url)
    with TestClient(app1, base_url="http://testserver") as client1:
        assert (
            client1.post(
                "/api/auth/register",
                json=_register_payload(username="LogoutUser", email="logout@example.com"),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        login = client1.post(
            "/api/auth/login",
            json={"username": "LogoutUser", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login.status_code == 200
        session_id = UUID(login.json()["session_id"])
        captured_cookie = client1.cookies.get("ontrack_session")
        assert captured_cookie is not None

        assert client1.get("/api/auth/me").status_code == 200

        logout = client1.post("/api/auth/logout", headers=SAME_ORIGIN_HEADERS)
        assert logout.status_code == 200
        assert logout.json() == {"revoked": True, "reason": "revoked"}

        set_cookie_header = logout.headers.get("set-cookie", "")
        assert "ontrack_session=" in set_cookie_header
        assert "max-age=0" in set_cookie_header.lower()

        with db_session_factory() as db:
            sess = db.execute(
                select(UserSession).where(UserSession.session_id == session_id)
            ).scalar_one()
            assert sess.revoked_at is not None

        # Replay captured cookie immediately on App #1 -> 401 SESSION_REVOKED
        replay_headers = {"Cookie": f"ontrack_session={captured_cookie}"}
        replay_me_1 = client1.get("/api/auth/me", headers=replay_headers)
        assert replay_me_1.status_code == 401
        assert replay_me_1.json()["code"] == ErrorCode.SESSION_REVOKED.value

        replay_prefs_1 = client1.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers={**SAME_ORIGIN_HEADERS, **replay_headers},
        )
        assert replay_prefs_1.status_code == 401
        assert replay_prefs_1.json()["code"] == ErrorCode.SESSION_REVOKED.value

    # Spin up brand-new FastAPI app + fresh SQLAlchemy engine/pool (simulating server restart)
    app2 = _build_test_app(postgres_db_url)
    with TestClient(app2, base_url="http://testserver") as client2:
        replay_me_2 = client2.get(
            "/api/auth/me",
            headers={"Cookie": f"ontrack_session={captured_cookie}"},
        )
        assert replay_me_2.status_code == 401
        assert replay_me_2.json()["code"] == ErrorCode.SESSION_REVOKED.value


# ---------------------------------------------------------------------------
# AC-11: Multi-tab expected_session_id safety & cookie security attributes
# ---------------------------------------------------------------------------


def test_ac11_multi_tab_expected_session_id_and_cookie_attributes(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    # Part 1: HTTP app (cookie_secure=False) covering (a), (b), (c), and non-Secure cookie attrs
    app_http = _build_test_app(postgres_db_url, cookie_secure=False)
    with TestClient(app_http, base_url="http://testserver") as client:
        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(username="MultiTab", email="multitab@example.com"),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )

        # (a) Matching expected_session_id revokes and clears cookie
        login_1 = client.post(
            "/api/auth/login",
            json={"username": "MultiTab", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_1.status_code == 200
        set_cookie_http = login_1.headers.get("set-cookie", "")
        set_cookie_http_lower = set_cookie_http.lower()
        assert "httponly" in set_cookie_http_lower
        assert "samesite=lax" in set_cookie_http_lower
        assert "path=/" in set_cookie_http_lower
        assert "; secure" not in set_cookie_http_lower

        sid_1 = UUID(login_1.json()["session_id"])
        token_1 = client.cookies.get("ontrack_session")
        assert token_1 is not None

        logout_match = client.post(
            "/api/auth/logout",
            json={"expected_session_id": str(sid_1)},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert logout_match.status_code == 200
        assert logout_match.json() == {"revoked": True, "reason": "revoked"}
        assert "max-age=0" in logout_match.headers.get("set-cookie", "").lower()

        # (c) Already-revoked session retry returns already_revoked and clears cookie
        logout_already = client.post(
            "/api/auth/logout",
            json={"expected_session_id": str(sid_1)},
            headers={**SAME_ORIGIN_HEADERS, "Cookie": f"ontrack_session={token_1}"},
        )
        assert logout_already.status_code == 200
        assert logout_already.json() == {"revoked": False, "reason": "already_revoked"}
        assert "max-age=0" in logout_already.headers.get("set-cookie", "").lower()

        # (b) Stale Tab A retry while browser holds Tab B's fresh session -> superseded
        login_tab_a = client.post(
            "/api/auth/login",
            json={"username": "MultiTab", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_tab_a.status_code == 200
        sid_tab_a = UUID(login_tab_a.json()["session_id"])

        login_tab_b = client.post(
            "/api/auth/login",
            json={"username": "MultiTab", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_tab_b.status_code == 200
        sid_tab_b = UUID(login_tab_b.json()["session_id"])
        assert sid_tab_b != sid_tab_a
        token_tab_b = client.cookies.get("ontrack_session")
        assert token_tab_b is not None

        # Fire Tab A's stale logout retry against Tab B's active cookie
        stale_retry = client.post(
            "/api/auth/logout",
            json={"expected_session_id": str(sid_tab_a)},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert stale_retry.status_code == 200
        assert stale_retry.json() == {"revoked": False, "reason": "superseded"}
        assert "set-cookie" not in {k.lower() for k in stale_retry.headers}

        # Verify Tab B's session is still active in DB and accepted by /api/auth/me
        with db_session_factory() as db:
            tab_b_row = db.execute(
                select(UserSession).where(UserSession.session_id == sid_tab_b)
            ).scalar_one()
            assert tab_b_row.revoked_at is None

        me_tab_b = client.get("/api/auth/me")
        assert me_tab_b.status_code == 200
        assert UUID(me_tab_b.json()["session_id"]) == sid_tab_b

    # Part 2: HTTPS app (cookie_secure=True) verifies Secure attribute on set and delete cookies
    app_https = _build_test_app(postgres_db_url, cookie_secure=True)
    with TestClient(app_https, base_url="https://testserver") as https_client:
        login_sec = https_client.post(
            "/api/auth/login",
            json={"username": "MultiTab", "password": "Trail1@Pass"},
            headers=HTTPS_SAME_ORIGIN_HEADERS,
        )
        assert login_sec.status_code == 200
        set_cookie_sec = login_sec.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie_sec
        assert "samesite=lax" in set_cookie_sec
        assert "path=/" in set_cookie_sec
        assert "; secure" in set_cookie_sec

        logout_sec = https_client.post("/api/auth/logout", headers=HTTPS_SAME_ORIGIN_HEADERS)
        assert logout_sec.status_code == 200
        del_cookie_sec = logout_sec.headers.get("set-cookie", "").lower()
        assert "httponly" in del_cookie_sec
        assert "samesite=lax" in del_cookie_sec
        assert "path=/" in del_cookie_sec
        assert "; secure" in del_cookie_sec


# ---------------------------------------------------------------------------
# AC-13 & AC-70: Live per-request RBAC & immediate role downgrade effect
# ---------------------------------------------------------------------------


def test_ac13_ac70_live_per_request_rbac_and_role_downgrade(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_test_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        # Guest (no cookie) -> 401 UNAUTHORIZED
        guest_resp = client.get("/api/test/admin-only")
        assert guest_resp.status_code == 401
        assert guest_resp.json()["code"] == ErrorCode.UNAUTHORIZED.value

        # Unknown opaque cookie -> 401 UNAUTHORIZED
        bogus_resp = client.get(
            "/api/test/admin-only",
            headers={"Cookie": "ontrack_session=totally_unknown_token_value"},
        )
        assert bogus_resp.status_code == 401
        assert bogus_resp.json()["code"] == ErrorCode.UNAUTHORIZED.value

        # Register a regular user and an admin user
        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(username="RegularOne", email="reg1@example.com"),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(username="SystemAdmin", email="sysadmin@example.com"),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        with db_session_factory() as db, db.begin():
            admin_row = db.execute(
                select(User).where(User.username == "SystemAdmin")
            ).scalar_one()
            admin_row.user_type = UserRole.SYSTEM.value

        # Regular user -> 403 FORBIDDEN on require_admin
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "RegularOne", "password": "Trail1@Pass"},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 200
        )
        reg_admin_resp = client.get("/api/test/admin-only")
        assert reg_admin_resp.status_code == 403
        assert reg_admin_resp.json()["code"] == ErrorCode.FORBIDDEN.value

        # System admin -> 200 on require_admin
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "SystemAdmin", "password": "Trail1@Pass"},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 200
        )
        sys_admin_resp = client.get("/api/test/admin-only")
        assert sys_admin_resp.status_code == 200
        assert sys_admin_resp.json()["username"] == "SystemAdmin"
        assert sys_admin_resp.json()["role"] == UserRole.SYSTEM.value

        # Live role downgrade in DB (system -> regular) takes effect immediately without re-login
        with db_session_factory() as db, db.begin():
            admin_row = db.execute(
                select(User).where(User.username == "SystemAdmin")
            ).scalar_one()
            admin_row.user_type = UserRole.REGULAR.value

        downgraded_resp = client.get("/api/test/admin-only")
        assert downgraded_resp.status_code == 403
        assert downgraded_resp.json()["code"] == ErrorCode.FORBIDDEN.value
        assert client.get("/api/auth/me").json()["user_type"] == UserRole.REGULAR.value

        # Live deactivation in DB (regular -> inactive) -> 403 ACCOUNT_INACTIVE
        with db_session_factory() as db, db.begin():
            admin_row = db.execute(
                select(User).where(User.username == "SystemAdmin")
            ).scalar_one()
            admin_row.user_type = UserRole.INACTIVE.value

        inactive_admin_resp = client.get("/api/test/admin-only")
        assert inactive_admin_resp.status_code == 403
        assert inactive_admin_resp.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value


# ---------------------------------------------------------------------------
# AC-100..AC-103: ACTIVE-only contribution levels, boundaries & RBAC isolation
# ---------------------------------------------------------------------------


def test_ac100_to_ac103_contribution_level_active_only_boundaries_and_rbac_isolation(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_test_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        reg = client.post(
            "/api/auth/register",
            json=_register_payload(username="TrailHero", email="hero@example.com"),
            headers=SAME_ORIGIN_HEADERS,
        )
        assert reg.status_code == 201
        user_id = int(reg.json()["user_id"])

        # Seed uploads in EVERY non-ACTIVE status (must all be excluded from contribution_level)
        non_active_statuses = (
            UploadStatus.DRAFT.value,
            UploadStatus.PENDING.value,
            UploadStatus.PROCESSING.value,
            UploadStatus.RETRY.value,
            UploadStatus.TECHNICAL_FAILED.value,
            UploadStatus.REJECTED.value,
        )
        pending_upload_id: UUID | None = None
        with db_session_factory() as db, db.begin():
            for idx, st in enumerate(non_active_statuses):
                row = _insert_upload(db, user_id=user_id, status=st, suffix=f"nonact_{idx}")
                if st == UploadStatus.PENDING.value:
                    pending_upload_id = row.id
                # Insert a second row per non-ACTIVE status to ensure zero leakage
                _insert_upload(db, user_id=user_id, status=st, suffix=f"nonact_dup_{idx}")

        assert pending_upload_id is not None

        def _assert_level(
            expected_active: int,
            expected_level: str,
            expected_badge: str,
            expected_next: str | None,
            expected_to_next: int | None,
            *,
            check_login: bool = False,
        ) -> None:
            expected_dict: dict[str, Any] = {
                "level": expected_level,
                "badge_key": expected_badge,
                "active_count": expected_active,
                "next_level": expected_next,
                "tracks_to_next": expected_to_next,
            }
            if check_login:
                login_resp = client.post(
                    "/api/auth/login",
                    json={"username": "TrailHero", "password": "Trail1@Pass"},
                    headers=SAME_ORIGIN_HEADERS,
                )
                assert login_resp.status_code == 200
                assert login_resp.json()["contribution_level"] == expected_dict

            me_resp = client.get("/api/auth/me")
            assert me_resp.status_code == 200
            assert me_resp.json()["contribution_level"] == expected_dict

        # Boundary 0 (with 12 non-ACTIVE uploads present)
        _assert_level(0, "Explorer", "explorer", "Adventurer", 6, check_login=True)

        # Add 5 ACTIVE uploads -> boundary 5 (Explorer, 1 to Adventurer)
        with db_session_factory() as db, db.begin():
            for i in range(5):
                _insert_upload(
                    db, user_id=user_id, status=UploadStatus.ACTIVE.value, suffix=f"act_{i}"
                )
        _assert_level(5, "Explorer", "explorer", "Adventurer", 1, check_login=True)

        # AC-100: Promote 1 existing PENDING upload to ACTIVE -> boundary 6 (Adventurer, 4 to next)
        with db_session_factory() as db, db.begin():
            pending_row = db.get(Upload, pending_upload_id)
            assert pending_row is not None
            pending_row.status = UploadStatus.ACTIVE.value
        _assert_level(6, "Adventurer", "adventurer", "Trailblazer", 4, check_login=False)

        # Add 3 more ACTIVE (total 9) -> boundary 9 (Adventurer, 1 to Trailblazer)
        with db_session_factory() as db, db.begin():
            for i in range(6, 9):
                _insert_upload(
                    db, user_id=user_id, status=UploadStatus.ACTIVE.value, suffix=f"act_{i}"
                )
        _assert_level(9, "Adventurer", "adventurer", "Trailblazer", 1)

        # Add 1 more ACTIVE (total 10) -> boundary 10 (Trailblazer, 10 to Trail Master)
        with db_session_factory() as db, db.begin():
            _insert_upload(
                db, user_id=user_id, status=UploadStatus.ACTIVE.value, suffix="act_10"
            )
        _assert_level(10, "Trailblazer", "trailblazer", "Trail Master", 10, check_login=True)

        # Add 9 more ACTIVE (total 19) -> boundary 19 (Trailblazer, 1 to Trail Master)
        with db_session_factory() as db, db.begin():
            for i in range(11, 20):
                _insert_upload(
                    db, user_id=user_id, status=UploadStatus.ACTIVE.value, suffix=f"act_{i}"
                )
        _assert_level(19, "Trailblazer", "trailblazer", "Trail Master", 1)

        # Add 1 more ACTIVE (total 20) -> boundary 20 (Trail Master, next_level=None)
        with db_session_factory() as db, db.begin():
            _insert_upload(
                db, user_id=user_id, status=UploadStatus.ACTIVE.value, suffix="act_20"
            )
        _assert_level(20, "Trail Master", "trail_master", None, None, check_login=True)

        # Add 5 more ACTIVE (total 25) -> still Trail Master with active_count=25
        with db_session_factory() as db, db.begin():
            for i in range(21, 26):
                _insert_upload(
                    db, user_id=user_id, status=UploadStatus.ACTIVE.value, suffix=f"act_{i}"
                )
        _assert_level(25, "Trail Master", "trail_master", None, None)

        # AC-103: Trail Master (regular role) still receives 403 FORBIDDEN on require_admin
        admin_attempt = client.get("/api/test/admin-only")
        assert admin_attempt.status_code == 403
        assert admin_attempt.json()["code"] == ErrorCode.FORBIDDEN.value


# ---------------------------------------------------------------------------
# AC-111: Language preference persistence across fresh login & validation
# ---------------------------------------------------------------------------


def test_ac111_language_preference_persistence_and_validation(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_test_app(postgres_db_url)
    with TestClient(app, base_url="http://testserver") as client:
        # Unauthenticated PATCH -> 401 UNAUTHORIZED
        unauth = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert unauth.status_code == 401
        assert unauth.json()["code"] == ErrorCode.UNAUTHORIZED.value

        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(username="LangUser", email="lang@example.com"),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        login_1 = client.post(
            "/api/auth/login",
            json={"username": "LangUser", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_1.status_code == 200
        assert login_1.json()["preferred_language"] == "he"

        # Invalid locales and extra fields rejected with 422
        for bad_body in (
            {"preferred_language": "fr"},
            {"preferred_language": "EN"},
            {"preferred_language": ""},
            {"preferred_language": "en", "user_type": "system"},
            {},
        ):
            bad_resp = client.patch(
                "/api/me/preferences",
                json=bad_body,
                headers=SAME_ORIGIN_HEADERS,
            )
            assert bad_resp.status_code == 422
            assert bad_resp.json()["code"] == ErrorCode.VALIDATION_ERROR.value

        # Switch he -> en, logout, fresh login -> persists as en
        patch_en = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert patch_en.status_code == 200
        assert patch_en.json() == {"preferred_language": "en"}
        assert client.get("/api/auth/me").json()["preferred_language"] == "en"

        assert client.post("/api/auth/logout", headers=SAME_ORIGIN_HEADERS).status_code == 200
        login_2 = client.post(
            "/api/auth/login",
            json={"username": "LangUser", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_2.status_code == 200
        assert login_2.json()["preferred_language"] == "en"
        assert login_2.json()["user"]["preferred_language"] == "en"
        assert client.get("/api/auth/me").json()["preferred_language"] == "en"

        # Switch back en -> he, logout, fresh login -> persists as he
        patch_he = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "he"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert patch_he.status_code == 200
        assert patch_he.json() == {"preferred_language": "he"}

        assert client.post("/api/auth/logout", headers=SAME_ORIGIN_HEADERS).status_code == 200
        login_3 = client.post(
            "/api/auth/login",
            json={"username": "LangUser", "password": "Trail1@Pass"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login_3.status_code == 200
        assert login_3.json()["preferred_language"] == "he"

    with db_session_factory() as db:
        row = db.execute(select(User).where(User.username == "LangUser")).scalar_one()
        assert row.preferred_language == "he"


# ---------------------------------------------------------------------------
# CSRF Middleware: X-Requested-With + strict Origin enforcement
# ---------------------------------------------------------------------------


def test_csrf_middleware_enforcement_on_unsafe_methods(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    allowed_origin = "https://app.ontrack.example"
    app = _build_test_app(postgres_db_url, allowed_origins=(allowed_origin,))

    with TestClient(app, base_url="http://testserver") as client:
        # Register and log in cleanly with same-origin CSRF headers
        assert (
            client.post(
                "/api/auth/register",
                json=_register_payload(username="CsrfUser", email="csrf@example.com"),
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "CsrfUser", "password": "Trail1@Pass"},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 200
        )

        # GET is safe and unaffected even with no Origin / no X-Requested-With
        get_resp = client.get("/api/auth/me")
        assert get_resp.status_code == 200

        bad_header_sets: list[tuple[str, dict[str, str]]] = [
            ("missing both headers", {}),
            ("missing X-Requested-With", {"Origin": "http://testserver"}),
            (
                "blank X-Requested-With",
                {"Origin": "http://testserver", "X-Requested-With": "   "},
            ),
            ("missing Origin", {"X-Requested-With": "XMLHttpRequest"}),
            (
                "null Origin",
                {"Origin": "null", "X-Requested-With": "XMLHttpRequest"},
            ),
            (
                "mismatched Origin",
                {"Origin": "https://evil.example", "X-Requested-With": "XMLHttpRequest"},
            ),
            (
                "spoofed prefix Origin",
                {
                    "Origin": f"{allowed_origin}.evil.example",
                    "X-Requested-With": "XMLHttpRequest",
                },
            ),
            (
                "spoofed userinfo Origin",
                {
                    "Origin": "https://app.ontrack.example@evil.example",
                    "X-Requested-With": "XMLHttpRequest",
                },
            ),
            (
                "Origin with trailing path",
                {
                    "Origin": f"{allowed_origin}/login",
                    "X-Requested-With": "XMLHttpRequest",
                },
            ),
            (
                "malformed bracketed IPv6 Origin",
                {
                    "Origin": "http://[invalid",
                    "X-Requested-With": "XMLHttpRequest",
                },
            ),
            (
                "IPv6 Origin with trailing netloc junk",
                {
                    "Origin": "http://[::1].evil.example",
                    "X-Requested-With": "XMLHttpRequest",
                },
            ),
            (
                "malformed bracketed IPv6 Host",
                {
                    "Host": "[bad",
                    "Origin": allowed_origin,
                    "X-Requested-With": "XMLHttpRequest",
                },
            ),
        ]

        # Enforce across POST, PATCH, and DELETE
        for label, headers in bad_header_sets:
            r_post = client.post(
                "/api/auth/login",
                json={"username": "CsrfUser", "password": "Trail1@Pass"},
                headers=headers,
            )
            assert r_post.status_code == 403, f"POST failed for {label}"
            assert r_post.json()["code"] == ErrorCode.CSRF_VALIDATION_FAILED.value

            r_patch = client.patch(
                "/api/me/preferences",
                json={"preferred_language": "en"},
                headers=headers,
            )
            assert r_patch.status_code == 403, f"PATCH failed for {label}"
            assert r_patch.json()["code"] == ErrorCode.CSRF_VALIDATION_FAILED.value

            r_delete = client.delete("/api/test/csrf-probe", headers=headers)
            assert r_delete.status_code == 403, f"DELETE failed for {label}"
            assert r_delete.json()["code"] == ErrorCode.CSRF_VALIDATION_FAILED.value

        # Valid same-origin headers succeed on PATCH and DELETE
        ok_patch_same = client.patch(
            "/api/me/preferences",
            json={"preferred_language": "en"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert ok_patch_same.status_code == 200
        ok_delete_same = client.delete("/api/test/csrf-probe", headers=SAME_ORIGIN_HEADERS)
        assert ok_delete_same.status_code == 200
        assert ok_delete_same.json() == {"deleted_by": "CsrfUser"}

        # Valid explicitly allowed Origin succeeds on POST, PATCH, and DELETE
        allowed_headers = {
            "Origin": allowed_origin,
            "X-Requested-With": "fetch",
        }
        assert (
            client.patch(
                "/api/me/preferences",
                json={"preferred_language": "he"},
                headers=allowed_headers,
            ).status_code
            == 200
        )
        assert client.delete("/api/test/csrf-probe", headers=allowed_headers).status_code == 200

        # Reverse-proxy X-Forwarded-Proto matching Host + Origin succeeds; mismatched fails
        proxy_ok = client.delete(
            "/api/test/csrf-probe",
            headers={
                "Host": "proxy.ontrack.example",
                "X-Forwarded-Proto": "https",
                "Origin": "https://proxy.ontrack.example",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        assert proxy_ok.status_code == 200

        proxy_scheme_mismatch = client.delete(
            "/api/test/csrf-probe",
            headers={
                "Host": "proxy.ontrack.example",
                "X-Forwarded-Proto": "https",
                "Origin": "http://proxy.ontrack.example",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        assert proxy_scheme_mismatch.status_code == 403
        assert proxy_scheme_mismatch.json()["code"] == ErrorCode.CSRF_VALIDATION_FAILED.value

    # Verify DB state stayed consistent (last valid PATCH set 'he')
    with db_session_factory() as db:
        row = db.execute(select(User).where(User.username == "CsrfUser")).scalar_one()
        assert row.preferred_language == "he"
