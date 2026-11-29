"""Candidate geocoding provider evaluation CLI for POC 4 & T-028 (T-030)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from app.contracts.protocols import GeocodingProvider
from app.integrations.geocoding.benchmark import (
    DEFAULT_ISRAEL_BENCHMARK_QUERIES,
    ProviderBenchmarkSummary,
    load_benchmark_queries,
    run_geocoding_benchmark,
)
from app.integrations.geocoding.config import GeocodingSettings
from app.integrations.geocoding.models import scrub_secrets
from app.integrations.geocoding.providers import (
    FakeGeocodingProvider,
    NominatimGeocodingProvider,
    OrsPeliasGeocodingProvider,
    PhotonGeocodingProvider,
)


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for ``python -m app.integrations.geocoding.cli``."""
    parser = argparse.ArgumentParser(
        prog="python -m app.integrations.geocoding.cli",
        description=(
            "Evaluate candidate geocoding providers on curated Israel Hebrew/English/POI "
            "queries (T-030 / T-028)."
        ),
    )
    parser.add_argument(
        "--providers",
        default="fake",
        help=(
            "Comma-separated providers to benchmark: fake, nominatim, photon, ors_pelias "
            "(default: fake)."
        ),
    )
    parser.add_argument(
        "--queries",
        type=Path,
        default=None,
        help="Optional JSON file overriding the default Israel benchmark query suite.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Maximum results requested per query (1..20, default: 5).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Optional per-request timeout in seconds (overrides GeocodingSettings).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional file path to write the full JSON evaluation report.",
    )
    return parser


def _build_requested_providers(
    names: Sequence[str],
    settings: GeocodingSettings,
    *,
    timeout_override: float | None = None,
) -> list[GeocodingProvider]:
    timeout_s = timeout_override if timeout_override is not None else settings.geocoding_timeout_s
    providers: list[GeocodingProvider] = []
    for raw_name in names:
        name = raw_name.strip().lower()
        if not name:
            continue
        if name == "fake":
            providers.append(FakeGeocodingProvider())
        elif name == "nominatim":
            providers.append(
                NominatimGeocodingProvider(
                    base_url=settings.nominatim_base_url,
                    user_agent=settings.nominatim_user_agent,
                    email=settings.nominatim_email,
                    timeout_s=timeout_s,
                    max_retries=settings.geocoding_max_retries,
                )
            )
        elif name == "photon":
            providers.append(
                PhotonGeocodingProvider(
                    base_url=settings.photon_base_url,
                    timeout_s=timeout_s,
                    max_retries=settings.geocoding_max_retries,
                )
            )
        elif name == "ors_pelias":
            if not settings.ors_api_key:
                raise ValueError(
                    "ORS_API_KEY environment variable is required to benchmark 'ors_pelias'."
                )
            providers.append(
                OrsPeliasGeocodingProvider(
                    api_key=settings.ors_api_key,
                    base_url=settings.ors_pelias_base_url,
                    timeout_s=timeout_s,
                    max_retries=settings.geocoding_max_retries,
                )
            )
        else:
            raise ValueError(
                f"Unknown geocoding provider {name!r}; choose from fake, nominatim, photon, "
                "ors_pelias."
            )
    if not providers:
        raise ValueError("At least one provider must be specified.")
    return providers


def _format_text_report(summaries: Sequence[ProviderBenchmarkSummary]) -> str:
    lines: list[str] = ["Geocoding Provider Evaluation Report (Israel Hebrew/English/POI Suite)"]
    for summary in summaries:
        caps = summary.capabilities
        lines.extend(
            [
                f"\nProvider: {summary.provider}",
                (
                    f"  Queries: {summary.succeeded_queries}/{summary.total_queries} succeeded, "
                    f"{summary.expectation_passed}/{summary.total_queries} expectations met"
                ),
                (
                    f"  Coverage: hit_rate={summary.hit_rate:.2%}, "
                    f"hebrew={summary.hebrew_hit_rate:.2%}, "
                    f"english={summary.english_hit_rate:.2%}, "
                    f"poi={summary.poi_hit_rate:.2%}, "
                    f"ambiguous={summary.ambiguous_hit_rate:.2%}, "
                    f"empty={summary.empty_accuracy:.2%}"
                ),
                (
                    f"  Latency (ms): p50={summary.p50_latency_ms:.2f}, "
                    f"p95={summary.p95_latency_ms:.2f}, "
                    f"mean={summary.mean_latency_ms:.2f}"
                ),
                (
                    f"  Capabilities: allows_caching={caps['allows_caching']}, "
                    f"autocomplete={caps['supports_autocomplete']}, "
                    f"requires_api_key={caps['requires_api_key']}, "
                    f"attribution={caps['attribution_required']}"
                ),
                f"  Terms: {caps['terms_notes']}",
            ]
        )
    return "\n".join(lines) + "\n"


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    settings: GeocodingSettings | None = None,
) -> int:
    """CLI entrypoint for ``python -m app.integrations.geocoding.cli``."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    resolved_settings = settings if settings is not None else GeocodingSettings()
    secrets = resolved_settings.configured_secrets()

    try:
        if args.limit < 1 or args.limit > 20:
            raise ValueError("--limit must be between 1 and 20.")
        provider_names = [p.strip() for p in args.providers.split(",") if p.strip()]
        providers = _build_requested_providers(
            provider_names,
            resolved_settings,
            timeout_override=args.timeout,
        )
        queries = (
            load_benchmark_queries(args.queries)
            if args.queries is not None
            else DEFAULT_ISRAEL_BENCHMARK_QUERIES
        )
        summaries = run_geocoding_benchmark(
            providers,
            queries,
            limit=args.limit,
            secrets=secrets,
        )

        payload = {
            "query_count": len(queries),
            "limit": args.limit,
            "providers": [summary.to_dict() for summary in summaries],
        }
        rendered_json = scrub_secrets(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            secrets,
        )

        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered_json, encoding="utf-8")

        if args.as_json:
            out.write(rendered_json)
        else:
            out.write(scrub_secrets(_format_text_report(summaries), secrets))

        return 0
    except Exception as exc:
        err.write(f"Error: {scrub_secrets(str(exc), secrets)}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


__all__ = ["build_parser", "main"]
