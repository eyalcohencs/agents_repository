"""POC 4 evaluation tests for provider-independent geocoding & benchmark CLI (T-030)."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path

import httpx
import pytest

from app.contracts.protocols import GeocodingMatch, GeocodingProvider
from app.integrations.geocoding import (
    DEFAULT_ISRAEL_BENCHMARK_QUERIES,
    FakeGeocodingProvider,
    GeocodingProviderError,
    GeocodingProviderPayloadError,
    GeocodingProviderQuotaError,
    GeocodingProviderTimeoutError,
    GeocodingSettings,
    NominatimGeocodingProvider,
    OrsPeliasGeocodingProvider,
    PhotonGeocodingProvider,
    build_geocoding_provider,
    run_geocoding_benchmark,
)
from app.integrations.geocoding.cli import main as cli_main
from app.search.service import SearchCache, SearchService

BACKEND_DIR = Path(__file__).resolve().parents[2]


def test_geocoding_is_strictly_separated_from_routing() -> None:
    """Ensure zero imports from app.integrations.routing exist in geocoding or search packages."""
    for pkg_dir in (
        BACKEND_DIR / "app" / "integrations" / "geocoding",
        BACKEND_DIR / "app" / "search",
    ):
        for py_file in pkg_dir.glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("app.integrations.routing")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith("app.integrations.routing")


def test_geocoding_settings_defaults_do_not_hardcode_live_provider() -> None:
    settings = GeocodingSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.geocoding_provider == "fake"
    assert settings.geocoding_cache_enabled is False
    assert settings.geocoding_timeout_s == 5.0
    assert settings.geocoding_max_retries == 1
    provider = build_geocoding_provider(settings)
    assert isinstance(provider, FakeGeocodingProvider)
    assert isinstance(provider, GeocodingProvider)


def test_all_providers_satisfy_geocoding_protocol() -> None:
    providers: list[object] = [
        FakeGeocodingProvider(),
        NominatimGeocodingProvider(),
        PhotonGeocodingProvider(),
        OrsPeliasGeocodingProvider(api_key="test-key"),
    ]
    for provider in providers:
        assert isinstance(provider, GeocodingProvider)


def test_fake_provider_hebrew_english_poi_ambiguous_empty_and_errors() -> None:
    fake = FakeGeocodingProvider()

    # Cross-language: Hebrew query works with lang='en' and English query works with lang='he'.
    haifa_he = fake.search("חיפה", lang="he", limit=5)
    haifa_en = fake.search("חיפה", lang="en", limit=5)
    assert len(haifa_he) >= 1
    assert len(haifa_en) >= 1
    assert haifa_he[0].provider_place_id == "fake:haifa-city"
    assert haifa_en[0].provider_place_id == "fake:haifa-city"

    carmel_en_with_he = fake.search("Mount Carmel", lang="he", limit=5)
    assert len(carmel_en_with_he) >= 1
    assert carmel_en_with_he[0].provider_place_id == "fake:mount-carmel"

    # Natural POIs
    assert fake.search("נחל עמוד", lang="he", limit=5)[0].provider_place_id == "fake:nahal-amud"
    ramon = fake.search("מכתש רמון", lang="he", limit=5)
    assert ramon[0].provider_place_id == "fake:makhtesh-ramon"

    # Ambiguous multi-matches
    ambiguous_carmel = fake.search("כרמל", lang="he", limit=5)
    assert len(ambiguous_carmel) >= 3
    ambiguous_galilee = fake.search("Galilee", lang="en", limit=5)
    assert len(ambiguous_galilee) >= 3

    # Empty result
    assert fake.search("nonexistent-place-xyz", lang="en", limit=5) == ()

    # Injectable error / timeout / quota modes
    with pytest.raises(GeocodingProviderError):
        FakeGeocodingProvider(mode="error").search("Haifa")
    with pytest.raises(GeocodingProviderTimeoutError):
        FakeGeocodingProvider(mode="timeout").search("Haifa")
    with pytest.raises(GeocodingProviderQuotaError):
        FakeGeocodingProvider(mode="quota").search("Haifa")
    assert FakeGeocodingProvider(mode="empty").search("Haifa") == ()


def test_nominatim_adapter_parsing_retry_quota_and_errors() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="temporary overload")
        return httpx.Response(
            200,
            json=[
                {
                    "place_id": 12345,
                    "display_name": "חיפה, מחוז חיפה, ישראל",
                    "lat": "32.7940",
                    "lon": "34.9896",
                    "category": "place",
                    "type": "city",
                    "address": {"city": "חיפה", "state": "מחוז חיפה", "country": "ישראל"},
                    "boundingbox": ["32.75", "32.85", "34.95", "35.08"],
                }
            ],
        )

    provider = NominatimGeocodingProvider(
        user_agent="OnTrackTest/1.0",
        max_retries=1,
        transport=httpx.MockTransport(handler),
    )
    assert provider.capabilities.allows_caching is True
    assert provider.capabilities.supports_autocomplete is False

    results = provider.search("חיפה", lang="he", limit=5)
    assert len(calls) == 2  # Retried once after 503
    assert calls[0].headers["User-Agent"] == "OnTrackTest/1.0"
    assert calls[0].headers["Accept-Language"] == "he,en"
    assert calls[0].url.params["countrycodes"] == "il"
    assert len(results) == 1
    assert results[0] == GeocodingMatch(
        provider_place_id="nominatim:12345",
        display_name="חיפה, מחוז חיפה, ישראל",
        lat=32.794,
        lng=34.9896,
        category="place",
        address="חיפה, מחוז חיפה, ישראל",
        bbox=(34.95, 32.75, 35.08, 32.85),
    )

    # HTTP 429 must NOT retry and must raise GeocodingProviderQuotaError with Retry-After.
    quota_calls = 0

    def quota_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal quota_calls
        quota_calls += 1
        return httpx.Response(429, headers={"Retry-After": "45"})

    quota_provider = NominatimGeocodingProvider(
        max_retries=2,
        transport=httpx.MockTransport(quota_handler),
    )
    with pytest.raises(GeocodingProviderQuotaError) as exc_info:
        quota_provider.search("Haifa")
    assert quota_calls == 1
    assert exc_info.value.retry_after_seconds == 45

    # Invalid JSON payload raises GeocodingProviderPayloadError.
    bad_json_provider = NominatimGeocodingProvider(
        max_retries=0,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="not-json")),
    )
    with pytest.raises(GeocodingProviderPayloadError):
        bad_json_provider.search("Haifa")

    # Timeout raises GeocodingProviderTimeoutError.
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    timeout_provider = NominatimGeocodingProvider(
        max_retries=0,
        transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(GeocodingProviderTimeoutError):
        timeout_provider.search("Haifa")


def test_photon_adapter_geojson_parsing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api")
        assert request.url.params["q"] == "Mount Carmel"
        assert request.url.params["lang"] == "en"
        return httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [35.0435, 32.7340]},
                        "properties": {
                            "osm_type": "W",
                            "osm_id": 98765,
                            "name": "Mount Carmel",
                            "state": "Haifa District",
                            "country": "Israel",
                            "osm_value": "peak",
                            "extent": [34.97, 32.80, 35.12, 32.64],
                        },
                    }
                ],
            },
        )

    provider = PhotonGeocodingProvider(transport=httpx.MockTransport(handler))
    assert provider.capabilities.allows_caching is True
    assert provider.capabilities.supports_autocomplete is True

    results = provider.search("Mount Carmel", lang="en", limit=3)
    assert len(results) == 1
    assert results[0].provider_place_id == "photon:W:98765"
    assert results[0].lat == 32.734
    assert results[0].lng == 35.0435
    assert results[0].category == "peak"
    assert results[0].bbox == (34.97, 32.64, 35.12, 32.80)


def test_ors_pelias_adapter_parsing_header_auth_and_secret_scrubbing() -> None:
    secret_key = "ors-super-secret-api-key-999"

    def handler(request: httpx.Request) -> httpx.Response:
        # API key must be in Authorization header, NEVER in query params.
        assert request.headers["Authorization"] == secret_key
        assert secret_key not in str(request.url)
        assert request.url.params["boundary.country"] == "ISR"
        return httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [34.81, 30.588]},
                        "bbox": [34.62, 30.48, 35.05, 30.68],
                        "properties": {
                            "gid": "whosonfirst:locality:1",
                            "label": "Makhtesh Ramon, Israel",
                            "layer": "natural",
                            "locality": "Mitzpe Ramon",
                            "region": "Southern District",
                            "country": "Israel",
                        },
                    }
                ],
            },
        )

    provider = OrsPeliasGeocodingProvider(
        api_key=secret_key,
        transport=httpx.MockTransport(handler),
    )
    assert provider.capabilities.allows_caching is False
    assert provider.capabilities.requires_api_key is True

    results = provider.search("Makhtesh Ramon", lang="en", limit=5)
    assert len(results) == 1
    assert results[0].provider_place_id == "ors_pelias:whosonfirst:locality:1"
    assert results[0].lat == 30.588
    assert results[0].lng == 34.81

    # Verify secret is scrubbed even if underlying transport error message echoes it.
    def leaky_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Failed calling upstream with {secret_key}", request=request)

    leaky_provider = OrsPeliasGeocodingProvider(
        api_key=secret_key,
        max_retries=0,
        transport=httpx.MockTransport(leaky_error_handler),
    )
    with pytest.raises(GeocodingProviderError) as exc_info:
        leaky_provider.search("Haifa")
    assert secret_key not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)


def test_search_service_caching_requires_both_setting_and_provider_capability() -> None:
    now = 100.0
    cache = SearchCache(clock=lambda: now)

    # Case 1: Both setting=True and allows_caching=True -> cache hit on 2nd call, expires after TTL.
    fake_cacheable = FakeGeocodingProvider(allows_caching=True)
    svc_cached = SearchService(
        provider=fake_cacheable,
        settings=GeocodingSettings(
            _env_file=None,  # type: ignore[call-arg]
            geocoding_cache_enabled=True,
            geocoding_cache_ttl_s=60,
        ),
        cache=cache,
    )
    r1 = svc_cached.search("חיפה", lang="he", limit=5)
    r2 = svc_cached.search("  חיפה  ", lang="he", limit=5)
    assert fake_cacheable.call_count == 1
    assert r1 == r2

    # Advance past TTL -> cache miss.
    now = 161.0
    svc_cached.search("חיפה", lang="he", limit=5)
    assert fake_cacheable.call_count == 2

    # Case 2: setting=True but provider.capabilities.allows_caching=False -> NEVER cached.
    fake_uncacheable = FakeGeocodingProvider(allows_caching=False)
    svc_blocked = SearchService(
        provider=fake_uncacheable,
        settings=GeocodingSettings(
            _env_file=None,  # type: ignore[call-arg]
            geocoding_cache_enabled=True,
            geocoding_cache_ttl_s=300,
        ),
        cache=SearchCache(),
    )
    svc_blocked.search("Mount Carmel", lang="en", limit=5)
    svc_blocked.search("Mount Carmel", lang="en", limit=5)
    assert fake_uncacheable.call_count == 2

    # Case 3: setting=False and allows_caching=True -> NEVER cached.
    fake_disabled = FakeGeocodingProvider(allows_caching=True)
    svc_disabled = SearchService(
        provider=fake_disabled,
        settings=GeocodingSettings(
            _env_file=None,  # type: ignore[call-arg]
            geocoding_cache_enabled=False,
        ),
        cache=SearchCache(),
    )
    svc_disabled.search("Haifa", lang="en", limit=5)
    svc_disabled.search("Haifa", lang="en", limit=5)
    assert fake_disabled.call_count == 2


def test_benchmark_harness_and_cli_json_report(tmp_path: Path) -> None:
    summaries = run_geocoding_benchmark(
        [FakeGeocodingProvider()],
        DEFAULT_ISRAEL_BENCHMARK_QUERIES,
        limit=5,
    )
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.provider == "fake"
    assert summary.total_queries == len(DEFAULT_ISRAEL_BENCHMARK_QUERIES)
    assert summary.succeeded_queries == summary.total_queries
    assert summary.failed_queries == 0
    assert summary.hit_rate == 1.0
    assert summary.hebrew_hit_rate == 1.0
    assert summary.english_hit_rate == 1.0
    assert summary.poi_hit_rate == 1.0
    assert summary.ambiguous_hit_rate == 1.0
    assert summary.empty_accuracy == 1.0
    assert summary.p95_latency_ms >= summary.p50_latency_ms >= 0.0

    output_file = tmp_path / "poc4_eval.json"
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = cli_main(
        ["--providers", "fake", "--json", "--output", str(output_file)],
        stdout=out_buf,
        stderr=err_buf,
        settings=GeocodingSettings(_env_file=None, ors_api_key="secret-should-never-appear"),  # type: ignore[call-arg]
    )
    assert code == 0
    assert err_buf.getvalue() == ""
    assert "secret-should-never-appear" not in out_buf.getvalue()

    report = json.loads(out_buf.getvalue())
    assert report["query_count"] == len(DEFAULT_ISRAEL_BENCHMARK_QUERIES)
    assert len(report["providers"]) == 1
    p = report["providers"][0]
    assert p["provider"] == "fake"
    assert p["hit_rate"] == 1.0
    assert "allows_caching" in p["capabilities"]
    assert "terms_notes" in p["capabilities"]
    assert output_file.is_file()
    assert json.loads(output_file.read_text(encoding="utf-8")) == report


def test_cli_text_mode_invalid_args_and_nominatim_no_retry_on_400() -> None:
    # Text report mode succeeds and includes coverage/latency/capabilities/terms.
    text_out, text_err = io.StringIO(), io.StringIO()
    code = cli_main(
        ["--providers", "fake"],
        stdout=text_out,
        stderr=text_err,
        settings=GeocodingSettings(_env_file=None, ors_api_key="top-secret-ors-key"),  # type: ignore[call-arg]
    )
    assert code == 0
    assert text_err.getvalue() == ""
    assert "Provider: fake" in text_out.getvalue()
    assert "allows_caching=True" in text_out.getvalue()
    assert "top-secret-ors-key" not in text_out.getvalue()

    # Invalid provider & invalid limit exit non-zero cleanly.
    for bad_argv in (
        ["--providers", "unknown_provider"],
        ["--providers", "fake", "--limit", "0"],
        ["--providers", "fake", "--limit", "25"],
        ["--providers", "ors_pelias"],  # missing ors_api_key
    ):
        o_buf, e_buf = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                bad_argv,
                stdout=o_buf,
                stderr=e_buf,
                settings=GeocodingSettings(_env_file=None, ors_api_key=None),  # type: ignore[call-arg]
            )
            == 1
        )
        assert "Error:" in e_buf.getvalue()

    # HTTP 400 client error must NOT retry even with max_retries=2.
    bad_req_calls = 0

    def _bad_req_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal bad_req_calls
        bad_req_calls += 1
        return httpx.Response(400, text="bad query")

    provider = NominatimGeocodingProvider(
        max_retries=2,
        transport=httpx.MockTransport(_bad_req_handler),
    )
    with pytest.raises(GeocodingProviderError) as exc_info:
        provider.search("Haifa")
    assert bad_req_calls == 1
    assert exc_info.value.status_code == 400
