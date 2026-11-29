"""Unit tests for map search query validation, cache eviction, and error mapping (T-030)."""

from __future__ import annotations

import pytest

from app.contracts.common import ErrorCode
from app.contracts.protocols import GeocodingMatch
from app.contracts.schemas import LocationSearchResultSchema
from app.core.errors import AppError
from app.integrations.geocoding import FakeGeocodingProvider, GeocodingSettings
from app.search import SearchCache, SearchService, normalize_and_validate_query


@pytest.mark.parametrize(
    "bad_query",
    [
        "",
        "   ",
        "Haifa\x00",
        "Mount\nCarmel",
        "Tel\rAviv",
        "Tab\tQuery",
        "Escape\x1bSeq",
        "a" * 201,
    ],
)
def test_normalize_and_validate_query_rejects_blank_control_chars_and_overflow(
    bad_query: str,
) -> None:
    with pytest.raises(AppError) as exc_info:
        normalize_and_validate_query(bad_query)
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == ErrorCode.VALIDATION_ERROR.value


def test_normalize_and_validate_query_accepts_hebrew_and_english_with_trimming() -> None:
    assert normalize_and_validate_query("  חיפה  ") == "חיפה"
    assert normalize_and_validate_query(" Mount Carmel ") == "Mount Carmel"
    assert normalize_and_validate_query("a" * 200) == "a" * 200


def test_search_cache_enforces_max_entries_lru_eviction() -> None:
    now = 10.0
    cache = SearchCache(clock=lambda: now)
    sample = (
        LocationSearchResultSchema(
            place_id="p1",
            display_name="Haifa",
            lat=32.79,
            lng=34.99,
        ),
    )

    cache.set(("fake", "a", "he", 5), sample, ttl_seconds=60, max_entries=2)
    cache.set(("fake", "b", "he", 5), sample, ttl_seconds=60, max_entries=2)
    # Touch 'a' so 'b' becomes least-recently used.
    assert cache.get(("fake", "a", "he", 5)) == sample
    cache.set(("fake", "c", "he", 5), sample, ttl_seconds=60, max_entries=2)

    assert cache.size == 2
    assert cache.get(("fake", "a", "he", 5)) == sample
    assert cache.get(("fake", "b", "he", 5)) is None
    assert cache.get(("fake", "c", "he", 5)) == sample


def test_search_service_maps_place_id_omits_bbox_and_translates_provider_errors() -> None:
    fake = FakeGeocodingProvider(
        query_overrides={
            "custom": (
                GeocodingMatch(
                    provider_place_id="prov:42",
                    display_name="Custom POI",
                    lat=32.5,
                    lng=35.1,
                    category="natural",
                    address="Galilee, Israel",
                    bbox=(35.0, 32.4, 35.2, 32.6),
                ),
            )
        }
    )
    service = SearchService(
        provider=fake,
        settings=GeocodingSettings(_env_file=None),  # type: ignore[call-arg]
    )
    resp = service.search("custom", lang="en", limit=5)
    assert resp.query == "custom"
    assert len(resp.results) == 1
    dumped = resp.model_dump()
    assert dumped["results"][0]["place_id"] == "prov:42"
    assert "bbox" not in dumped["results"][0]

    # Provider error -> 503 GEOCODING_PROVIDER_ERROR
    err_svc = SearchService(
        provider=FakeGeocodingProvider(mode="error"),
        settings=GeocodingSettings(_env_file=None),  # type: ignore[call-arg]
    )
    with pytest.raises(AppError) as err_exc:
        err_svc.search("Haifa")
    assert err_exc.value.status_code == 503
    assert err_exc.value.code == ErrorCode.GEOCODING_PROVIDER_ERROR.value

    # Provider quota -> 429 GEOCODING_PROVIDER_QUOTA with retry_after_seconds details
    quota_svc = SearchService(
        provider=FakeGeocodingProvider(mode="quota"),
        settings=GeocodingSettings(_env_file=None),  # type: ignore[call-arg]
    )
    with pytest.raises(AppError) as quota_exc:
        quota_svc.search("Haifa")
    assert quota_exc.value.status_code == 429
    assert quota_exc.value.code == ErrorCode.GEOCODING_PROVIDER_QUOTA.value
    assert quota_exc.value.details == {"retry_after_seconds": 30}


def test_search_service_never_caches_errors_or_undeclared_capabilities() -> None:
    from collections.abc import Sequence

    import httpx

    from app.contracts.common import PreferredLanguage
    from app.integrations.geocoding import OrsPeliasGeocodingProvider

    # 1. Bare duck-typed GeocodingProvider with no capabilities attribute -> NEVER cached.
    class _BareProvider:
        name = "bare"

        def __init__(self) -> None:
            self.calls = 0

        def search(
            self,
            query: str,
            *,
            lang: PreferredLanguage | None = None,
            limit: int = 5,
        ) -> Sequence[GeocodingMatch]:
            del query, lang, limit
            self.calls += 1
            return (
                GeocodingMatch(
                    provider_place_id="bare:1",
                    display_name="Haifa",
                    lat=32.79,
                    lng=34.99,
                ),
            )

    bare = _BareProvider()
    cache_enabled = GeocodingSettings(
        _env_file=None,  # type: ignore[call-arg]
        geocoding_cache_enabled=True,
        geocoding_cache_ttl_s=300,
    )
    bare_svc = SearchService(provider=bare, settings=cache_enabled, cache=SearchCache())
    bare_svc.search("Haifa")
    bare_svc.search("Haifa")
    assert bare.calls == 2

    # 2. OrsPeliasGeocodingProvider (allows_caching=False) -> NEVER cached even when enabled.
    ors_calls = 0

    def _ors_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal ors_calls
        ors_calls += 1
        return httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [34.9896, 32.794]},
                        "properties": {"gid": "g1", "label": "Haifa, Israel"},
                    }
                ],
            },
        )

    ors_provider = OrsPeliasGeocodingProvider(
        api_key="test-ors-key",
        transport=httpx.MockTransport(_ors_handler),
    )
    ors_svc = SearchService(provider=ors_provider, settings=cache_enabled, cache=SearchCache())
    ors_svc.search("Haifa")
    ors_svc.search("Haifa")
    assert ors_calls == 2

    # 3. Provider errors are NEVER cached: recovery succeeds on the next call.
    flaky = FakeGeocodingProvider(mode="error", allows_caching=True)
    flaky_svc = SearchService(provider=flaky, settings=cache_enabled, cache=SearchCache())
    with pytest.raises(AppError) as err_exc:
        flaky_svc.search("חיפה")
    assert err_exc.value.status_code == 503
    flaky.mode = "ok"
    recovered = flaky_svc.search("חיפה")
    assert len(recovered.results) >= 1
    assert flaky.call_count == 2


def test_search_service_rejects_invalid_limit_and_bool_settings() -> None:
    from pydantic import ValidationError

    svc = SearchService(
        provider=FakeGeocodingProvider(),
        settings=GeocodingSettings(_env_file=None),  # type: ignore[call-arg]
    )
    for bad_limit in (0, -1, 21, True):
        with pytest.raises(AppError) as exc_info:
            svc.search("Haifa", limit=bad_limit)  # type: ignore[arg-type]
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == ErrorCode.VALIDATION_ERROR.value

    with pytest.raises(ValidationError):
        GeocodingSettings(_env_file=None, geocoding_timeout_s=True)  # type: ignore[call-arg,arg-type]
