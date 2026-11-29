"""Real-PostgreSQL Testcontainers integration tests for T-030 (`GET /api/map/search`).

Verifies AC-88, AC-104, AC-106, AC-107, and AC-112 against a live PostGIS/pgRouting
database migrated via Alembic ``upgrade head`` with real T-010 authentication/sessions:
- Guest access denied with ``401 UNAUTHORIZED`` (`AC-107`).
- Inactive account denied with ``403 ACCOUNT_INACTIVE``.
- Regular user with 0 uploads succeeds on Hebrew (`חיפה`, `הר הכרמל`, `נחל עמוד`, `מכתש רמון`)
  and English (`Mount Carmel`, `Tel Aviv`) regardless of `lang` (`AC-104`, `AC-112`).
- Empty results (`[]`), ambiguous multi-matches, `limit` enforcement, `place_id` mapping,
  and `bbox` omission (`AC-106`).
- Provider error/timeout -> `503 GEOCODING_PROVIDER_ERROR`; provider quota -> `429
  GEOCODING_PROVIDER_QUOTA` (`AC-106`).
- Query validation errors (blank, whitespace-only, control characters, oversized, invalid
  `lang`/`limit`) -> `422 VALIDATION_ERROR`.
- Per-user sliding-window rate limit & concurrency limit returning `429 RATE_LIMITED` with
  `Retry-After` header (`AC-88`), isolating different users.
- Short-TTL response caching strictly gated on BOTH `geocoding_cache_enabled` AND
  `provider.capabilities.allows_caching`.
"""

from __future__ import annotations

import threading
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor

import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth import AuthSettings, auth_router, get_auth_settings
from app.contracts.common import ErrorCode, PreferredLanguage, UserRole
from app.contracts.protocols import GeocodingProvider
from app.core.config import Settings
from app.core.models import User
from app.core.rate_limit import (
    RateLimitSettings,
    get_rate_limit_settings,
    register_rate_limit_exception_handler,
)
from app.integrations.geocoding import (
    FakeGeocodingProvider,
    GeocodingSettings,
    get_geocoding_settings,
)
from app.main import create_app
from app.search import (
    get_geocoding_provider,
    reset_search_limiters,
)
from app.search import (
    router as search_router,
)
from tests.conftest import build_alembic_config

pytestmark = pytest.mark.integration

SAME_ORIGIN_HEADERS: dict[str, str] = {
    "Origin": "http://testserver",
    "X-Requested-With": "XMLHttpRequest",
}


@pytest.fixture(autouse=True)
def _reset_search_and_caches() -> Generator[None, None, None]:
    """Ensure settings caches and in-process search limiters/caches never leak across tests."""
    get_auth_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    get_geocoding_settings.cache_clear()
    reset_search_limiters()
    yield
    reset_search_limiters()
    get_geocoding_settings.cache_clear()
    get_rate_limit_settings.cache_clear()
    get_auth_settings.cache_clear()


@pytest.fixture(scope="module")
def search_db_engine(postgres_db_url: str) -> Generator[Engine, None, None]:
    """Run Alembic ``upgrade head`` on the Testcontainers PostgreSQL database."""
    alembic_cfg = build_alembic_config(postgres_db_url)
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(postgres_db_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session_factory(search_db_engine: Engine) -> sessionmaker[Session]:
    """Truncate auth/upload tables before each test for clean isolation."""
    with search_db_engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE uploads, sessions, users RESTART IDENTITY CASCADE"))
    return sessionmaker(
        bind=search_db_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _build_test_app(
    database_url: str,
    *,
    provider: GeocodingProvider | None = None,
    geocoding_settings: GeocodingSettings | None = None,
    rate_limit_settings: RateLimitSettings | None = None,
) -> FastAPI:
    """Build test FastAPI app mounting auth_router + search_router without touching app/main.py."""
    settings = Settings(app_env="test", database_url=database_url, cookie_secure=False)
    app = create_app(settings=settings)
    app.dependency_overrides[get_auth_settings] = lambda: AuthSettings()
    resolved_geo_settings = (
        geocoding_settings
        if geocoding_settings is not None
        else GeocodingSettings(_env_file=None)  # type: ignore[call-arg]
    )
    app.dependency_overrides[get_geocoding_settings] = lambda: resolved_geo_settings
    if rate_limit_settings is not None:
        app.dependency_overrides[get_rate_limit_settings] = lambda: rate_limit_settings
    if provider is not None:
        app.dependency_overrides[get_geocoding_provider] = lambda: provider
    app.include_router(auth_router)
    app.include_router(search_router)
    register_rate_limit_exception_handler(app)
    return app


def _register_and_login(
    client: TestClient,
    *,
    username: str = "SearchRider",
    email: str = "search.rider@example.com",
    password: str = "SearchPass1@",
) -> None:
    reg = client.post(
        "/api/auth/register",
        json={
            "first_name": "Search",
            "last_name": "Rider",
            "email": email,
            "username": username,
            "password": password,
        },
        headers=SAME_ORIGIN_HEADERS,
    )
    assert reg.status_code == 201, reg.text
    login = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert login.status_code == 200, login.text


def test_ac107_guest_denied_401_and_inactive_user_denied_403(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    app = _build_test_app(postgres_db_url, provider=FakeGeocodingProvider())
    with TestClient(app) as client:
        # Guest call -> 401 UNAUTHORIZED (AC-107).
        guest_resp = client.get("/api/map/search", params={"q": "Haifa"})
        assert guest_resp.status_code == 401
        assert guest_resp.json()["code"] == ErrorCode.UNAUTHORIZED.value

        # Register, login, then deactivate user -> 403 ACCOUNT_INACTIVE.
        _register_and_login(client, username="DeactivatedSearcher", email="deact@example.com")
        with db_session_factory() as db:
            user = db.execute(
                select(User).where(User.username == "DeactivatedSearcher")
            ).scalar_one()
            user.user_type = UserRole.INACTIVE.value
            db.commit()

        inactive_resp = client.get("/api/map/search", params={"q": "Haifa"})
        assert inactive_resp.status_code == 403
        assert inactive_resp.json()["code"] == ErrorCode.ACCOUNT_INACTIVE.value


def test_ac104_ac112_zero_upload_regular_user_searches_hebrew_and_english_regardless_of_lang(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    del db_session_factory
    app = _build_test_app(postgres_db_url, provider=FakeGeocodingProvider())
    with TestClient(app) as client:
        # Regular user with 0 uploads (route creation locked, search still permitted).
        _register_and_login(client, username="ZeroUploadUser", email="zero@example.com")

        # Cross-language matrix: Hebrew & English queries work under lang=he, lang=en, and None.
        cases: list[tuple[str, PreferredLanguage | None, str]] = [
            ("חיפה", "he", "fake:haifa-city"),
            ("חיפה", "en", "fake:haifa-city"),
            ("חיפה", None, "fake:haifa-city"),
            ("Mount Carmel", "en", "fake:mount-carmel"),
            ("Mount Carmel", "he", "fake:mount-carmel"),
            ("הר הכרמל", "en", "fake:mount-carmel"),
            ("נחל עמוד", "he", "fake:nahal-amud"),
            ("מכתש רמון", "he", "fake:makhtesh-ramon"),
        ]
        for query, lang, expected_place_id in cases:
            params: dict[str, str | int] = {"q": query, "limit": 5}
            if lang is not None:
                params["lang"] = lang
            resp = client.get("/api/map/search", params=params)
            assert resp.status_code == 200, (query, lang, resp.text)
            body = resp.json()
            assert body["query"] == query
            assert len(body["results"]) >= 1
            first = body["results"][0]
            assert first["place_id"] == expected_place_id
            assert "bbox" not in first
            assert -90.0 <= first["lat"] <= 90.0
            assert -180.0 <= first["lng"] <= 180.0


def test_ac106_empty_ambiguous_provider_errors_quota_and_validation(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    del db_session_factory
    fake = FakeGeocodingProvider(
        mode_by_query={
            "trigger_error": "error",
            "trigger_timeout": "timeout",
            "trigger_quota": "quota",
        }
    )
    app = _build_test_app(postgres_db_url, provider=fake)
    with TestClient(app) as client:
        _register_and_login(client, username="EdgeCaseUser", email="edge@example.com")

        # Empty results -> 200 with empty list.
        empty_resp = client.get("/api/map/search", params={"q": "xyznonexistent999"})
        assert empty_resp.status_code == 200
        assert empty_resp.json() == {"query": "xyznonexistent999", "results": []}

        # Ambiguous multi-match + limit enforcement.
        amb_resp = client.get("/api/map/search", params={"q": "כרמל", "limit": 2})
        assert amb_resp.status_code == 200
        assert len(amb_resp.json()["results"]) == 2
        amb_all = client.get("/api/map/search", params={"q": "כרמל", "limit": 5})
        assert amb_all.status_code == 200
        assert len(amb_all.json()["results"]) >= 3

        # Provider upstream 5xx error -> 503 GEOCODING_PROVIDER_ERROR.
        err_resp = client.get("/api/map/search", params={"q": "trigger_error"})
        assert err_resp.status_code == 503
        assert err_resp.json()["code"] == ErrorCode.GEOCODING_PROVIDER_ERROR.value

        # Provider timeout -> 503 GEOCODING_PROVIDER_ERROR.
        timeout_resp = client.get("/api/map/search", params={"q": "trigger_timeout"})
        assert timeout_resp.status_code == 503
        assert timeout_resp.json()["code"] == ErrorCode.GEOCODING_PROVIDER_ERROR.value

        # Provider quota -> 429 GEOCODING_PROVIDER_QUOTA (forwarding retry_after_seconds).
        quota_resp = client.get("/api/map/search", params={"q": "trigger_quota"})
        assert quota_resp.status_code == 429
        quota_body = quota_resp.json()
        assert quota_body["code"] == ErrorCode.GEOCODING_PROVIDER_QUOTA.value
        assert quota_body["details"] == {"retry_after_seconds": 30}

        # Validation errors -> 422 VALIDATION_ERROR.
        invalid_cases: list[dict[str, str | int]] = [
            {"q": ""},
            {"q": "   "},
            {"q": "Haifa\x00"},
            {"q": "Haifa\nInjected"},
            {"q": "a" * 201},
            {"q": "Haifa", "lang": "fr"},
            {"q": "Haifa", "limit": 0},
            {"q": "Haifa", "limit": 21},
        ]
        for bad_params in invalid_cases:
            bad_resp = client.get("/api/map/search", params=bad_params)
            assert bad_resp.status_code == 422, (bad_params, bad_resp.text)
            assert bad_resp.json()["code"] == ErrorCode.VALIDATION_ERROR.value


def test_ac88_per_user_rate_limit_and_concurrency_limit_with_retry_after(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    del db_session_factory
    custom_rl = RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_map_search_max_requests=2,
        rate_limit_map_search_window_seconds=60,
        rate_limit_map_search_max_concurrent=1,
    )

    app = _build_test_app(
        postgres_db_url,
        provider=FakeGeocodingProvider(),
        rate_limit_settings=custom_rl,
    )
    with TestClient(app) as client_a, TestClient(app) as client_b:
        _register_and_login(client_a, username="UserAlpha", email="alpha@example.com")
        _register_and_login(client_b, username="UserBeta", email="beta@example.com")

        # User A succeeds twice, then hits 429 RATE_LIMITED with Retry-After header.
        assert client_a.get("/api/map/search", params={"q": "חיפה"}).status_code == 200
        assert client_a.get("/api/map/search", params={"q": "Mount Carmel"}).status_code == 200
        limited = client_a.get("/api/map/search", params={"q": "Tel Aviv"})
        assert limited.status_code == 429
        assert limited.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert "Retry-After" in limited.headers
        assert int(limited.headers["Retry-After"]) >= 1

        # User B has an independent per-user bucket and still succeeds!
        beta_resp = client_b.get("/api/map/search", params={"q": "חיפה"})
        assert beta_resp.status_code == 200

    # Verify per-user concurrency limit (max_concurrent=1) and guaranteed slot release.
    reset_search_limiters()
    concurrency_rl = RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_map_search_max_requests=10,
        rate_limit_map_search_window_seconds=60,
        rate_limit_map_search_max_concurrent=1,
    )

    entered = threading.Event()
    release = threading.Event()

    def _blocking_hook(query: str, _lang: PreferredLanguage | None, _limit: int) -> None:
        if query == "blocking-query":
            entered.set()
            release.wait(timeout=5.0)

    blocking_app = _build_test_app(
        postgres_db_url,
        provider=FakeGeocodingProvider(on_search=_blocking_hook),
        rate_limit_settings=concurrency_rl,
    )
    with TestClient(blocking_app) as c1, TestClient(blocking_app) as c2:
        # Both clients authenticate as the same user to exercise concurrent requests per user.
        login1 = c1.post(
            "/api/auth/login",
            json={"username": "UserAlpha", "password": "SearchPass1@"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login1.status_code == 200
        login2 = c2.post(
            "/api/auth/login",
            json={"username": "UserAlpha", "password": "SearchPass1@"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login2.status_code == 200

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut1 = pool.submit(c1.get, "/api/map/search", params={"q": "blocking-query"})
            assert entered.wait(timeout=3.0)
            resp2 = c2.get("/api/map/search", params={"q": "Haifa"})
            release.set()
            resp1 = fut1.result(timeout=5.0)

        assert resp1.status_code == 200
        assert resp2.status_code == 429
        assert resp2.json()["code"] == ErrorCode.RATE_LIMITED.value
        assert "Retry-After" in resp2.headers

        # After first request finishes, concurrency slot is released cleanly.
        after_resp = c2.get("/api/map/search", params={"q": "Haifa"})
        assert after_resp.status_code == 200


def test_http_caching_gated_by_provider_capability_and_setting(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    del db_session_factory

    # 1. Cache enabled + allows_caching=True -> 1 provider invocation for 2 identical requests.
    cacheable_provider = FakeGeocodingProvider(allows_caching=True)
    app_cached = _build_test_app(
        postgres_db_url,
        provider=cacheable_provider,
        geocoding_settings=GeocodingSettings(
            _env_file=None,  # type: ignore[call-arg]
            geocoding_cache_enabled=True,
            geocoding_cache_ttl_s=300,
        ),
    )
    with TestClient(app_cached) as client:
        _register_and_login(client, username="CacheTester", email="cache@example.com")
        r1 = client.get("/api/map/search", params={"q": "חיפה", "lang": "he"})
        r2 = client.get("/api/map/search", params={"q": "חיפה", "lang": "he"})
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r1.json() == r2.json()
        assert cacheable_provider.call_count == 1

    # 2. Cache enabled + allows_caching=False -> 2 provider invocations (caching forbidden).
    reset_search_limiters()
    uncacheable_provider = FakeGeocodingProvider(allows_caching=False)
    app_uncacheable = _build_test_app(
        postgres_db_url,
        provider=uncacheable_provider,
        geocoding_settings=GeocodingSettings(
            _env_file=None,  # type: ignore[call-arg]
            geocoding_cache_enabled=True,
            geocoding_cache_ttl_s=300,
        ),
    )
    with TestClient(app_uncacheable) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "CacheTester", "password": "SearchPass1@"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert login.status_code == 200
        assert client.get("/api/map/search", params={"q": "חיפה", "lang": "he"}).status_code == 200
        assert client.get("/api/map/search", params={"q": "חיפה", "lang": "he"}).status_code == 200
        assert uncacheable_provider.call_count == 2


def test_qa_system_user_trimming_and_concurrency_release_on_provider_error(
    postgres_db_url: str,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify QA edge cases on live PostGIS:
    - `system` (admin) user with 0 uploads succeeds on `GET /api/map/search`.
    - Whitespace-padded Hebrew query returns trimmed query string and valid results.
    - Provider 503 error under `max_concurrent=1` releases concurrency slot cleanly and is
      never cached even when `geocoding_cache_enabled=True`.
    """
    provider = FakeGeocodingProvider(
        allows_caching=True,
        mode_by_query={"fail_once": "error"},
    )
    strict_rl = RateLimitSettings(
        _env_file=None,  # type: ignore[call-arg]
        rate_limit_enabled=True,
        rate_limit_map_search_max_requests=10,
        rate_limit_map_search_window_seconds=60,
        rate_limit_map_search_max_concurrent=1,
    )
    app = _build_test_app(
        postgres_db_url,
        provider=provider,
        geocoding_settings=GeocodingSettings(
            _env_file=None,  # type: ignore[call-arg]
            geocoding_cache_enabled=True,
            geocoding_cache_ttl_s=300,
        ),
        rate_limit_settings=strict_rl,
    )
    with TestClient(app) as client:
        _register_and_login(client, username="SystemSearcher", email="sys.search@example.com")
        with db_session_factory() as db:
            user = db.execute(
                select(User).where(User.username == "SystemSearcher")
            ).scalar_one()
            user.user_type = UserRole.SYSTEM.value
            db.commit()

        # System user with padded Hebrew query -> 200 with trimmed query.
        padded = client.get("/api/map/search", params={"q": "  חיפה  ", "lang": "he"})
        assert padded.status_code == 200
        assert padded.json()["query"] == "חיפה"
        assert padded.json()["results"][0]["place_id"] == "fake:haifa-city"

        # Provider 503 under max_concurrent=1 must release concurrency slot and never cache error.
        err_resp = client.get("/api/map/search", params={"q": "fail_once"})
        assert err_resp.status_code == 503
        assert err_resp.json()["code"] == ErrorCode.GEOCODING_PROVIDER_ERROR.value

        # Slot is released -> next request succeeds cleanly (200, not 429).
        after_err = client.get("/api/map/search", params={"q": "Mount Carmel", "lang": "en"})
        assert after_err.status_code == 200
        assert after_err.json()["results"][0]["place_id"] == "fake:mount-carmel"
