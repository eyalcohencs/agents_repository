"""Production / staging smoke-test CLI (AC-95)."""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from app.auth.config import normalize_origin

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_SECRET_KEY_SUBSTRINGS = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "database_url",
    "dsn",
)
_CSRF_HEADER_NAME = "X-Requested-With"
_CSRF_HEADER_VALUE = "OnTrackSmokeTest"


@dataclass(frozen=True, slots=True)
class SmokeCheckResult:
    """Outcome of a single smoke check without sensitive tokens or passwords."""

    name: str
    passed: bool
    status_code: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "status_code": self.status_code,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class SmokeTestReport:
    """Aggregated smoke-test execution report."""

    status: Literal["ok", "failed"]
    base_url: str
    strict_prod: bool
    authenticated: bool
    checks: tuple[SmokeCheckResult, ...]

    @property
    def passed(self) -> bool:
        """Return ``True`` when every executed smoke check succeeded."""
        return all(check.passed for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "base_url": self.base_url,
            "strict_prod": self.strict_prod,
            "authenticated": self.authenticated,
            "passed_count": sum(1 for check in self.checks if check.passed),
            "failed_count": sum(1 for check in self.checks if not check.passed),
            "checks": [check.to_dict() for check in self.checks],
        }


def validate_base_url(raw_url: str, *, strict_prod: bool = False) -> tuple[str, str]:
    """Validate and normalize ``base_url``, returning ``(normalized_base_url, origin)``."""
    if not isinstance(raw_url, str) or not raw_url:
        raise ValueError("base_url must be a non-empty URL.")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw_url):
        raise ValueError("base_url must not contain whitespace or control characters.")

    parsed = urlsplit(raw_url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError("base_url scheme must be http or https.")
    if strict_prod and scheme != "https":
        raise ValueError("--strict-prod requires an https:// base_url.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("base_url must not contain userinfo credentials.")
    if parsed.query != "" or parsed.fragment != "":
        raise ValueError("base_url must not contain a query string or fragment.")
    if "\\" in raw_url:
        raise ValueError("base_url must not contain backslashes.")
    if not parsed.netloc or parsed.netloc.endswith(":"):
        raise ValueError("base_url must include a valid host.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("base_url contains an invalid port.") from exc

    if port is not None and not (1 <= port <= 65535):
        raise ValueError("base_url port must be between 1 and 65535.")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("base_url must include a non-empty hostname.")
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError as exc:
            raise ValueError("base_url contains an invalid IPv6 host.") from exc

    origin = normalize_origin(f"{scheme}://{parsed.netloc}")
    if origin is None:
        raise ValueError("base_url has an invalid origin.")

    clean_path = parsed.path.rstrip("/")
    normalized_base = f"{origin}{clean_path}" if clean_path else origin
    return normalized_base, origin


def _validate_timeout(timeout_s: float) -> float:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError("--timeout-s must be a finite number greater than 0.")
    resolved = float(timeout_s)
    if not math.isfinite(resolved) or resolved <= 0.0:
        raise ValueError("--timeout-s must be a finite number greater than 0.")
    return resolved


def _resolve_credentials(
    username: str | None,
    password: str | None,
) -> tuple[str, str] | None:
    user = (username or "").strip()
    pwd = password or ""
    if bool(user) != bool(pwd):
        raise ValueError(
            "Both SMOKE_USERNAME and SMOKE_PASSWORD must be set together (or both unset)."
        )
    if not user:
        return None
    return user, pwd


def _scrub_secrets(text: str, secrets: Sequence[str]) -> str:
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def _find_secret_keys(payload: Any, prefix: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(payload, Mapping):
        for raw_key, value in payload.items():
            key = str(raw_key)
            full_key = f"{prefix}.{key}" if prefix else key
            lowered = key.lower()
            if any(marker in lowered for marker in _SECRET_KEY_SUBSTRINGS):
                found.append(full_key)
            found.extend(_find_secret_keys(value, full_key))
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            found.extend(_find_secret_keys(item, f"{prefix}[{idx}]"))
    return found


def _is_valid_prod_email(email: str) -> bool:
    cleaned = email.strip()
    local, sep, domain = cleaned.partition("@")
    return bool(
        sep
        and local
        and domain
        and "@" not in domain
        and "." in domain
        and not domain.startswith(".")
        and not domain.endswith(".")
        and not domain.lower().endswith(".local")
        and not any(ch.isspace() for ch in cleaned)
    )


def _extract_set_cookie_values(response: httpx.Response) -> list[str]:
    values = response.headers.get_list("set-cookie")
    tokens: list[str] = []
    for header in values:
        first_part = header.split(";", 1)[0]
        if "=" in first_part:
            _, _, val = first_part.partition("=")
            if val.strip():
                tokens.append(val.strip())
    return tokens


def _verify_session_cookie_flags(
    response: httpx.Response,
    *,
    strict_prod: bool,
) -> tuple[bool, str]:
    headers = response.headers.get_list("set-cookie")
    if not headers:
        return False, "Missing Set-Cookie header on login response."

    for raw_header in headers:
        parts = [segment.strip() for segment in raw_header.split(";") if segment.strip()]
        if not parts or "=" not in parts[0]:
            continue
        attrs_lower = [part.lower() for part in parts[1:]]
        has_httponly = "httponly" in attrs_lower
        has_samesite_lax = any(attr == "samesite=lax" for attr in attrs_lower)
        has_secure = "secure" in attrs_lower
        if has_httponly and has_samesite_lax and (not strict_prod or has_secure):
            return True, "Session cookie attributes verified."

    required = "HttpOnly, SameSite=Lax, Secure" if strict_prod else "HttpOnly, SameSite=Lax"
    return False, f"Session cookie missing required attributes ({required})."


def _safe_json(response: httpx.Response) -> dict[str, Any] | None:
    try:
        data = response.json()
    except ValueError:
        return None
    if isinstance(data, dict):
        return data
    return None


def run_smoke_tests(
    base_url: str,
    *,
    strict_prod: bool = False,
    timeout_s: float = 10.0,
    username: str | None = None,
    password: str | None = None,
    client: httpx.Client | None = None,
) -> SmokeTestReport:
    """Execute non-destructive AC-95 HTTP smoke checks against ``base_url``."""
    normalized_base, origin = validate_base_url(base_url, strict_prod=strict_prod)
    validated_timeout = _validate_timeout(timeout_s)
    credentials = _resolve_credentials(username, password)

    secrets: list[str] = []
    if credentials is not None:
        secrets.append(credentials[1])

    checks: list[SmokeCheckResult] = []
    owns_client = client is None
    active_client = (
        httpx.Client(timeout=validated_timeout, follow_redirects=False)
        if client is None
        else client
    )

    def _get(name: str, path: str) -> httpx.Response | None:
        url = f"{normalized_base}{path}"
        try:
            return active_client.get(url)
        except httpx.HTTPError as exc:
            checks.append(
                SmokeCheckResult(
                    name=name,
                    passed=False,
                    detail=_scrub_secrets(f"Request error: {type(exc).__name__}: {exc}", secrets),
                )
            )
            return None

    try:
        # 1. GET /api/health
        health_resp = _get("health", "/api/health")
        if health_resp is not None:
            payload = _safe_json(health_resp)
            ok = (
                health_resp.status_code == 200
                and payload is not None
                and payload.get("status") == "ok"
                and payload.get("database") == "ok"
            )
            detail = "Health and database ok." if ok else "Unexpected /api/health response."
            checks.append(
                SmokeCheckResult(
                    name="health",
                    passed=ok,
                    status_code=health_resp.status_code,
                    detail=detail,
                )
            )

        # 2. GET /api/config/public
        config_resp = _get("public_config", "/api/config/public")
        if config_resp is not None:
            payload = _safe_json(config_resp)
            if config_resp.status_code != 200 or payload is None:
                checks.append(
                    SmokeCheckResult(
                        name="public_config",
                        passed=False,
                        status_code=config_resp.status_code,
                        detail="Expected 200 JSON response from /api/config/public.",
                    )
                )
            else:
                email = payload.get("support_email")
                min_zoom = payload.get("network_layer_min_zoom")
                max_mb = payload.get("max_upload_mb")
                secret_keys = _find_secret_keys(payload)
                errors: list[str] = []
                if not isinstance(email, str) or not email.strip():
                    errors.append("missing support_email")
                elif strict_prod and not _is_valid_prod_email(email):
                    errors.append("support_email invalid or .local under --strict-prod")
                if isinstance(min_zoom, bool) or not isinstance(min_zoom, int):
                    errors.append("invalid network_layer_min_zoom")
                if isinstance(max_mb, bool) or not isinstance(max_mb, int):
                    errors.append("invalid max_upload_mb")
                if secret_keys:
                    errors.append(f"secret-like keys exposed: {', '.join(secret_keys)}")
                checks.append(
                    SmokeCheckResult(
                        name="public_config",
                        passed=not errors,
                        status_code=config_resp.status_code,
                        detail=(
                            "Public config verified."
                            if not errors
                            else "; ".join(errors)
                        ),
                    )
                )

        # 3. Under --strict-prod: /docs, /redoc, /openapi.json must return 404
        if strict_prod:
            for check_name, path in (
                ("docs_disabled", "/docs"),
                ("redoc_disabled", "/redoc"),
                ("openapi_disabled", "/openapi.json"),
            ):
                resp = _get(check_name, path)
                if resp is not None:
                    passed = resp.status_code == 404
                    checks.append(
                        SmokeCheckResult(
                            name=check_name,
                            passed=passed,
                            status_code=resp.status_code,
                            detail=(
                                f"{path} disabled (404)."
                                if passed
                                else f"Expected 404 for {path} under --strict-prod."
                            ),
                        )
                    )

        # 4. GET /privacy-and-terms-of-use -> 200 (SPA history fallback)
        spa_resp = _get("spa_fallback", "/privacy-and-terms-of-use")
        if spa_resp is not None:
            passed = spa_resp.status_code == 200
            checks.append(
                SmokeCheckResult(
                    name="spa_fallback",
                    passed=passed,
                    status_code=spa_resp.status_code,
                    detail=(
                        "SPA fallback route returned 200."
                        if passed
                        else "Expected 200 for /privacy-and-terms-of-use."
                    ),
                )
            )

        # 5. Authenticated login -> me -> search -> network -> logout
        if credentials is not None:
            smoke_user, smoke_pass = credentials
            csrf_headers = {
                "Origin": origin,
                _CSRF_HEADER_NAME: _CSRF_HEADER_VALUE,
            }
            login_ok = False
            session_id: str | None = None

            try:
                login_resp = active_client.post(
                    f"{normalized_base}/api/auth/login",
                    json={"username": smoke_user, "password": smoke_pass},
                    headers=csrf_headers,
                )
            except httpx.HTTPError as exc:
                checks.append(
                    SmokeCheckResult(
                        name="auth_login",
                        passed=False,
                        detail=_scrub_secrets(
                            f"Request error: {type(exc).__name__}: {exc}",
                            secrets,
                        ),
                    )
                )
            else:
                secrets.extend(_extract_set_cookie_values(login_resp))
                cookie_ok, cookie_detail = _verify_session_cookie_flags(
                    login_resp,
                    strict_prod=strict_prod,
                )
                login_payload = _safe_json(login_resp)
                if login_payload is not None and isinstance(login_payload.get("session_id"), str):
                    session_id = login_payload["session_id"]

                login_ok = login_resp.status_code == 200 and cookie_ok
                if login_resp.status_code != 200:
                    login_detail = (
                        f"Expected 200 from /api/auth/login, got {login_resp.status_code}."
                    )
                else:
                    login_detail = cookie_detail
                checks.append(
                    SmokeCheckResult(
                        name="auth_login",
                        passed=login_ok,
                        status_code=login_resp.status_code,
                        detail=login_detail,
                    )
                )

            if not login_ok:
                for skipped_name in ("auth_me", "map_search", "network_edges", "auth_logout"):
                    checks.append(
                        SmokeCheckResult(
                            name=skipped_name,
                            passed=False,
                            detail="Skipped because auth_login failed.",
                        )
                    )
            else:
                for check_name, path in (
                    ("auth_me", "/api/auth/me"),
                    ("map_search", "/api/map/search?q=Carmel&limit=1"),
                    ("network_edges", "/api/network/edges?bbox=34.9,32.5,35.1,32.7&zoom=12"),
                ):
                    resp = _get(check_name, path)
                    if resp is not None:
                        passed = resp.status_code == 200
                        checks.append(
                            SmokeCheckResult(
                                name=check_name,
                                passed=passed,
                                status_code=resp.status_code,
                                detail=(
                                    f"{path} returned 200."
                                    if passed
                                    else f"Expected 200 for {path}."
                                ),
                            )
                        )

                logout_body: dict[str, Any] = {}
                if session_id is not None:
                    logout_body["expected_session_id"] = session_id
                try:
                    logout_resp = active_client.post(
                        f"{normalized_base}/api/auth/logout",
                        json=logout_body,
                        headers=csrf_headers,
                    )
                except httpx.HTTPError as exc:
                    checks.append(
                        SmokeCheckResult(
                            name="auth_logout",
                            passed=False,
                            detail=_scrub_secrets(
                                f"Request error: {type(exc).__name__}: {exc}",
                                secrets,
                            ),
                        )
                    )
                else:
                    logout_payload = _safe_json(logout_resp)
                    logout_ok = (
                        logout_resp.status_code == 200
                        and logout_payload is not None
                        and logout_payload.get("revoked") is True
                    )
                    checks.append(
                        SmokeCheckResult(
                            name="auth_logout",
                            passed=logout_ok,
                            status_code=logout_resp.status_code,
                            detail=(
                                "Session revoked via /api/auth/logout."
                                if logout_ok
                                else "Expected 200 with revoked=true from /api/auth/logout."
                            ),
                        )
                    )
    finally:
        if owns_client:
            active_client.close()

    all_passed = all(check.passed for check in checks)
    return SmokeTestReport(
        status="ok" if all_passed else "failed",
        base_url=normalized_base,
        strict_prod=strict_prod,
        authenticated=credentials is not None,
        checks=tuple(checks),
    )


def build_cli_parser() -> argparse.ArgumentParser:
    """Build the production smoke-test CLI parser (credentials via env vars only)."""
    parser = argparse.ArgumentParser(
        prog="python -m app.ops.smoke_test",
        description="Run non-destructive AC-95 smoke checks against an OnTrack deployment.",
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="Target deployment base URL (https:// required when --strict-prod is set).",
    )
    parser.add_argument(
        "--strict-prod",
        action="store_true",
        help="Enforce HTTPS, non-.local support email, Secure cookie, and disabled OpenAPI docs.",
    )
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=10.0,
        help="HTTP request timeout in seconds (default: 10.0).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the structured JSON smoke-test report.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint reading credentials exclusively from SMOKE_USERNAME/SMOKE_PASSWORD."""
    parser = build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    username = os.environ.get("SMOKE_USERNAME")
    password = os.environ.get("SMOKE_PASSWORD")

    try:
        report = run_smoke_tests(
            args.base_url,
            strict_prod=bool(args.strict_prod),
            timeout_s=args.timeout_s,
            username=username,
            password=password,
        )
    except ValueError as exc:
        scrubbed = _scrub_secrets(str(exc), [password or ""])
        print(f"Smoke test configuration error: {scrubbed}", file=sys.stderr)
        return 1

    payload = report.to_dict()
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(payload, indent=2))
    return 0 if report.passed else 1


__all__ = [
    "SmokeCheckResult",
    "SmokeTestReport",
    "build_cli_parser",
    "main",
    "run_smoke_tests",
    "validate_base_url",
]

if __name__ == "__main__":
    raise SystemExit(main())
