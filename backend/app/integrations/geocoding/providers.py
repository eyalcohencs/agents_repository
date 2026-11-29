"""Provider-independent geocoding adapters: Fake + Nominatim, Photon, ORS Pelias (T-030).

Strictly separated from ``app.integrations.routing`` (ARCH §4.20).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from app.contracts.common import PreferredLanguage
from app.contracts.protocols import GeocodingMatch, GeocodingProvider
from app.integrations.geocoding.config import GeocodingSettings
from app.integrations.geocoding.models import (
    GeocodingProviderError,
    GeocodingProviderPayloadError,
    GeocodingProviderQuotaError,
    GeocodingProviderTimeoutError,
    ProviderCapabilities,
)

FakeMode = Literal["ok", "empty", "error", "timeout", "quota"]


def _is_valid_lat_lng(lat: float, lng: float) -> bool:
    return (
        math.isfinite(lat)
        and math.isfinite(lng)
        and -90.0 <= lat <= 90.0
        and -180.0 <= lng <= 180.0
    )


def _parse_retry_after(header_value: str | None) -> int | None:
    if not header_value:
        return None
    stripped = header_value.strip()
    if stripped.isdigit():
        parsed = int(stripped)
        return parsed if parsed >= 1 else 1
    return None


@dataclass(frozen=True, slots=True)
class _FakePlaceEntry:
    provider_place_id: str
    display_name_he: str
    display_name_en: str
    lat: float
    lng: float
    category: str
    address_he: str
    address_en: str
    aliases: tuple[str, ...]
    bbox: tuple[float, float, float, float] | None = None

    def to_match(self, lang: PreferredLanguage | None) -> GeocodingMatch:
        if lang == "en":
            display_name = self.display_name_en
            address = self.address_en
        else:
            display_name = self.display_name_he
            address = self.address_he
        return GeocodingMatch(
            provider_place_id=self.provider_place_id,
            display_name=display_name,
            lat=self.lat,
            lng=self.lng,
            category=self.category,
            address=address,
            bbox=self.bbox,
        )


_DEFAULT_ISRAEL_PLACES: tuple[_FakePlaceEntry, ...] = (
    _FakePlaceEntry(
        provider_place_id="fake:haifa-city",
        display_name_he="חיפה, ישראל",
        display_name_en="Haifa, Israel",
        lat=32.7940,
        lng=34.9896,
        category="city",
        address_he="מחוז חיפה, ישראל",
        address_en="Haifa District, Israel",
        aliases=("חיפה", "haifa", "מפרץ חיפה", "haifa bay"),
        bbox=(34.95, 32.75, 35.08, 32.85),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:mount-carmel",
        display_name_he="הר הכרמל, שמורת טבע",
        display_name_en="Mount Carmel, Nature Reserve",
        lat=32.7340,
        lng=35.0435,
        category="natural",
        address_he="הכרמל, מחוז חיפה, ישראל",
        address_en="Carmel Range, Haifa District, Israel",
        aliases=("הר הכרמל", "כרמל", "mount carmel", "carmel", "mt carmel", "יערות הכרמל"),
        bbox=(34.97, 32.64, 35.12, 32.80),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:tirat-carmel",
        display_name_he="טירת כרמל, ישראל",
        display_name_en="Tirat Carmel, Israel",
        lat=32.7602,
        lng=34.9718,
        category="town",
        address_he="מחוז חיפה, ישראל",
        address_en="Haifa District, Israel",
        aliases=("טירת כרמל", "כרמל", "tirat carmel", "carmel"),
        bbox=(34.94, 32.74, 35.00, 32.78),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:daliyat-al-karmel",
        display_name_he="דאלית אל-כרמל, ישראל",
        display_name_en="Daliyat al-Karmel, Israel",
        lat=32.6939,
        lng=35.0468,
        category="town",
        address_he="הכרמל, מחוז חיפה, ישראל",
        address_en="Carmel, Haifa District, Israel",
        aliases=("דאלית אל-כרמל", "כרמל", "daliyat al-karmel", "carmel"),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:nahal-amud",
        display_name_he="נחל עמוד, שמורת טבע",
        display_name_en="Nahal Amud, Nature Reserve",
        lat=32.9420,
        lng=35.4830,
        category="natural",
        address_he="הגליל העליון, ישראל",
        address_en="Upper Galilee, Israel",
        aliases=("נחל עמוד", "nahal amud", "amud", "גליל", "galilee"),
        bbox=(35.44, 32.87, 35.53, 33.00),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:makhtesh-ramon",
        display_name_he="מכתש רמון, מצפה רמון",
        display_name_en="Makhtesh Ramon, Mitzpe Ramon",
        lat=30.5880,
        lng=34.8100,
        category="natural",
        address_he="הנגב, מחוז הדרום, ישראל",
        address_en="Negev, Southern District, Israel",
        aliases=("מכתש רמון", "מצפה רמון", "makhtesh ramon", "ramon crater", "mitzpe ramon"),
        bbox=(34.62, 30.48, 35.05, 30.68),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:tel-aviv",
        display_name_he="תל אביב-יפו, ישראל",
        display_name_en="Tel Aviv-Yafo, Israel",
        lat=32.0853,
        lng=34.7818,
        category="city",
        address_he="מחוז תל אביב, ישראל",
        address_en="Tel Aviv District, Israel",
        aliases=("תל אביב", "תל אביב-יפו", "tel aviv", "tel-aviv", "tlv"),
        bbox=(34.74, 32.03, 34.85, 32.15),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:jerusalem",
        display_name_he="ירושלים, ישראל",
        display_name_en="Jerusalem, Israel",
        lat=31.7683,
        lng=35.2137,
        category="city",
        address_he="מחוז ירושלים, ישראל",
        address_en="Jerusalem District, Israel",
        aliases=("ירושלים", "jerusalem"),
        bbox=(35.12, 31.71, 35.27, 31.88),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:upper-galilee",
        display_name_he="הגליל העליון, ישראל",
        display_name_en="Upper Galilee, Israel",
        lat=33.0300,
        lng=35.4800,
        category="region",
        address_he="מחוז הצפון, ישראל",
        address_en="Northern District, Israel",
        aliases=("גליל", "הגליל העליון", "galilee", "upper galilee"),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:lower-galilee",
        display_name_he="הגליל התחתון, ישראל",
        display_name_en="Lower Galilee, Israel",
        lat=32.7400,
        lng=35.4100,
        category="region",
        address_he="מחוז הצפון, ישראל",
        address_en="Northern District, Israel",
        aliases=("גליל", "הגליל התחתון", "galilee", "lower galilee"),
    ),
    _FakePlaceEntry(
        provider_place_id="fake:sea-of-galilee",
        display_name_he="כנרת (ים כנרת), ישראל",
        display_name_en="Sea of Galilee (Kinneret), Israel",
        lat=32.8231,
        lng=35.5831,
        category="natural",
        address_he="מחוז הצפון, ישראל",
        address_en="Northern District, Israel",
        aliases=("כנרת", "גליל", "sea of galilee", "galilee", "kinneret"),
    ),
)


class FakeGeocodingProvider:
    """Deterministic Israel Hebrew/English geocoding provider for automated tests and POC."""

    name: str = "fake"

    def __init__(
        self,
        *,
        mode: FakeMode = "ok",
        allows_caching: bool = True,
        query_overrides: Mapping[str, Sequence[GeocodingMatch]] | None = None,
        mode_by_query: Mapping[str, FakeMode] | None = None,
        on_search: Callable[[str, PreferredLanguage | None, int], None] | None = None,
    ) -> None:
        self.mode: FakeMode = mode
        self.capabilities = ProviderCapabilities(
            allows_caching=allows_caching,
            supports_autocomplete=True,
            requires_api_key=False,
            attribution_required=False,
            terms_notes="Deterministic in-process test provider (no external terms).",
        )
        self._query_overrides: dict[str, tuple[GeocodingMatch, ...]] = {
            k.strip().casefold(): tuple(v) for k, v in (query_overrides or {}).items()
        }
        self._mode_by_query: dict[str, FakeMode] = {
            k.strip().casefold(): v for k, v in (mode_by_query or {}).items()
        }
        self._on_search = on_search
        self.call_count: int = 0
        self.calls: list[tuple[str, PreferredLanguage | None, int]] = []

    def search(
        self,
        query: str,
        *,
        lang: PreferredLanguage | None = None,
        limit: int = 5,
    ) -> Sequence[GeocodingMatch]:
        self.call_count += 1
        self.calls.append((query, lang, limit))
        if self._on_search is not None:
            self._on_search(query, lang, limit)

        key = query.strip().casefold()
        active_mode = self._mode_by_query.get(key, self.mode)
        if active_mode == "timeout":
            raise GeocodingProviderTimeoutError(
                "Simulated geocoding timeout.",
                provider=self.name,
            )
        if active_mode == "error":
            raise GeocodingProviderError(
                "Simulated geocoding upstream 503 failure.",
                provider=self.name,
                status_code=503,
            )
        if active_mode == "quota":
            raise GeocodingProviderQuotaError(
                "Simulated geocoding provider quota exceeded.",
                provider=self.name,
                status_code=429,
                retry_after_seconds=30,
            )
        if active_mode == "empty":
            return ()

        if key in self._query_overrides:
            return self._query_overrides[key][:limit]

        exact_matches: list[GeocodingMatch] = []
        partial_matches: list[GeocodingMatch] = []
        for entry in _DEFAULT_ISRAEL_PLACES:
            aliases_lower = tuple(alias.casefold() for alias in entry.aliases)
            if key in aliases_lower:
                exact_matches.append(entry.to_match(lang))
            elif any(
                key in candidate or candidate in key
                for candidate in (
                    *aliases_lower,
                    entry.display_name_he.casefold(),
                    entry.display_name_en.casefold(),
                )
            ):
                partial_matches.append(entry.to_match(lang))

        combined = exact_matches + [
            match
            for match in partial_matches
            if match.provider_place_id not in {m.provider_place_id for m in exact_matches}
        ]
        return tuple(combined[:limit])


class _BaseHttpGeocodingProvider:
    """Shared bounded-timeout HTTP request & retry foundation for live geocoding adapters."""

    name: str
    capabilities: ProviderCapabilities

    def __init__(
        self,
        *,
        base_url: str,
        timeout_s: float = 5.0,
        max_retries: int = 1,
        secrets: Sequence[str] = (),
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_s = float(timeout_s)
        self._max_retries = max(0, int(max_retries))
        self._secrets: tuple[str, ...] = tuple(s for s in secrets if s)
        self._external_client = client
        self._transport = transport

    def _request_json(
        self,
        url: str,
        *,
        params: Mapping[str, str | int],
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        attempts = self._max_retries + 1
        last_error: GeocodingProviderError | None = None

        for attempt in range(attempts):
            try:
                if self._external_client is not None:
                    response = self._external_client.get(
                        url,
                        params=dict(params),
                        headers=dict(headers) if headers else None,
                        timeout=self._timeout_s,
                    )
                else:
                    with httpx.Client(
                        timeout=httpx.Timeout(self._timeout_s),
                        transport=self._transport,
                    ) as client:
                        response = client.get(
                            url,
                            params=dict(params),
                            headers=dict(headers) if headers else None,
                        )
            except httpx.TimeoutException as exc:
                last_error = GeocodingProviderTimeoutError(
                    f"Geocoding provider {self.name!r} timed out after {self._timeout_s}s.",
                    provider=self.name,
                    secrets=self._secrets,
                )
                if attempt + 1 < attempts:
                    continue
                raise last_error from exc
            except httpx.HTTPError as exc:
                last_error = GeocodingProviderError(
                    f"Geocoding provider {self.name!r} network error: {exc}",
                    provider=self.name,
                    secrets=self._secrets,
                )
                if attempt + 1 < attempts:
                    continue
                raise last_error from exc

            if response.status_code == 429:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                raise GeocodingProviderQuotaError(
                    f"Geocoding provider {self.name!r} returned HTTP 429 quota/rate limit.",
                    provider=self.name,
                    status_code=429,
                    retry_after_seconds=retry_after,
                    secrets=self._secrets,
                )

            if response.status_code >= 500:
                last_error = GeocodingProviderError(
                    f"Geocoding provider {self.name!r} returned HTTP {response.status_code}.",
                    provider=self.name,
                    status_code=response.status_code,
                    secrets=self._secrets,
                )
                if attempt + 1 < attempts:
                    continue
                raise last_error

            if response.status_code >= 400:
                raise GeocodingProviderError(
                    f"Geocoding provider {self.name!r} rejected request with HTTP "
                    f"{response.status_code}.",
                    provider=self.name,
                    status_code=response.status_code,
                    secrets=self._secrets,
                )

            try:
                return response.json()
            except ValueError as exc:
                raise GeocodingProviderPayloadError(
                    f"Geocoding provider {self.name!r} returned invalid JSON.",
                    provider=self.name,
                    status_code=response.status_code,
                    secrets=self._secrets,
                ) from exc

        assert last_error is not None
        raise last_error


class NominatimGeocodingProvider(_BaseHttpGeocodingProvider):
    """OSM Nominatim candidate geocoding adapter (evaluated in T-030 / T-028)."""

    name: str = "nominatim"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        allows_caching=True,
        supports_autocomplete=False,
        requires_api_key=False,
        attribution_required=True,
        terms_notes=(
            "OSM Nominatim usage policy: custom User-Agent required, max 1 req/s on public "
            "instance, no as-you-type autocomplete; caching permitted to reduce server load."
        ),
    )

    def __init__(
        self,
        *,
        base_url: str = "https://nominatim.openstreetmap.org",
        user_agent: str = "OnTrackV2-GeocodingEval/1.0",
        email: str | None = None,
        timeout_s: float = 5.0,
        max_retries: int = 1,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            timeout_s=timeout_s,
            max_retries=max_retries,
            client=client,
            transport=transport,
        )
        self._user_agent = user_agent
        self._email = email

    def search(
        self,
        query: str,
        *,
        lang: PreferredLanguage | None = None,
        limit: int = 5,
    ) -> Sequence[GeocodingMatch]:
        accept_language = "en,he" if lang == "en" else "he,en"
        params: dict[str, str | int] = {
            "q": query,
            "format": "jsonv2",
            "limit": limit,
            "countrycodes": "il",
            "addressdetails": 1,
        }
        if self._email:
            params["email"] = self._email

        payload = self._request_json(
            f"{self._base_url}/search",
            params=params,
            headers={
                "User-Agent": self._user_agent,
                "Accept-Language": accept_language,
            },
        )
        if not isinstance(payload, list):
            raise GeocodingProviderPayloadError(
                "Nominatim response payload must be a JSON array.",
                provider=self.name,
            )

        matches: list[GeocodingMatch] = []
        for idx, item in enumerate(payload):
            if not isinstance(item, dict):
                continue
            try:
                lat = float(item["lat"])
                lng = float(item["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            if not _is_valid_lat_lng(lat, lng):
                continue

            display_name = str(item.get("display_name") or item.get("name") or "").strip()
            if not display_name:
                continue
            place_id = f"nominatim:{item.get('place_id', idx)}"
            category_raw = item.get("category") or item.get("type")
            category = str(category_raw) if category_raw else None

            address_str: str | None = None
            raw_addr = item.get("address")
            if isinstance(raw_addr, dict):
                parts = [
                    str(raw_addr[k])
                    for k in ("city", "town", "village", "state", "country")
                    if raw_addr.get(k)
                ]
                if parts:
                    address_str = ", ".join(parts)

            bbox: tuple[float, float, float, float] | None = None
            raw_bbox = item.get("boundingbox")
            if isinstance(raw_bbox, list) and len(raw_bbox) == 4:
                try:
                    south, north, west, east = (float(v) for v in raw_bbox)
                    if _is_valid_lat_lng(south, west) and _is_valid_lat_lng(north, east):
                        bbox = (west, south, east, north)
                except (TypeError, ValueError):
                    bbox = None

            matches.append(
                GeocodingMatch(
                    provider_place_id=place_id,
                    display_name=display_name,
                    lat=lat,
                    lng=lng,
                    category=category,
                    address=address_str,
                    bbox=bbox,
                )
            )
        return tuple(matches[:limit])


class PhotonGeocodingProvider(_BaseHttpGeocodingProvider):
    """Komoot Photon (OSM) candidate geocoding adapter (evaluated in T-030 / T-028)."""

    name: str = "photon"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        allows_caching=True,
        supports_autocomplete=True,
        requires_api_key=False,
        attribution_required=True,
        terms_notes=(
            "Komoot Photon (OSM): supports autocomplete/prefix search and caching; "
            "public fair-use instance or self-hostable."
        ),
    )

    def __init__(
        self,
        *,
        base_url: str = "https://photon.komoot.io",
        timeout_s: float = 5.0,
        max_retries: int = 1,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            timeout_s=timeout_s,
            max_retries=max_retries,
            client=client,
            transport=transport,
        )

    def search(
        self,
        query: str,
        *,
        lang: PreferredLanguage | None = None,
        limit: int = 5,
    ) -> Sequence[GeocodingMatch]:
        params: dict[str, str | int] = {
            "q": query,
            "limit": limit,
            "lat": "31.7",
            "lon": "35.2",
        }
        if lang == "en":
            params["lang"] = "en"

        payload = self._request_json(
            f"{self._base_url}/api",
            params=params,
            headers={"Accept": "application/json"},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
            raise GeocodingProviderPayloadError(
                "Photon response payload must be a GeoJSON FeatureCollection.",
                provider=self.name,
            )

        matches: list[GeocodingMatch] = []
        for idx, feature in enumerate(payload["features"]):
            if not isinstance(feature, dict):
                continue
            geom = feature.get("geometry")
            props = feature.get("properties")
            if not isinstance(geom, dict) or not isinstance(props, dict):
                continue
            coords = geom.get("coordinates")
            if not isinstance(coords, list) or len(coords) < 2:
                continue
            try:
                lng = float(coords[0])
                lat = float(coords[1])
            except (TypeError, ValueError):
                continue
            if not _is_valid_lat_lng(lat, lng):
                continue

            name_parts = [
                str(props[k]).strip()
                for k in ("name", "city", "state", "country")
                if props.get(k) and str(props[k]).strip()
            ]
            # Preserve insertion order while deduplicating identical labels.
            deduped_parts = list(dict.fromkeys(name_parts))
            display_name = ", ".join(deduped_parts)
            if not display_name:
                continue

            osm_type = str(props.get("osm_type") or "X")
            osm_id = props.get("osm_id", idx)
            place_id = f"photon:{osm_type}:{osm_id}"
            category_raw = props.get("osm_value") or props.get("osm_key") or props.get("type")
            category = str(category_raw) if category_raw else None

            addr_parts = [
                str(props[k]).strip()
                for k in ("street", "city", "state", "country")
                if props.get(k) and str(props[k]).strip()
            ]
            address = ", ".join(dict.fromkeys(addr_parts)) if addr_parts else None

            bbox: tuple[float, float, float, float] | None = None
            raw_extent = props.get("extent")
            if isinstance(raw_extent, list) and len(raw_extent) == 4:
                try:
                    west, north, east, south = (float(v) for v in raw_extent)
                    if _is_valid_lat_lng(south, west) and _is_valid_lat_lng(north, east):
                        bbox = (west, south, east, north)
                except (TypeError, ValueError):
                    bbox = None

            matches.append(
                GeocodingMatch(
                    provider_place_id=place_id,
                    display_name=display_name,
                    lat=lat,
                    lng=lng,
                    category=category,
                    address=address,
                    bbox=bbox,
                )
            )
        return tuple(matches[:limit])


class OrsPeliasGeocodingProvider(_BaseHttpGeocodingProvider):
    """OpenRouteService Pelias candidate geocoding adapter (evaluated in T-030 / T-028)."""

    name: str = "ors_pelias"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        allows_caching=False,
        supports_autocomplete=True,
        requires_api_key=True,
        attribution_required=True,
        terms_notes=(
            "OpenRouteService Pelias: API key required; response caching disabled by default "
            "pending T-028 terms/plan review."
        ),
    )

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.openrouteservice.org/geocode/search",
        timeout_s: float = 5.0,
        max_retries: int = 1,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("ORS Pelias geocoding provider requires a non-empty api_key.")
        cleaned_key = api_key.strip()
        super().__init__(
            base_url=base_url,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secrets=(cleaned_key,),
            client=client,
            transport=transport,
        )
        self._api_key = cleaned_key

    def search(
        self,
        query: str,
        *,
        lang: PreferredLanguage | None = None,
        limit: int = 5,
    ) -> Sequence[GeocodingMatch]:
        params: dict[str, str | int] = {
            "text": query,
            "size": limit,
            "boundary.country": "ISR",
        }
        headers = {
            "Authorization": self._api_key,
            "Accept": "application/json",
            "Accept-Language": "en,he" if lang == "en" else "he,en",
        }

        payload = self._request_json(
            self._base_url,
            params=params,
            headers=headers,
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
            raise GeocodingProviderPayloadError(
                "ORS Pelias response payload must be a GeoJSON FeatureCollection.",
                provider=self.name,
                secrets=self._secrets,
            )

        matches: list[GeocodingMatch] = []
        for idx, feature in enumerate(payload["features"]):
            if not isinstance(feature, dict):
                continue
            geom = feature.get("geometry")
            props = feature.get("properties")
            if not isinstance(geom, dict) or not isinstance(props, dict):
                continue
            coords = geom.get("coordinates")
            if not isinstance(coords, list) or len(coords) < 2:
                continue
            try:
                lng = float(coords[0])
                lat = float(coords[1])
            except (TypeError, ValueError):
                continue
            if not _is_valid_lat_lng(lat, lng):
                continue

            display_name = str(props.get("label") or props.get("name") or "").strip()
            if not display_name:
                continue

            place_id = f"ors_pelias:{props.get('gid') or props.get('id') or idx}"
            category_raw = props.get("layer")
            category = str(category_raw) if category_raw else None

            addr_parts = [
                str(props[k]).strip()
                for k in ("locality", "region", "country")
                if props.get(k) and str(props[k]).strip()
            ]
            address = ", ".join(dict.fromkeys(addr_parts)) if addr_parts else None

            bbox: tuple[float, float, float, float] | None = None
            raw_bbox = feature.get("bbox")
            if isinstance(raw_bbox, list) and len(raw_bbox) == 4:
                try:
                    west, south, east, north = (float(v) for v in raw_bbox)
                    if _is_valid_lat_lng(south, west) and _is_valid_lat_lng(north, east):
                        bbox = (west, south, east, north)
                except (TypeError, ValueError):
                    bbox = None

            matches.append(
                GeocodingMatch(
                    provider_place_id=place_id,
                    display_name=display_name,
                    lat=lat,
                    lng=lng,
                    category=category,
                    address=address,
                    bbox=bbox,
                )
            )
        return tuple(matches[:limit])


def build_geocoding_provider(settings: GeocodingSettings) -> GeocodingProvider:
    """Instantiate the configured geocoding provider from ``GeocodingSettings``."""
    if settings.geocoding_provider == "fake":
        return FakeGeocodingProvider()
    if settings.geocoding_provider == "nominatim":
        return NominatimGeocodingProvider(
            base_url=settings.nominatim_base_url,
            user_agent=settings.nominatim_user_agent,
            email=settings.nominatim_email,
            timeout_s=settings.geocoding_timeout_s,
            max_retries=settings.geocoding_max_retries,
        )
    if settings.geocoding_provider == "photon":
        return PhotonGeocodingProvider(
            base_url=settings.photon_base_url,
            timeout_s=settings.geocoding_timeout_s,
            max_retries=settings.geocoding_max_retries,
        )
    if settings.geocoding_provider == "ors_pelias":
        if not settings.ors_api_key:
            raise ValueError(
                "ORS_API_KEY must be set when GEOCODING_PROVIDER='ors_pelias'."
            )
        return OrsPeliasGeocodingProvider(
            api_key=settings.ors_api_key,
            base_url=settings.ors_pelias_base_url,
            timeout_s=settings.geocoding_timeout_s,
            max_retries=settings.geocoding_max_retries,
        )
    raise ValueError(f"Unsupported geocoding provider: {settings.geocoding_provider!r}")


__all__ = [
    "FakeGeocodingProvider",
    "FakeMode",
    "NominatimGeocodingProvider",
    "OrsPeliasGeocodingProvider",
    "PhotonGeocodingProvider",
    "build_geocoding_provider",
]
