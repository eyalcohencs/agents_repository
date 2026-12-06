"""Unit tests for the production smoke-test CLI (app.ops.smoke_test, AC-95)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.ops import smoke_test as smoke_module
from app.ops.smoke_test import build_cli_parser, main, run_smoke_tests, validate_base_url


def test_smoke_cli_parser_forbids_password_flag() -> None:
    parser = build_cli_parser()
    option_strings = {opt for action in parser._actions for opt in action.option_strings}
    assert "--password" not in option_strings
    assert "--username" not in option_strings
    assert {"--base-url", "--strict-prod", "--timeout-s", "--output-json"}.issubset(option_strings)


def test_validate_base_url_enforces_scheme_and_rejects_unsafe_urls() -> None:
    assert validate_base_url("http://localhost:8080/") == (
        "http://localhost:8080",
        "http://localhost:8080",
    )
    assert validate_base_url("https://ontrack.example.com:443") == (
        "https://ontrack.example.com",
        "https://ontrack.example.com",
    )

    with pytest.raises(ValueError, match="https"):
        validate_base_url("http://ontrack.example.com", strict_prod=True)

    for bad_url in (
        "",
        "ftp://ontrack.example.com",
        "https://user:pass@ontrack.example.com",
        "https://ontrack.example.com?foo=bar",
        "https://ontrack.example.com#frag",
        "https://ontrack.example.com\n",
        "https:///missing-host",
    ):
        with pytest.raises(ValueError):
            validate_base_url(bad_url)


def test_run_smoke_tests_strict_prod_authenticated_happy_path_and_no_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session_id = str(uuid4())
    seen_requests: list[tuple[str, str, dict[str, str]]] = []
    secret_password = "VerySecretSmokePassword!23"
    secret_cookie = "raw-opaque-session-token-999"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (
                request.method,
                str(request.url),
                {k.lower(): v for k, v in request.headers.items()},
            )
        )
        path = request.url.path
        if path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "database": "ok"})
        if path == "/api/config/public":
            return httpx.Response(
                200,
                json={
                    "support_email": "support@ontrack.example.com",
                    "network_layer_min_zoom": 12,
                    "max_upload_mb": 10,
                },
            )
        if path in ("/docs", "/redoc", "/openapi.json"):
            return httpx.Response(404, json={"detail": "Not Found"})
        if path == "/privacy-and-terms-of-use":
            return httpx.Response(200, text="<html><body>Legal</body></html>")
        if path == "/api/auth/login":
            assert request.headers.get("origin") == "https://ontrack.example.com"
            assert request.headers.get("x-requested-with") == "OnTrackSmokeTest"
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"username": "smoke_user", "password": secret_password}
            return httpx.Response(
                200,
                json={"session_id": session_id},
                headers={
                    "Set-Cookie": (
                        f"ontrack_session={secret_cookie}; Path=/; HttpOnly; Secure; SameSite=Lax"
                    )
                },
            )
        if path == "/api/auth/me":
            assert secret_cookie in request.headers.get("cookie", "")
            return httpx.Response(200, json={"username": "smoke_user", "session_id": session_id})
        if path == "/api/map/search":
            assert request.url.query == b"q=Carmel&limit=1"
            return httpx.Response(200, json={"results": []})
        if path == "/api/network/edges":
            assert request.url.query == b"bbox=34.9,32.5,35.1,32.7&zoom=12"
            return httpx.Response(200, json={"edges": []})
        if path == "/api/auth/logout":
            assert request.headers.get("origin") == "https://ontrack.example.com"
            assert request.headers.get("x-requested-with") == "OnTrackSmokeTest"
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"expected_session_id": session_id}
            return httpx.Response(200, json={"revoked": True, "reason": "revoked"})
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        report = run_smoke_tests(
            "https://ontrack.example.com",
            strict_prod=True,
            timeout_s=5.0,
            username="smoke_user",
            password=secret_password,
            client=client,
        )

    assert report.passed is True
    assert report.status == "ok"
    assert report.authenticated is True
    assert [c.name for c in report.checks] == [
        "health",
        "public_config",
        "docs_disabled",
        "redoc_disabled",
        "openapi_disabled",
        "spa_fallback",
        "auth_login",
        "auth_me",
        "map_search",
        "network_edges",
        "auth_logout",
    ]
    serialized = json.dumps(report.to_dict())
    assert secret_password not in serialized
    assert secret_cookie not in serialized

    # Verify CLI --output-json & env-only credential loading
    output_file = tmp_path / "reports" / "smoke.json"
    monkeypatch.setenv("SMOKE_USERNAME", "smoke_user")
    monkeypatch.setenv("SMOKE_PASSWORD", secret_password)

    def fake_run_smoke(
        base_url: str,
        *,
        strict_prod: bool = False,
        timeout_s: float = 10.0,
        username: str | None = None,
        password: str | None = None,
        client: httpx.Client | None = None,
    ) -> Any:
        _ = (base_url, strict_prod, timeout_s, username, password, client)
        return report

    monkeypatch.setattr(smoke_module, "run_smoke_tests", fake_run_smoke)
    exit_code = main(
        [
            "--base-url",
            "https://ontrack.example.com",
            "--strict-prod",
            "--output-json",
            str(output_file),
        ]
    )
    assert exit_code == 0
    written = json.loads(output_file.read_text(encoding="utf-8"))
    assert written["status"] == "ok"
    stdout_json = json.loads(capsys.readouterr().out)
    assert stdout_json["passed_count"] == len(report.checks)
    assert secret_password not in output_file.read_text(encoding="utf-8")
    assert secret_cookie not in output_file.read_text(encoding="utf-8")


def test_run_smoke_tests_catches_strict_prod_and_cookie_failures_and_partial_creds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "database": "ok"})
        if path == "/api/config/public":
            return httpx.Response(
                200,
                json={
                    "support_email": "support@ontrack.local",
                    "network_layer_min_zoom": 12,
                    "max_upload_mb": 10,
                    "ors_api_key": "should-never-appear",
                },
            )
        if path == "/docs":
            return httpx.Response(200, text="Swagger UI")
        if path in ("/redoc", "/openapi.json"):
            return httpx.Response(404)
        if path == "/privacy-and-terms-of-use":
            return httpx.Response(200, text="ok")
        if path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"session_id": str(uuid4())},
                headers={"Set-Cookie": "ontrack_session=tok; Path=/; HttpOnly; SameSite=Lax"},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(failing_handler)) as client:
        report = run_smoke_tests(
            "https://ontrack.example.com",
            strict_prod=True,
            username="alice",
            password="pw",
            client=client,
        )

    assert report.passed is False
    assert report.status == "failed"
    by_name = {c.name: c for c in report.checks}
    assert by_name["public_config"].passed is False
    assert ".local" in by_name["public_config"].detail
    assert "ors_api_key" in by_name["public_config"].detail
    assert by_name["docs_disabled"].passed is False
    assert by_name["auth_login"].passed is False
    assert "Secure" in by_name["auth_login"].detail
    assert by_name["auth_logout"].passed is False

    # Partial credentials fail fast
    with pytest.raises(ValueError, match="SMOKE_USERNAME"):
        run_smoke_tests("http://localhost:8080", username="only-user", password=None)

    monkeypatch.setenv("SMOKE_USERNAME", "only-user")
    monkeypatch.delenv("SMOKE_PASSWORD", raising=False)
    assert main(["--base-url", "http://localhost:8080"]) == 1

    # Unauthenticated non-strict skips auth checks cleanly
    def unauth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "database": "ok"})
        if request.url.path == "/api/config/public":
            return httpx.Response(
                200,
                json={
                    "support_email": "support@ontrack.local",
                    "network_layer_min_zoom": 12,
                    "max_upload_mb": 10,
                },
            )
        if request.url.path == "/privacy-and-terms-of-use":
            return httpx.Response(200, text="ok")
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(unauth_handler)) as client:
        unauth_report = run_smoke_tests("http://localhost:8080", client=client)
    assert unauth_report.passed is True
    assert unauth_report.authenticated is False
    assert [c.name for c in unauth_report.checks] == ["health", "public_config", "spa_fallback"]
