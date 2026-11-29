"""Curated Israel geocoding evaluation benchmark harness for POC 4 & T-028 (T-030)."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.contracts.common import PreferredLanguage
from app.contracts.protocols import GeocodingProvider
from app.integrations.geocoding.models import (
    GeocodingProviderError,
    ProviderCapabilities,
    scrub_secrets,
)

QueryCategory = Literal[
    "hebrew_city",
    "english_city",
    "hebrew_poi",
    "english_poi",
    "ambiguous",
    "empty",
]


@dataclass(frozen=True, slots=True)
class BenchmarkQuerySpec:
    """Single curated geocoding evaluation query."""

    name: str
    query: str
    category: QueryCategory
    lang: PreferredLanguage | None = None
    expect_results: bool = True
    min_results: int = 1


DEFAULT_ISRAEL_BENCHMARK_QUERIES: tuple[BenchmarkQuerySpec, ...] = (
    BenchmarkQuerySpec(
        name="he-haifa-he-lang",
        query="חיפה",
        category="hebrew_city",
        lang="he",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="he-haifa-en-lang",
        query="חיפה",
        category="hebrew_city",
        lang="en",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="en-mount-carmel-en-lang",
        query="Mount Carmel",
        category="english_poi",
        lang="en",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="en-mount-carmel-he-lang",
        query="Mount Carmel",
        category="english_poi",
        lang="he",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="he-mount-carmel",
        query="הר הכרמל",
        category="hebrew_poi",
        lang="he",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="he-nahal-amud",
        query="נחל עמוד",
        category="hebrew_poi",
        lang="he",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="he-makhtesh-ramon",
        query="מכתש רמון",
        category="hebrew_poi",
        lang="he",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="en-tel-aviv",
        query="Tel Aviv",
        category="english_city",
        lang="en",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="he-jerusalem",
        query="ירושלים",
        category="hebrew_city",
        lang="he",
        expect_results=True,
        min_results=1,
    ),
    BenchmarkQuerySpec(
        name="ambiguous-he-carmel",
        query="כרמל",
        category="ambiguous",
        lang="he",
        expect_results=True,
        min_results=2,
    ),
    BenchmarkQuerySpec(
        name="ambiguous-en-galilee",
        query="Galilee",
        category="ambiguous",
        lang="en",
        expect_results=True,
        min_results=2,
    ),
    BenchmarkQuerySpec(
        name="empty-nonexistent",
        query="xyznonexistentisraelplace9999",
        category="empty",
        lang="en",
        expect_results=False,
        min_results=0,
    ),
)


@dataclass(frozen=True, slots=True)
class QueryBenchmarkRecord:
    """Measured outcome of running one benchmark query against one provider."""

    query_name: str
    query: str
    category: QueryCategory
    lang: PreferredLanguage | None
    provider: str
    success: bool
    expectation_met: bool
    result_count: int
    latency_ms: float
    top_display_name: str | None = None
    top_lat: float | None = None
    top_lng: float | None = None
    error_code: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_name": self.query_name,
            "query": self.query,
            "category": self.category,
            "lang": self.lang,
            "provider": self.provider,
            "success": self.success,
            "expectation_met": self.expectation_met,
            "result_count": self.result_count,
            "latency_ms": round(self.latency_ms, 3),
            "top_display_name": self.top_display_name,
            "top_lat": self.top_lat,
            "top_lng": self.top_lng,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }


@dataclass(frozen=True, slots=True)
class ProviderBenchmarkSummary:
    """Aggregated evaluation metrics and capability matrix for a single provider."""

    provider: str
    capabilities: dict[str, object]
    total_queries: int
    succeeded_queries: int
    failed_queries: int
    expectation_passed: int
    hit_rate: float
    hebrew_hit_rate: float
    english_hit_rate: float
    poi_hit_rate: float
    ambiguous_hit_rate: float
    empty_accuracy: float
    p50_latency_ms: float
    p95_latency_ms: float
    mean_latency_ms: float
    records: tuple[QueryBenchmarkRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "capabilities": self.capabilities,
            "total_queries": self.total_queries,
            "succeeded_queries": self.succeeded_queries,
            "failed_queries": self.failed_queries,
            "expectation_passed": self.expectation_passed,
            "hit_rate": round(self.hit_rate, 4),
            "hebrew_hit_rate": round(self.hebrew_hit_rate, 4),
            "english_hit_rate": round(self.english_hit_rate, 4),
            "poi_hit_rate": round(self.poi_hit_rate, 4),
            "ambiguous_hit_rate": round(self.ambiguous_hit_rate, 4),
            "empty_accuracy": round(self.empty_accuracy, 4),
            "p50_latency_ms": round(self.p50_latency_ms, 3),
            "p95_latency_ms": round(self.p95_latency_ms, 3),
            "mean_latency_ms": round(self.mean_latency_ms, 3),
            "records": [r.to_dict() for r in self.records],
        }


def compute_percentiles(values: Sequence[float]) -> tuple[float, float, float]:
    """Compute ``(p50, p95, mean)`` for a sequence of latency measurements."""
    if not values:
        return 0.0, 0.0, 0.0
    ordered = sorted(values)
    n = len(ordered)

    def _percentile(p: float) -> float:
        if n == 1:
            return ordered[0]
        rank = (p / 100.0) * (n - 1)
        lower = math.floor(rank)
        upper = math.ceil(rank)
        if lower == upper:
            return ordered[lower]
        weight = rank - lower
        return ordered[lower] * (1.0 - weight) + ordered[upper] * weight

    mean = sum(ordered) / n
    return _percentile(50.0), _percentile(95.0), mean


def _rate(records: Sequence[QueryBenchmarkRecord]) -> float:
    if not records:
        return 0.0
    return sum(1 for r in records if r.expectation_met) / len(records)


def _extract_capabilities_dict(provider: GeocodingProvider) -> dict[str, object]:
    caps = getattr(provider, "capabilities", None)
    if isinstance(caps, ProviderCapabilities):
        return caps.to_dict()
    return {
        "allows_caching": False,
        "supports_autocomplete": False,
        "requires_api_key": False,
        "attribution_required": True,
        "terms_notes": "Provider capabilities not declared (caching conservatively disabled).",
    }


def load_benchmark_queries(path: Path) -> tuple[BenchmarkQuerySpec, ...]:
    """Load custom evaluation queries from JSON (list or ``{'queries': [...]}``)."""
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("queries"), list):
        items = raw["queries"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("Queries JSON must be a list or an object with a 'queries' list.")

    valid_categories: set[str] = {
        "hebrew_city",
        "english_city",
        "hebrew_poi",
        "english_poi",
        "ambiguous",
        "empty",
    }
    specs: list[BenchmarkQuerySpec] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Query spec at index {idx} must be a JSON object.")
        query = str(item.get("query") or "").strip()
        if not query:
            raise ValueError(f"Query spec at index {idx} must include a non-empty 'query'.")
        name = str(item.get("name") or f"query-{idx}")
        raw_cat = str(item.get("category") or "english_city")
        if raw_cat not in valid_categories:
            raise ValueError(f"Invalid category {raw_cat!r} in query spec {name!r}.")
        category: QueryCategory = raw_cat  # type: ignore[assignment]
        raw_lang = item.get("lang")
        lang: PreferredLanguage | None
        if raw_lang is None:
            lang = None
        elif raw_lang in ("he", "en"):
            lang = raw_lang
        else:
            raise ValueError(f"Invalid lang {raw_lang!r} in query spec {name!r}.")
        expect_results = bool(item.get("expect_results", category != "empty"))
        min_results = int(item.get("min_results", 1 if expect_results else 0))
        specs.append(
            BenchmarkQuerySpec(
                name=name,
                query=query,
                category=category,
                lang=lang,
                expect_results=expect_results,
                min_results=min_results,
            )
        )
    return tuple(specs)


def run_geocoding_benchmark(
    providers: Sequence[GeocodingProvider],
    queries: Sequence[BenchmarkQuerySpec] = DEFAULT_ISRAEL_BENCHMARK_QUERIES,
    *,
    limit: int = 5,
    secrets: Sequence[str] = (),
) -> tuple[ProviderBenchmarkSummary, ...]:
    """Evaluate one or more ``GeocodingProvider`` instances across Israel benchmark queries."""
    summaries: list[ProviderBenchmarkSummary] = []

    for provider in providers:
        records: list[QueryBenchmarkRecord] = []
        latencies_ms: list[float] = []

        for spec in queries:
            started = time.perf_counter()
            try:
                matches = provider.search(spec.query, lang=spec.lang, limit=limit)
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                latencies_ms.append(elapsed_ms)
                count = len(matches)
                expectation_met = (
                    count >= spec.min_results if spec.expect_results else count == 0
                )
                top = matches[0] if matches else None
                records.append(
                    QueryBenchmarkRecord(
                        query_name=spec.name,
                        query=spec.query,
                        category=spec.category,
                        lang=spec.lang,
                        provider=provider.name,
                        success=True,
                        expectation_met=expectation_met,
                        result_count=count,
                        latency_ms=elapsed_ms,
                        top_display_name=top.display_name if top else None,
                        top_lat=top.lat if top else None,
                        top_lng=top.lng if top else None,
                    )
                )
            except GeocodingProviderError as exc:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                latencies_ms.append(elapsed_ms)
                records.append(
                    QueryBenchmarkRecord(
                        query_name=spec.name,
                        query=spec.query,
                        category=spec.category,
                        lang=spec.lang,
                        provider=provider.name,
                        success=False,
                        expectation_met=False,
                        result_count=0,
                        latency_ms=elapsed_ms,
                        error_code=exc.error_code.value,
                        error_message=scrub_secrets(str(exc), secrets),
                    )
                )
            except Exception as exc:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                latencies_ms.append(elapsed_ms)
                records.append(
                    QueryBenchmarkRecord(
                        query_name=spec.name,
                        query=spec.query,
                        category=spec.category,
                        lang=spec.lang,
                        provider=provider.name,
                        success=False,
                        expectation_met=False,
                        result_count=0,
                        latency_ms=elapsed_ms,
                        error_code="UNEXPECTED_ERROR",
                        error_message=scrub_secrets(str(exc), secrets),
                    )
                )

        p50, p95, mean = compute_percentiles(latencies_ms)
        positive_records = [r for r in records if r.category != "empty"]
        hebrew_records = [r for r in records if r.category in ("hebrew_city", "hebrew_poi")]
        english_records = [r for r in records if r.category in ("english_city", "english_poi")]
        poi_records = [r for r in records if r.category in ("hebrew_poi", "english_poi")]
        ambiguous_records = [r for r in records if r.category == "ambiguous"]
        empty_records = [r for r in records if r.category == "empty"]

        summaries.append(
            ProviderBenchmarkSummary(
                provider=provider.name,
                capabilities=_extract_capabilities_dict(provider),
                total_queries=len(records),
                succeeded_queries=sum(1 for r in records if r.success),
                failed_queries=sum(1 for r in records if not r.success),
                expectation_passed=sum(1 for r in records if r.expectation_met),
                hit_rate=_rate(positive_records),
                hebrew_hit_rate=_rate(hebrew_records),
                english_hit_rate=_rate(english_records),
                poi_hit_rate=_rate(poi_records),
                ambiguous_hit_rate=_rate(ambiguous_records),
                empty_accuracy=_rate(empty_records),
                p50_latency_ms=p50,
                p95_latency_ms=p95,
                mean_latency_ms=mean,
                records=tuple(records),
            )
        )

    return tuple(summaries)


__all__ = [
    "BenchmarkQuerySpec",
    "DEFAULT_ISRAEL_BENCHMARK_QUERIES",
    "ProviderBenchmarkSummary",
    "QueryBenchmarkRecord",
    "QueryCategory",
    "compute_percentiles",
    "load_benchmark_queries",
    "run_geocoding_benchmark",
]
